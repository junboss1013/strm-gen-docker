#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
mp-autoorganize —— 115 转存影视全自动整理器

链路：
    115 inbox（/最近接收、/转存）
        → MoviePilot 识别（判电影/电视剧）
        → 按规范重命名并 move 到 /影视库/电影 或 /影视库/电视剧
        → 触发 strm-gen 刷新，生成 strm
        → Emby 扫库刮削

设计原则：
  1. 只处理 inbox，不动媒体库。媒体库的路径变化会让 strm-gen 触发 PRUNE，
     而 inbox 不在 strm-gen 的 MAPPINGS 里，搬出去只会产生「新增」，不会被判「删除」。
  2. 两跳确认。文件第一次出现只记快照，第二次大小与修改时间都没变、且静置超过
     settle_seconds 才动手，避免整理到转存到一半的文件。
  3. 识别失败不动文件。留原地进 pending，绝不猜名字硬搬。
  4. 每次最多处理 max_items_per_tick 个条目，防止一次涌入把 MoviePilot 打满。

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
# 明显不是正片的文件名
JUNK_WORDS = ("sample", "trailer", "预告", "花絮", "广告")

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
            "scrape": False,
        }
        return self.req("POST", "/transfer/manual", body, timeout)


# ---------------------------------------------------------------- 扫描


class Organizer:
    def __init__(self, cfg, apply=None):
        self.cfg = cfg
        self.mp = MP(cfg)
        self.mp.cfg_storage = cfg["storage"]
        self.mp.cfg_target_storage = cfg.get("target_storage", cfg["storage"])
        self.apply = cfg.get("apply", False) if apply is None else apply
        self.seen = load_json("seen.json", {})
        self.pending = load_json("pending.json", {})
        self.settle = int(cfg.get("settle_seconds", 180))
        self.min_size = int(cfg.get("min_size_mb", 30)) * 1024 * 1024
        self.max_items = int(cfg.get("max_items_per_tick", 3))
        self.depth = int(cfg.get("scan_depth", 2))

    # -- 候选
    def is_junk(self, name):
        low = name.lower()
        return any(w in low for w in JUNK_WORDS)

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
        try:
            res = self.mp.manual(files, False, timeout=int(self.cfg.get("apply_timeout", 2400)))
        except Exception as e:
            return self._fail(item, "执行异常：%s" % e)

        # MoviePilot 的 success 字段在「部分文件失败」时也是 false，
        # 但成功的文件其实已经搬走了。所以按 items 逐条判断，再看目标是否真的存在。
        done = [x for x in ((res.get("data") or {}).get("items") or []) if x.get("success")]
        if not done:
            return self._fail(item, "执行失败：%s" % (res.get("message") or "未知"))

        existed = self.verify(done)
        partial = len(done) < len(ok) or existed < len(done)
        log.info("[完成] %s：搬走 %d/%d，目标已确认 %d，用时 %.0fs",
                 nm, len(done), len(ok), existed, time.time() - t0)
        if res.get("message"):
            log.debug("MoviePilot 附注：%s", str(res.get("message"))[:200])

        rec = {
            "status": "done", "at": time.time(), "sig": [item.get("size"), item.get("mtime")],
            "kind": kind, "files": len(done), "expected": len(ok),
            "target": (done[0].get("target") if done else ""), "partial": partial,
        }
        self.seen[p] = rec
        self.pending.pop(p, None)
        append_history({
            "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "source": p, "kind": kind, "files": len(done),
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
        """整棵树里只剩下附属文件和字幕目录？"""
        try:
            entries = self.mp.ls(path)
        except Exception:
            return False
        if not entries:
            return True
        for e in entries:
            nm = e.get("name") or ""
            if e.get("type") == "dir":
                # release 目录本身也算壳的一部分，只要它整棵树里也没有视频
                if depth >= 2 or not self._shell_only(path + "/" + nm, depth + 1):
                    return False
            elif ext_of(nm) not in SHELL_ALLOWED_EXT:
                return False
        return True

    def cleanup_shell(self, p, item):
        """整理后源目录若只剩附属文件，删掉空壳。"""
        try:
            left = self.mp.ls(p)
        except Exception:
            return
        if not left or self._shell_only(p):
            log.info("清理空壳目录 %s（残留 %d 项）", p, len(left))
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

        save_json("seen.json", self.seen)
        save_json("pending.json", self.pending)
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
