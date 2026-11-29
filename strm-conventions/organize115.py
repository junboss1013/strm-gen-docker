#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
115 网盘影视存量规范化整理工具（MoviePilot v3）

思路：把 115 上「能播放但命名混乱」的剧集，用 MoviePilot 的识别 + 整理能力，
改成 Emby 标准结构：

    /影视库/电视剧/剧名 (年份)/Season NN/剧名 - SxxEyy.ext

依赖 MoviePilot 里已配好的「115电视剧」目录（见 restore_config.py）。
整理只做网盘内 move（115 服务端秒级），不下载、不复制、不占额外空间。

用法：
    ./organize115.py list                        # 列出 115 上所有剧与集数
    ./organize115.py preview --all               # 预览全部整理结果（只读）
    ./organize115.py preview --show "在我们当中"   # 预览单部
    ./organize115.py apply   --show "在我们当中"   # 真实整理单部
    ./organize115.py apply   --all --yes         # 真实整理全部（跳过确认）

⚠ 整理会改变文件路径，strm-gen 下一轮会把旧路径判为「已删除」。
  整理跑完后请执行 rebuild_strm.sh，按「停同步 → 清清单 → 起服务重建」的顺序收尾。
"""

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
CFG_PATH = os.path.join(HERE, "config.json")


def load_cfg():
    if not os.path.exists(CFG_PATH):
        sys.exit(f"缺少配置文件：{CFG_PATH}")
    with open(CFG_PATH, encoding="utf-8") as f:
        return json.load(f)


class MP:
    def __init__(self, cfg):
        self.cfg = cfg
        self.api = cfg["api"].rstrip("/")
        self.token = self._login()

    def _req(self, path, data=None, method=None, timeout=120):
        url = self.api + path
        headers = {"Content-Type": "application/json"}
        if getattr(self, "token", None):
            headers["Authorization"] = "Bearer " + self.token
        body = json.dumps(data).encode() if data is not None else None
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read().decode()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            detail = e.read().decode()[:400]
            raise RuntimeError(f"HTTP {e.code} {path} :: {detail}") from None

    def _login(self):
        data = urllib.parse.urlencode({
            "username": self.cfg["username"],
            "password": self.cfg["password"],
        }).encode()
        req = urllib.request.Request(
            self.api + "/api/v1/login/access-token",
            data=data,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode())["access_token"]

    def ls(self, path):
        r = self._req("/api/v1/storage/list", {
            "storage": self.cfg["storage"],
            "path": path,
        })
        return r.get("data") or []

    def transfer(self, path, name, preview):
        body = {
            "fileitem": {
                "storage": self.cfg["storage"],
                "path": path,
                "type": "dir",
                "name": name,
            },
            "target_storage": self.cfg.get("target_storage", self.cfg["storage"]),
            "transfer_type": self.cfg.get("transfer_type", "move"),
            "preview": bool(preview),
            "scrape": bool(self.cfg.get("scrape", False)),
        }
        return self._req("/api/v1/transfer/manual", body, timeout=560)

    def series_count(self):
        try:
            r = self._req("/api/v1/login/access-token", None, method="GET", timeout=5)
            return r
        except Exception:
            return None


def count_videos(mp, root, name):
    """数一部剧下的视频文件数（递归两层：剧/季/文件）。"""
    total = 0
    try:
        seasons = [x for x in mp.ls(root + "/" + name) if x.get("type") == "dir"]
    except Exception:
        return -1
    for s in seasons:
        try:
            items = mp.ls(root + "/" + name + "/" + s["name"])
        except Exception:
            continue
        for it in items:
            if it.get("type") == "file":
                total += 1
            elif it.get("type") == "dir":
                try:
                    inner = mp.ls(root + "/" + name + "/" + s["name"] + "/" + it["name"])
                    total += sum(1 for x in inner if x.get("type") == "file")
                except Exception:
                    pass
    return total


def cmd_list(mp):
    root = mp.cfg["root"]
    dirs = [x for x in mp.ls(root) if x.get("type") == "dir"]
    print(f"115 {root} —— 共 {len(dirs)} 部\n")
    print(f"{'集数':>5}  剧名")
    print("-" * 60)
    for d in sorted(dirs, key=lambda x: x.get("name", "")):
        n = count_videos(mp, root, d["name"])
        print(f"{n:>5}  {d['name']}")


def targets(mp, args):
    root = mp.cfg["root"]
    dirs = [x for x in mp.ls(root) if x.get("type") == "dir"]
    if args.all:
        return dirs
    if args.show:
        hit = [d for d in dirs if args.show in d["name"]]
        if not hit:
            sys.exit(f"未找到包含「{args.show}」的剧目录")
        if len(hit) > 1:
            sys.exit("匹配到多部，请写更精确：" + "、".join(x["name"] for x in hit))
        return hit
    sys.exit("请指定 --all 或 --show 剧名")


def run(mp, args, preview):
    root = mp.cfg["root"]
    items = targets(mp, args)
    print(f"{'预览' if preview else '执行'}整理 —— {len(items)} 部\n")
    grand_ok = grand_fail = 0
    for d in items:
        name = d["name"]
        try:
            r = mp.transfer(root + "/" + name, name, preview)
        except Exception as e:
            print(f"  ✗ {name}\n      {e}")
            grand_fail += 1
            continue
        data = r.get("data") or {}
        lst = data.get("items") or []
        ok = [x for x in lst if x.get("success")]
        bad = [x for x in lst if not x.get("success")]
        grand_ok += len(ok)
        grand_fail += len(bad)
        mark = "✓" if r.get("success") else "✗"
        print(f"  {mark} {name}  →  {len(ok)} 成功 / {len(bad)} 跳过")
        for x in ok[:2]:
            print(f"       {(x.get('target') or '')}")
        for x in bad[:3]:
            print(f"       跳过: {(x.get('message') or '')[:70]}")
        if len(ok) > 2:
            print(f"       …… 其余 {len(ok) - 2} 个")
    print(f"\n合计：{grand_ok} 成功，{grand_fail} 跳过/失败")
    if not preview and grand_ok:
        print("\n下一步：整理已改变路径，请执行 ./rebuild_strm.sh 让 strm 与媒体库跟上。")


def main():
    ap = argparse.ArgumentParser(description="115 影视存量规范化整理")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list", help="列出所有剧与集数")

    p1 = sub.add_parser("preview", help="预览整理结果（只读）")
    g1 = p1.add_mutually_exclusive_group(required=True)
    g1.add_argument("--all", action="store_true")
    g1.add_argument("--show", metavar="剧名")

    p2 = sub.add_parser("apply", help="真实执行整理")
    g2 = p2.add_mutually_exclusive_group(required=True)
    g2.add_argument("--all", action="store_true")
    g2.add_argument("--show", metavar="剧名")
    p2.add_argument("--yes", action="store_true", help="跳过确认")

    args = ap.parse_args()
    mp = MP(load_cfg())

    if args.cmd == "list":
        cmd_list(mp)
    elif args.cmd == "preview":
        run(mp, args, True)
    elif args.cmd == "apply":
        if not args.yes:
            scope = "全部剧集" if args.all else args.show
            ans = input(f"将对「{scope}」执行真实整理（网盘内移动），确认？[y/N] ").strip().lower()
            if ans not in ("y", "yes"):
                sys.exit("已取消")
        run(mp, args, False)


if __name__ == "__main__":
    main()
