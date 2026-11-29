#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
mp-autoorganize —— 115 转存影视全自动整理器

链路：
    115 转存落点（inbox，或教父插件直接落进 /影视库/电影、/影视库/电视剧）
        → MoviePilot + TMDB 识别（判电影/电视剧，拿到 tmdbid）
        → 按规范重命名并 move 到正确的库，目录名带 {tmdbid=xxx}
        → 触发 strm-gen 刷新，生成 strm
        → Emby 扫库，按路径里的 tmdbid 直接刮削

设计原则：
  1. inbox 优先。inbox 不在 strm-gen 的 MAPPINGS 里，搬出去只产生「新增」。
  2. 媒体库巡检（guard）只自动纠正「类型错配」——目标库与源库不一致时，
     说明资源被放错了库（教父插件按正则猜类型的典型错误），交给 MoviePilot 搬正。
     同库但命名不规范的只报告不自动动，避免误伤按旧模板整理的存量。
  3. 两跳确认。文件第一次出现只记快照，第二次大小与修改时间都没变、且静置超过
     settle_seconds 才动手，避免整理到转存到一半的文件。
  4. 识别失败不动文件。留原地进 pending，绝不猜名字硬搬。
  5. 每次最多处理 max_items_per_tick / guard_max_per_tick 个条目，防止打满 MoviePilot。

用法：
    ./organizer.py scan                 # 只列 inbox 里的候选（不识别、不移动）
    ./organizer.py preview              # 走识别，打印计划（不移动）
    ./organizer.py run --once           # 跑一轮（是否真动由 config.apply 决定）
    ./organizer.py run --once --yes     # 本轮强制真动，忽略 config.apply
    ./organizer.py run --once --only "/最近接收/xxx.mp4"
    ./organizer.py daemon               # 常驻循环
    ./organizer.py status               # 看历史与待处理
"""

import argparse
import fcntl
import json
import logging
import os
import re
import signal
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from logging.handlers import RotatingFileHandler

HERE = os.path.dirname(os.path.abspath(__file__))
CFG_PATH = os.path.join(HERE, "config.json")
STATE_DIR = os.path.join(HERE, "state")
LOG_DIR = os.path.join(HERE, "logs")

VIDEO_EXT = {
    "mkv", "mp4", "avi", "ts", "m2ts", "mov", "wmv", "flv", "webm",
    "rmvb", "rm", "mpg", "mpeg", "m4v", "iso", "vob", "asf", "3gp",
}
SUB_EXT = {"srt", "ass", "ssa", "sup", "idx", "sub", "vtt"}
# 整理后源目录残留的附属文件；只有「整棵树全是这些」时才清理空壳目录。
SHELL_ALLOWED_EXT = {
    "txt", "jpg", "jpeg", "png", "nfo", "url", "htm", "html", "md",
    "exe", "db", "ini", "sfv", "log",
} | SUB_EXT
SHELL_SUB_DIRS = {"subs", "subtitles", "sub", "字幕", "subtitle"}
# 明显不是正片的文件名。发布组引流包的文件名常带下面这些中文推广语，
# 例如「【更多高清剧集下载请访问 www.DDHDTV.com】【更多剧集打包下载请访问...】.mkv」。
# 注意：不要加 "www." / ".com" 这类过宽的词，会误伤带发布组署名的正常视频；
# 真正的兜底是「体积异常小」——引流广告文件通常只有几百 KB，而正片至少几十 MB。
JUNK_WORDS = (
    "sample", "trailer", "预告", "花絮", "广告",
    "更多高清", "更多剧集", "更多电视剧", "更多高清剧集",
    "打包下载", "下载请访问", "剧集打包",
)

log = logging.getLogger("organizer")


# ---------------------------------------------------------------- 基础设施


def setup_logging(verbose=False):
    os.makedirs(LOG_DIR, exist_ok=True)
    log.setLevel(logging.DEBUG)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")

    fh = RotatingFileHandler(os.path.join(LOG_DIR, "organizer.log"),
                             maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8")
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(fmt)
    log.addHandler(fh)

    ch = logging.StreamHandler(sys.stdout)
    ch.setLevel(logging.DEBUG if verbose else logging.INFO)
    ch.setFormatter(fmt)
    log.addHandler(ch)


def load_cfg():
    if not os.path.exists(CFG_PATH):
        sys.exit("缺少配置文件：" + CFG_PATH)
    with open(CFG_PATH, encoding="utf-8") as f:
        return json.load(f)


def load_json(name, default):
    p = os.path.join(STATE_DIR, name)
    if not os.path.exists(p):
        return default
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        log.warning("状态文件 %s 损坏，按空处理", name)
        return default


def save_json(name, data):
    os.makedirs(STATE_DIR, exist_ok=True)
    p = os.path.join(STATE_DIR, name)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, p)


def append_history(rec):
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(os.path.join(STATE_DIR, "history.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def human_size(n):
    if not n:
        return "0"
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024:
            return "%.1f%s" % (n, u)
        n /= 1024
    return "%.1fPB" % n


def ext_of(name):
    return (name.rsplit(".", 1)[-1] if "." in name else "").lower()


def kind_of(target):
    """从目标路径判断媒体类型。"""
    if "/电影/" in target:
        return "movie"
    if "/电视剧/" in target:
        return "tv"
    return "unknown"


# ---------------------------------------------------------------- MoviePilot


class MP:
    def __init__(self, cfg):
        m = cfg["moviepilot"]
        self.api = m["api"].rstrip("/")
        self.user = m["username"]
        self.pwd = m["password"]
        self.token = None
        self.cfg_scrape = False   # 由 Organizer 依 config.scrape 注入

    # -- 底层
    def _raw(self, method, path, body=None, timeout=60, token=None):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.api + path, data=data, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode()
            return json.loads(raw) if raw else {}

    def login(self):
        data = urllib.parse.urlencode({"username": self.user, "password": self.pwd}).encode()
        req = urllib.request.Request(
            self.api + "/login/access-token", data=data,
            headers={"Content-Type": "application/x-www-form-urlencoded"})
        with urllib.request.urlopen(req, timeout=30) as r:
            self.token = json.loads(r.read().decode())["access_token"]
        return self.token

    def req(self, method, path, body=None, timeout=60):
        if not self.token:
            self.login()
        try:
            return self._raw(method, path, body, timeout, self.token)
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                log.info("token 失效，重新登录")
                self.login()
                return self._raw(method, path, body, timeout, self.token)
            detail = e.read().decode()[:300]
            raise RuntimeError("HTTP %s %s :: %s" % (e.code, path, detail)) from None

    # -- 业务
    def ls(self, path, timeout=60):
        r = self.req("POST", "/storage/list",
                     {"storage": self.cfg_storage, "path": path}, timeout)
        return r.get("data") or []

    def delete(self, path, fileid, timeout=60):
        return self.req("POST", "/storage/delete",
                        {"storage": self.cfg_storage, "path": path, "fileid": fileid}, timeout)

    def manual(self, fileitems, preview, timeout):
        body = {
            "fileitems": fileitems,
            "target_storage": self.cfg_target_storage,
            "transfer_type": "move",
            "preview": bool(preview),
            # 真实整理时按 config.scrape 开启刮削：MoviePilot 会把 tvshow.nfo /
            # movie.nfo / poster / backdrop 等写回 u115 网盘媒体同目录，
            # 由 strm-gen 1.1.12 同步进 Emby。预览阶段绝不刮削（避免写垃圾 nfo）。
            "scrape": bool(self.cfg_scrape) and not preview,
        }
        return self.req("POST", "/transfer/manual", body, timeout)


# ---------------------------------------------------------------- 扫描


class Organizer:
    def __init__(self, cfg, apply=None):
        self.cfg = cfg
        self.mp = MP(cfg)
        self.mp.cfg_storage = cfg["storage"]
        self.mp.cfg_target_storage = cfg.get("target_storage", cfg["storage"])
        # 前置刮削总开关：真实整理时让 MoviePilot 把 nfo/图片写回 115 网盘
        self.mp.cfg_scrape = bool(cfg.get("scrape", False))
        self.apply = cfg.get("apply", False) if apply is None else apply
        self.seen = load_json("seen.json", {})
        self.pending = load_json("pending.json", {})
        self.guard = load_json("guard.json", {})
        self.settle = int(cfg.get("settle_seconds", 180))
        self.min_size = int(cfg.get("min_size_mb", 30)) * 1024 * 1024
        self.max_items = int(cfg.get("max_items_per_tick", 3))
        self.depth = int(cfg.get("scan_depth", 2))
        # 媒体库巡检（接住教父插件等「直接落库」的转存）
        self.guard_enabled = bool(cfg.get("guard_enabled", True))
        self.guard_max = int(cfg.get("guard_max_per_tick", 1))
        # 坏资源清理：整棵树只有广告/引流小文件（无真实视频）时判为空壳并删除。
        # junk_max_mb 是「单文件体积上限」——低于它的视频视为引流广告，不算正片。
        self.junk_cleanup = bool(cfg.get("junk_cleanup_enabled", True))
        self.junk_max = int(cfg.get("junk_max_mb", 5)) * 1024 * 1024

    # -- 候选
    def is_junk(self, name):
        low = name.lower()
        return any(w in low for w in JUNK_WORDS)

    def is_junk_video(self, e):
        """判定一个视频条目是否为「广告/引流垃圾」。

        双重条件（满足其一即可，但都要求确实是视频扩展名）：
          1) 文件名命中 JUNK_WORDS（更多高清/打包下载/广告/预告…）
          2) 体积 < junk_max（默认 5MB）—— 正常正片不可能这么小，
             发布组塞的引流 mkv 通常只有几百 KB。
        这样既认得出带推广语的大文件，也兜得住改名的极小广告文件。
        """
        nm = e.get("name") or ""
        if ext_of(nm) not in VIDEO_EXT:
            return False
        if self.is_junk(nm):
            return True
        sz = int(e.get("size") or 0)
        return 0 < sz < self.junk_max

    def inspect(self, path, ftype, budget):
        """返回 (视频数, 视频总大小, 样例名)。budget 是剩余请求次数。"""
        if ftype == "file":
            return (1, 0, path.rsplit("/", 1)[-1]) if ext_of(path) in VIDEO_EXT else (0, 0, "")
        count, total, sample = 0, 0, ""
        stack = [(path, 0)]
        while stack and budget[0] > 0:
            cur, d = stack.pop()
            try:
                entries = self.mp.ls(cur)
            except Exception as e:
                log.debug("列目录失败 %s: %s", cur, e)
                continue
            budget[0] -= 1
            for e in entries:
                nm = e.get("name") or ""
                if nm in (".", "..") or nm.startswith("."):
                    continue
                t = e.get("type")
                if t == "file":
                    if ext_of(nm) in VIDEO_EXT and not self.is_junk(nm):
                        count += 1
                        total += int(e.get("size") or 0)
                        sample = sample or nm
                elif t == "dir" and d < self.depth:
                    stack.append((cur + "/" + nm, d + 1))
        return count, total, sample

    def collect(self):
        """列出 inbox 里的候选条目。"""
        out = []
        for root in self.cfg["inbox"]:
            try:
                entries = self.mp.ls(root)
            except Exception as e:
                log.warning(" inbox 不可读 %s: %s", root, e)
                continue
            for e in entries:
                nm = e.get("name") or ""
                if not nm or nm.startswith(".") or nm in ("@eaDir", "#recycle"):
                    continue
                p = root.rstrip("/") + "/" + nm
                t = e.get("type")
                if t == "file":
                    if ext_of(nm) not in VIDEO_EXT or self.is_junk(nm):
                        self.mark_ignored(p, "非视频文件")
                        continue
                    size = int(e.get("size") or 0)
                    if size < self.min_size:
                        self.mark_ignored(p, "体积过小 %s" % human_size(size))
                        continue
                    out.append({"path": p, "name": nm, "type": "file",
                                "size": size, "mtime": e.get("modify_time") or 0})
                elif t == "dir":
                    budget = [30]
                    n, sz, sample = self.inspect(p, "dir", budget)
                    if n == 0:
                        self.mark_ignored(p, "目录内无视频")
                        continue
                    out.append({"path": p, "name": nm, "type": "dir",
                                "size": sz, "mtime": e.get("modify_time") or 0,
                                "videos": n, "sample": sample})
        return out

    def mark_ignored(self, path, reason):
        rec = self.seen.get(path)
        if rec and rec.get("status") == "ignored":
            return
        self.seen[path] = {"status": "ignored", "reason": reason, "at": time.time()}

    # -- 稳定性
    def is_stable(self, item):
        """两跳确认：见过一次、大小/时间没变、且静置够久。"""
        p = item["path"]
        rec = self.seen.get(p) or {}
        now = time.time()
        sig = [item.get("size"), item.get("mtime")]

        if rec.get("status") == "waiting" and rec.get("sig") == sig:
            age = now - (item.get("mtime") or now)
            if age >= self.settle:
                return True
            log.debug("%s 静置不足（%.0fs < %ss）", p, age, self.settle)
            return False

        # 首次见，或大小/时间变了 → 重新记快照
        self.seen[p] = {"status": "waiting", "sig": sig, "at": now,
                        "first_seen": rec.get("first_seen") or now}
        log.info("新条目，先记快照：%s（%s）", p, human_size(item.get("size") or 0))
        return False

    def should_skip(self, item):
        p = item["path"]
        rec = self.seen.get(p) or {}
        st = rec.get("status")
        if st == "done":
            # 同名再次转存时 mtime 会变，视为新任务
            if rec.get("sig") == [item.get("size"), item.get("mtime")]:
                return "已整理过"
            return None
        if st == "pending":
            if rec.get("next", 0) > time.time():
                return "识别失败待处理（%s 后重试）" % datetime.fromtimestamp(rec["next"]).strftime("%m-%d %H:%M")
            return None
        if st == "ignored":
            if rec.get("sig") == [item.get("size"), item.get("mtime")]:
                return rec.get("reason") or "已忽略"
            return None
        return None

    # -- 处理
    def process(self, item, dry=False):
        p, nm, t = item["path"], item["name"], item["type"]
        tag = "[预览]" if dry else "[执行]"
        log.info("%s 开始识别 %s", tag, p)

        try:
            files = self.collect_files(item)
        except Exception as e:
            return self._fail(item, "收集文件失败：%s" % e)
        if not files:
            return self._fail(item, "没有可整理的文件")
        log.info("%s %s：%d 个文件待整理", tag, nm, len(files))

        try:
            pre = self.mp.manual(files, True, timeout=int(self.cfg.get("preview_timeout", 420)))
        except Exception as e:
            return self._fail(item, "预览请求异常：%s" % e)

        if not pre.get("success"):
            return self._fail(item, "识别失败：%s" % (pre.get("message") or "未知"))

        items = ((pre.get("data") or {}).get("items")) or []
        ok = [x for x in items if x.get("success")]
        if not ok:
            return self._fail(item, "无可整理文件（预览结果为空）")

        # 识别必须收敛到同一部片子；分裂说明字幕/文件名被误判
        tops = {"/".join((x.get("target") or "").split("/")[:4]) for x in ok}
        if len(tops) > 1:
            sample = "；".join(sorted(tops)[:3])
            return self._fail(item, "识别分裂到 %d 个媒体目录（%s），疑似文件名误判" % (len(tops), sample))

        kinds = {kind_of(x.get("target") or "") for x in ok}
        kind = kinds.pop() if len(kinds) == 1 else "unknown"
        log.info("%s %s → %s，%d 个文件", tag, nm,
                 {"movie": "电影", "tv": "电视剧"}.get(kind, "未知"), len(ok))
        for x in ok[:3]:
            log.info("    %s", x.get("target"))
        if len(ok) > 3:
            log.info("    …… 其余 %d 个", len(ok) - 3)

        if dry or not self.apply:
            for x in ok:
                log.debug("    plan: %s -> %s", x.get("source"), x.get("target"))
            return {"status": "planned", "kind": kind, "files": len(ok),
                    "target": (ok[0].get("target") or "")}

        t0 = time.time()
        # 大合集一次性提交会被 nginx 600s 网关超时掐断（504），而后端往往仍在搬。
        # 因此按批提交，每批控制在超时以内；最终以「目标是否真的落盘」为唯一事实来源。
        batch = max(1, int(self.cfg.get("apply_batch_size", 10)))
        apply_timeout = int(self.cfg.get("apply_timeout", 600))
        res_items, errs = [], []
        for i in range(0, len(files), batch):
            chunk = files[i:i + batch]
            try:
                r = self.mp.manual(chunk, False, timeout=apply_timeout)
                res_items.extend([x for x in ((r.get("data") or {}).get("items") or [])
                                  if x.get("success")])
            except Exception as e:
                errs.append(str(e)[:120])
                log.warning("整理批次 %d-%d 请求异常（稍后以落盘复核）：%s",
                            i + 1, i + len(chunk), e)

        # 预览阶段已经拿到每个文件的预期目标；无论 HTTP 响应如何，都据此复核落盘。
        # 这样即使 504 / 连接被掐断，只要 MoviePilot 后端把文件搬完了，也不会误判成失败。
        existed = self.verify(ok)
        if existed == 0 and not res_items:
            return self._fail(item, "执行失败（目标 0 落盘）：%s" %
                              ("；".join(errs[:2]) or "无成功项"))
        if errs:
            log.warning("有 %d 个批次请求异常，但目标已落盘 %d/%d，按完成处理",
                        len(errs), existed, len(ok))

        partial = existed < len(ok)
        log.info("[完成] %s：目标落盘 %d/%d，用时 %.0fs%s",
                 nm, existed, len(ok), time.time() - t0,
                 "（部分完成，下轮续搬）" if partial else "")

        rec = {
            "status": "done", "at": time.time(), "sig": [item.get("size"), item.get("mtime")],
            "kind": kind, "files": existed, "expected": len(ok),
            "target": (ok[0].get("target") if ok else ""), "partial": partial,
        }
        self.seen[p] = rec
        self.pending.pop(p, None)
        append_history({
            "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "source": p, "kind": kind, "files": existed,
            "expected": len(ok), "partial": partial,
            "target": rec["target"], "seconds": round(time.time() - t0, 1),
        })

        if t == "dir":
            self.cleanup_shell(p, item)
        return rec

    def verify(self, done):
        """确认目标文件真的落盘了。MoviePilot 的 success 字段不可全信。"""
        cache, hit = {}, 0
        for x in done:
            t = x.get("target") or ""
            if not t:
                continue
            parent, base = t.rsplit("/", 1)[0], t.rsplit("/", 1)[-1]
            if parent not in cache:
                try:
                    cache[parent] = {e.get("name") for e in self.mp.ls(parent)}
                except Exception:
                    cache[parent] = set()
            if base in cache[parent]:
                hit += 1
        return hit

    def _shell_only(self, path, depth=0):
        """整棵树里只剩附属文件 / 广告引流垃圾，没有任何真实视频？

        1.1.14 起纳入广告判定：发布组塞的引流 mkv（文件名带推广语或体积
        异常小）不算正片，整棵树只有这类文件时同样判为空壳。深度放宽到 3
        层，覆盖「剧根/Season xx/发布组目录/广告.mkv」这种嵌套。
        """
        try:
            entries = self.mp.ls(path)
        except Exception:
            return False
        if not entries:
            return True
        for e in entries:
            nm = e.get("name") or ""
            if e.get("type") == "dir":
                if nm in ("@eaDir", "#recycle") or nm.startswith("."):
                    continue
                # release 目录本身也算壳的一部分，只要它整棵树里也没有真实视频
                if depth >= 3 or not self._shell_only(path + "/" + nm, depth + 1):
                    return False
            elif ext_of(nm) in VIDEO_EXT:
                # 视频：只有「广告/引流垃圾」才算壳；真实视频一律保留
                if not self.is_junk_video(e):
                    return False
            elif ext_of(nm) not in SHELL_ALLOWED_EXT:
                return False
        return True

    def cleanup_shell(self, p, item):
        """整理后源目录若只剩附属文件/广告垃圾，删掉空壳。"""
        if not self.junk_cleanup:
            return
        try:
            left = self.mp.ls(p)
        except Exception:
            return
        if not left or self._shell_only(p):
            log.info("清理空壳目录 %s（残留 %d 项，含广告/附属文件）", p, len(left))
            return self._rmdir(p, item)

    def _rmdir(self, p, item):
        try:
            parent = p.rsplit("/", 1)[0].rstrip("/") or "/"
            entries = self.mp.ls(parent)
            me = next((x for x in entries if x.get("name") == item["name"]), None)
            if not me or not me.get("fileid"):
                return
            r = self.mp.delete(p, me["fileid"])
            if not (r.get("success") if isinstance(r, dict) else False):
                log.warning("删除空壳失败：%s", r)
        except Exception as e:
            log.warning("删除空壳异常 %s：%s", p, e)

    def _fail(self, item, reason):
        p = item["path"]
        old = self.pending.get(p) or {}
        tries = int(old.get("tries", 0)) + 1
        # 失败次数越多，冷置越久：1h → 6h → 24h → 7d
        delay = [3600, 6 * 3600, 24 * 3600, 7 * 86400][min(tries - 1, 3)]
        self.pending[p] = {"at": time.time(), "reason": reason, "tries": tries,
                           "next": time.time() + delay}
        self.seen[p] = {"status": "pending", "sig": [item.get("size"), item.get("mtime")],
                        "at": time.time(), "next": self.pending[p]["next"], "reason": reason}
        log.warning("[待处理] %s —— %s（第 %d 次，%d 小时后重试）",
                    p, reason[:160], tries, delay // 3600)
        append_history({
            "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "source": p, "kind": "fail", "reason": reason[:300], "tries": tries,
        })
        return {"status": "failed", "reason": reason}

    # -- 触发
    def trigger_strm(self, count):
        hook = self.cfg.get("strm_webhook") or {}
        url = hook.get("url")
        if not url:
            return
        try:
            req = urllib.request.Request(
                url, data=b"{}", method="POST",
                headers={"Content-Type": "application/json",
                         "X-Webhook-Token": hook.get("token", "")})
            with urllib.request.urlopen(req, timeout=15) as r:
                log.info("已触发 strm 刷新（整理 %d 个条目）：%s", count, r.status)
        except Exception as e:
            log.warning("触发 strm 刷新失败：%s", e)

    # -- 文件收集
    def _fi(self, path):
        return {"storage": self.cfg["storage"], "path": path, "type": "file",
                "name": path.rsplit("/", 1)[-1]}

    def collect_files(self, item):
        """收集一条候选里真正要交出去的文件。

        只收视频 + 与视频同名的字幕，**不递归收 Subs/ 里的多语言字幕**——
        MoviePilot 会把 ita.srt / fin.srt 这类文件名当成独立电影去识别，
        生成 Ita (2024)、Fin. (2026) 这种幽灵条目。
        """
        p, t = item["path"], item["type"]
        if t == "file":
            return [self._fi(p)]

        out, budget = [], [60]
        stack = [(p, 0)]
        while stack and budget[0] > 0:
            cur, d = stack.pop()
            try:
                entries = self.mp.ls(cur)
            except Exception as e:
                log.debug("列目录失败 %s: %s", cur, e)
                continue
            budget[0] -= 1
            vids, subs = [], []
            for e in entries:
                nm = e.get("name") or ""
                if not nm or nm.startswith("."):
                    continue
                if e.get("type") == "file":
                    ext = ext_of(nm)
                    if ext in VIDEO_EXT and not self.is_junk(nm):
                        vids.append(nm)
                    elif ext in SUB_EXT:
                        subs.append(nm)
                elif e.get("type") == "dir" and d < self.depth:
                    stack.append((cur + "/" + nm, d + 1))
            stems = [v.rsplit(".", 1)[0] for v in vids]
            for nm in vids:
                out.append(self._fi(cur + "/" + nm))
            for nm in subs:
                stem = nm.rsplit(".", 1)[0]
                if any(stem == s or stem.startswith(s + ".") for s in stems):
                    out.append(self._fi(cur + "/" + nm))
        return out

    # -- 媒体库巡检（接住「插件/手动直接落库」的转存）
    def guard_dirs(self):
        """列出电影库、电视剧库的一级子目录。"""
        libs = self.cfg.get("libraries") or {}
        out = []
        for kind in ("movie", "tv"):
            root = libs.get(kind)
            if not root:
                continue
            try:
                entries = self.mp.ls(root)
            except Exception as e:
                log.warning("巡检 %s 失败：%s", root, e)
                continue
            for e in entries:
                nm = e.get("name") or ""
                if e.get("type") != "dir" or not nm or nm.startswith("."):
                    continue
                out.append({
                    "path": root.rstrip("/") + "/" + nm,
                    "root": root.rstrip("/"),
                    "kind": kind, "name": nm,
                    "sig": [nm, int(e.get("size") or 0), e.get("modify_time") or 0],
                })
        return out

    def guard_videos(self, path, limit=6):
        """取少量样本视频（最多 3 层），够判定类型与命名即可，不扫全库。"""
        out, stack, budget = [], [(path, 0)], [24]
        while stack and budget[0] > 0 and len(out) < limit:
            cur, d = stack.pop()
            try:
                entries = self.mp.ls(cur)
            except Exception:
                continue
            budget[0] -= 1
            for e in entries:
                nm = e.get("name") or ""
                if e.get("type") == "file" and ext_of(nm) in VIDEO_EXT and not self.is_junk(nm):
                    out.append(cur + "/" + nm)
                elif e.get("type") == "dir" and d < 3:
                    stack.append((cur + "/" + nm, d + 1))
        return out[:limit]

    def guard_verdict(self, d):
        """用样本 preview 判定一级目录是否需要纠正。

        判定完全以 MoviePilot 给出的目标路径为准，不靠文件名猜：
          - 整棵树只有广告/引流垃圾 → junk（坏资源），自动删除
          - 目标库 ≠ 源库  → fix（类型错配，典型就是剧集被插件放进电影库），自动整理
          - 目标仍在原目录 → ok（已规范），跳过
          - 同库但换了目录名 → suspect（命名不规范），只报告不自动动，避免误伤存量

        返回 (verdict, reason, target_example)
        """
        if "{tmdbid=" in d["name"]:
            return ("ok", "目录名已带 TMDB ID（本方案整理产出）", "")
        # 坏资源优先判定：整棵树只有广告/引流小文件、没有任何真实视频时，
        # 直接删除（苍兰诀那种「发布组引流包」就是这种情况，preview 永远识别不出
        # 正片，走 fix 只会反复冷置）。必须先确认有文件且全是垃圾，避免误删空目录/正常库。
        if self.junk_cleanup and self._shell_only(d["path"]):
            n = 0
            stack, budget = [d["path"]], [24]
            while stack and budget[0] > 0 and n < 3:
                cur = stack.pop()
                try:
                    ents = self.mp.ls(cur)
                except Exception:
                    continue
                budget[0] -= 1
                for e in ents:
                    if e.get("type") == "dir":
                        stack.append(cur + "/" + (e.get("name") or ""))
                    elif n < 3:
                        n += 1
            if n > 0:
                return ("junk", "整棵树只有广告/引流文件，无真实视频（样本 %d 个文件）" % n, "")
        vids = self.guard_videos(d["path"])
        if not vids:
            return ("ok", "目录内无视频", "")
        try:
            pre = self.mp.manual([self._fi(p) for p in vids], True,
                                 timeout=int(self.cfg.get("guard_preview_timeout", 240)))
        except Exception as e:
            return ("ok", "样本预览异常，本轮跳过：%s" % e, "")
        ok = [x for x in ((pre.get("data") or {}).get("items") or []) if x.get("success")]
        if not ok:
            return ("ok", "样本无可整理目标（已规范或 TMDB 未识别）", "")

        targets = [x.get("target") or "" for x in ok]
        tgt_libs = {"/".join(t.split("/")[:3]) for t in targets if t}
        src_lib = d["root"]
        if tgt_libs and tgt_libs != {src_lib}:
            return ("fix", "类型错配：目标库 %s ≠ 源库 %s" %
                    (",".join(sorted(tgt_libs)), src_lib), targets[0])
        if all(t.startswith(d["path"] + "/") for t in targets):
            return ("ok", "目标仍在原目录（已规范）", targets[0])

        # 同库但换了目录名。1.1.15 起区分两种情况：
        #   (1) 目标文件名带 {tmdbid=}：这正是「教父插件转存后没被整理」的典型
        #       ——MoviePilot 已识别出规范目标，只是没人执行 move。电影全部卡在这里
        #       （电视剧靠插件 settlement 自动整理了，电影没有），必须自动 fix 补齐。
        #       用「目标首段目录」是否已存在来兜底：已存在说明整理过，跳过避免重复入库。
        #   (2) 目标不带 tmdbid：存量目录，保持 suspect 只报告，避免误伤。
        normalized = [t for t in targets if "{tmdbid=" in t]
        if normalized and self.cfg.get("suspect_auto_fix", True):
            first = sorted(normalized)[0]
            media_dir = "/".join(first.split("/")[:4])  # /影视库/电影/xxx {tmdbid=...}
            # 目标规范目录已存在 → 之前整理过，这是遗留源目录，跳过（防止二次入库）
            try:
                siblings = self.mp.ls(src_lib)
                if any((e.get("name") or "") == first.split("/")[3] for e in siblings):
                    return ("ok", "目标规范目录已存在（遗留源，跳过避免重复入库）", first)
            except Exception:
                pass
            return ("fix", "同库换名→规范目录未建（补齐整理，电影链路）", first)
        return ("suspect", "同库但目标换了目录名（疑似命名不规范，仅报告）", targets[0])

    def guard_tick(self, dry=False):
        """每轮巡检一次，自动纠正「放错库」的资源。返回处理成功的条目数。"""
        if not self.guard_enabled:
            return 0
        t0 = time.time()
        dirs = self.guard_dirs()
        fresh, fixes, junks = 0, [], []
        for d in dirs:
            rec = self.guard.get(d["path"]) or {}
            if rec.get("sig") == d["sig"]:
                # 上次判定要处理、但还没真正执行过 → 本轮继续（预览后可直接真执行）
                if rec.get("verdict") == "fix" and not rec.get("handled"):
                    fixes.append(d)
                elif rec.get("verdict") == "junk" and not rec.get("handled"):
                    junks.append(d)
                continue
            verdict, why, target = self.guard_verdict(d)
            fresh += 1
            self.guard[d["path"]] = {
                "sig": d["sig"], "verdict": verdict, "reason": why,
                "target": target, "at": time.time(),
            }
            if verdict == "fix":
                log.info("[巡检] 需纠正 %s —— %s → %s", d["path"], why, target)
                fixes.append(d)
            elif verdict == "junk":
                log.info("[巡检] 广告坏目录 %s —— %s", d["path"], why)
                junks.append(d)
            elif verdict == "suspect":
                log.warning("[巡检] 疑似不规范（仅报告）%s —— %s → %s", d["path"], why, target)
            else:
                log.debug("[巡检] 跳过 %s：%s", d["path"], why)
        save_json("guard.json", self.guard)
        log.info("[巡检] %d 个一级目录，新判定 %d 个，需纠正 %d 个，广告坏目录 %d 个，耗时 %.0fs",
                 len(dirs), fresh, len(fixes), len(junks), time.time() - t0)

        done = 0
        # 广告坏目录：直接删除（不 preview，永远识别不出正片）。删除后从 guard
        # 移除签名，让下一轮重新巡检；计数进 done 触发 strm-gen 清 Emby/失效 strm。
        for d in junks[: self.guard_max]:
            if dry or not self.apply:
                log.info("[巡检][预览] 将删除广告坏目录 %s", d["path"])
                continue
            why = (self.guard.get(d["path"]) or {}).get("reason", "广告坏目录")
            self._rmdir(d["path"], d)
            self.guard.pop(d["path"], None)
            save_json("guard.json", self.guard)
            append_history({
                "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "source": d["path"], "kind": "junk_removed", "reason": why,
            })
            log.info("[巡检] 已删除广告坏目录 %s", d["path"])
            done += 1

        for d in fixes[: self.guard_max]:
            n, sz, _ = self.inspect(d["path"], "dir", [40])
            if n == 0:
                continue
            item = {"path": d["path"], "name": d["name"], "type": "dir",
                    "size": sz or d["sig"][1], "mtime": d["sig"][2], "videos": n}
            r = self.process(item, dry=dry)
            if r and r.get("status") in ("done", "planned"):
                done += 1
                if r.get("status") == "done" and not dry and self.apply:
                    self.guard[d["path"]]["handled"] = True
                else:
                    # 只预览、或未开 apply：不算处理完，下轮重新判定
                    self.guard[d["path"]].pop("sig", None)
            else:
                # 失败时清掉签名，下一轮重新判定重试
                self.guard[d["path"]].pop("sig", None)
                save_json("guard.json", self.guard)
        if done:
            save_json("guard.json", self.guard)
        return done

    # -- 存量治理：直接处理指定路径
    def adopt(self, path, dry=True):
        """把任意路径当作待整理条目处理一次（用于治理媒体库里已有的不规范结构）。"""
        path = path.rstrip("/")
        name = path.rsplit("/", 1)[-1]
        parent = path.rsplit("/", 1)[0] or "/"
        try:
            entries = self.mp.ls(parent)
        except Exception as e:
            return {"status": "failed", "reason": "列父目录失败：%s" % e}
        hit = next((x for x in entries if x.get("name") == name), None)
        if not hit:
            return {"status": "failed", "reason": "路径不存在：%s" % path}
        item = {"path": path, "name": name, "type": hit.get("type"),
                "size": int(hit.get("size") or 0), "mtime": hit.get("modify_time") or 0}
        if item["type"] == "dir":
            n, sz, _ = self.inspect(path, "dir", [40])
            item["videos"], item["size"] = n, sz or item["size"]
            if n == 0:
                if dry:
                    return {"status": "planned", "kind": "shell",
                            "reason": "无视频，仅剩附属文件" if self._shell_only(path) else "无视频"}
                if self._shell_only(path):
                    log.info("[清理] %s 只剩附属文件", path)
                    self._rmdir(path, item)
                    return {"status": "done", "kind": "shell", "files": 0}
                return {"status": "failed", "reason": "目录内没有视频文件"}
        return self.process(item, dry=dry)

    # -- 一轮
    def tick(self, only=None, dry=False):
        t0 = time.time()
        self.mp.login()
        log.info("---- 扫描 inbox ----")
        try:
            items = self.collect()
        except Exception as e:
            log.error("扫描失败：%s", e)
            return

        if only:
            items = [x for x in items if x["path"] == only or x["path"].endswith("/" + only)]

        plan = []
        for it in items:
            why = self.should_skip(it)
            if why:
                log.debug("跳过 %s：%s", it["path"], why)
                continue
            if not self.is_stable(it):
                continue
            plan.append(it)

        log.info("候选 %d 个，本轮可处理 %d 个", len(items), len(plan))
        done = 0
        for it in plan[: self.max_items]:
            r = self.process(it, dry=dry)
            if r and r.get("status") in ("done", "planned"):
                done += 1

        # 媒体库巡检：接住教父插件等「直接落库、不经过 inbox」的转存
        try:
            done += self.guard_tick(dry=dry)
        except Exception as e:
            log.exception("媒体库巡检异常：%s", e)

        save_json("seen.json", self.seen)
        save_json("pending.json", self.pending)
        save_json("guard.json", self.guard)
        if done and not dry and self.apply:
            self.trigger_strm(done)
        log.info("---- 本轮结束：处理 %d 个，用时 %.1fs ----", done, time.time() - t0)


# ---------------------------------------------------------------- 命令


def cmd_scan(org):
    org.mp.login()
    items = org.collect()
    print("inbox 候选 %d 个\n" % len(items))
    for it in items:
        extra = ("%d 集" % it["videos"]) if it.get("videos") else ""
        print("  [%s] %-58s %8s %s" % (it["type"], it["name"][:58], human_size(it["size"]), extra))
    ignorable = [(k, v) for k, v in org.seen.items() if v.get("status") == "ignored"]
    if ignorable:
        print("\n已忽略 %d 项（最近 5 条）：" % len(ignorable))
        for k, v in sorted(ignorable, key=lambda x: x[1].get("at", 0), reverse=True)[:5]:
            print("  %s —— %s" % (k, v.get("reason")))


def cmd_status(org):
    seen = org.seen
    stat = {}
    for v in seen.values():
        stat[v.get("status")] = stat.get(v.get("status"), 0) + 1
    print("=== 状态统计 ===")
    for k, v in sorted(stat.items()):
        print("  %-10s %d" % (k, v))

    pend = {k: v for k, v in org.pending.items()}
    print("\n=== 待处理 %d ===" % len(pend))
    for k, v in sorted(pend.items(), key=lambda x: x[1].get("at", 0), reverse=True)[:20]:
        nxt = datetime.fromtimestamp(v.get("next", 0)).strftime("%m-%d %H:%M")
        print("  %s\n      %s（第 %d 次，下次 %s）" % (k, (v.get("reason") or "")[:100], v.get("tries", 0), nxt))

    hp = os.path.join(STATE_DIR, "history.jsonl")
    if os.path.exists(hp):
        lines = open(hp, encoding="utf-8").read().strip().splitlines()[-10:]
        print("\n=== 最近 10 条 ===")
        for ln in lines:
            try:
                r = json.loads(ln)
            except Exception:
                continue
            if r.get("kind") == "fail":
                print("  %s  ✗ %s  %s" % (r["time"], r["source"][-46:], (r.get("reason") or "")[:60]))
            else:
                print("  %s  ✓ %s  %d 个 → %s" % (r["time"], r["source"][-46:],
                                                  r.get("files", 0), (r.get("target") or "")[:60]))


def lock_or_exit():
    os.makedirs(STATE_DIR, exist_ok=True)
    f = open(os.path.join(STATE_DIR, "lock"), "w")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit("已有实例在运行（state/lock 被占用）")
    return f


def main():
    ap = argparse.ArgumentParser(description="115 转存影视全自动整理")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("scan", help="只列 inbox 候选")
    sub.add_parser("preview", help="识别并打印计划，不移动")
    sub.add_parser("status", help="查看历史与待处理")

    p_guard = sub.add_parser("guard", help="巡检媒体库，纠正放错库/未规范的转存")
    p_guard.add_argument("--yes", action="store_true", help="真动，默认只预览")

    p_run = sub.add_parser("run", help="跑一轮")
    p_run.add_argument("--once", action="store_true")
    p_run.add_argument("--yes", action="store_true", help="本轮强制真动")
    p_run.add_argument("--only", metavar="路径或名字")
    p_run.add_argument("--daemon", action="store_true")

    p_adopt = sub.add_parser("adopt", help="整理指定路径（治理存量不规范结构）")
    p_adopt.add_argument("path")
    p_adopt.add_argument("--yes", action="store_true", help="真动，默认只预览")

    a = ap.parse_args()
    setup_logging(verbose=(a.cmd in ("scan", "preview")))
    cfg = load_cfg()

    if a.cmd == "scan":
        cmd_scan(Organizer(cfg))
        return
    if a.cmd == "preview":
        Organizer(cfg, apply=False).tick(dry=True)
        return
    if a.cmd == "status":
        cmd_status(Organizer(cfg))
        return
    if a.cmd == "guard":
        lock = lock_or_exit()
        org = Organizer(cfg, apply=a.yes)
        org.mp.login()
        n = org.guard_tick(dry=not a.yes)
        save_json("seen.json", org.seen)
        save_json("pending.json", org.pending)
        save_json("guard.json", org.guard)
        print("\n巡检处理：%d 个" % n)
        if n and org.apply:
            org.trigger_strm(n)
        return
    if a.cmd == "adopt":
        lock = lock_or_exit()
        org = Organizer(cfg, apply=a.yes)
        org.mp.login()
        r = org.adopt(a.path, dry=not a.yes)
        print("\n结果：", json.dumps(r, ensure_ascii=False))
        save_json("seen.json", org.seen)
        save_json("pending.json", org.pending)
        if r.get("status") == "done" and org.apply:
            org.trigger_strm(1)
        return

    lock = lock_or_exit()
    apply = True if a.yes else None
    org = Organizer(cfg, apply=apply)

    if a.daemon or not a.once:
        stop = {"v": False}

        def _sig(signum, _f):
            log.info("收到信号 %s，准备退出", signum)
            stop["v"] = True

        signal.signal(signal.SIGTERM, _sig)
        signal.signal(signal.SIGINT, _sig)
        tick = int(cfg.get("tick_seconds", 120))
        log.info("常驻模式启动，间隔 %ss，apply=%s，inbox=%s",
                 tick, org.apply, ",".join(cfg["inbox"]))
        while not stop["v"]:
            try:
                org.tick(only=a.only)
            except Exception as e:
                log.exception("本轮异常：%s", e)
            for _ in range(tick):
                if stop["v"]:
                    break
                time.sleep(1)
        log.info("已退出")
    else:
        org.tick(only=a.only)


if __name__ == "__main__":
    main()
