#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
把「115 影视全自动整理」的配置写回 MoviePilot，保证重建容器后仍在。

会持久化两处：
  1) systemconfig.Directories
     - 115电视剧：剧集原地整理
     - 115纠错-TV源电影库：源在电影库但 TMDB 判为电视剧 → 搬到电视剧库
     - 115纠错-MOVIE源剧库：源在电视剧库但 TMDB 判为电影 → 搬到电影库
     这两条是「类型错配纠正」的关键：教父插件按正则猜类型猜错时，
     MoviePilot 仍能用 TMDB 结果把资源搬到正确的库。
  2) /config/app.env 的 TV_RENAME_FORMAT
     剧集目录名带 {tmdbid=xxx}，Emby 扫到即可按 ID 直接刮削，
     等于把刮削前置到「重命名」这一步。

所有 u115 目录配置的 scraping 必须是 True：这是「前置刮削」的总开关，
MoviePilot 整理时会把 tvshow.nfo / poster.jpg / 分集 nfo 图片写回 115，
再由 strm-gen 1.1.12+ 同步进 Emby 容器。若这里是 False，Emby 只有
{tmdbid=} 身份、拿不到海报/简介/真实集名（2026-11-29 实测结论）。

用法：
    ./restore_config.py --check    # 只检查现状，不写入
    ./restore_config.py --apply    # 写入并提示重启

两个配置的落点都是容器外的持久化位置：
  - Directories 在 postgres 数据卷里
  - app.env 在 /vol1/1000/docker/moviepilot/config/（宿主 bind mount）
所以 docker compose down/up、容器重建都不会丢；只有删库或换配置目录才需要重跑本脚本。
"""

import argparse
import json
import subprocess
import sys

PG_CONTAINER = "moviepilot-postgres"
MP_CONTAINER = "moviepilot-v3"
APP_ENV = "/config/app.env"

TV_RENAME_FORMAT = (
    "TV_RENAME_FORMAT='{{title}}{% if year %} ({{year}}){% endif %}"
    "{% if tmdbid %} {tmdbid={{tmdbid}}}{% endif %}"
    "/Season {{(season|string).zfill(2)}}"
    "/{{title}} - {{season_episode}}{{fileExt}}'"
)


def _entry(name, priority, media_type, download_path, library_path):
    return {
        "name": name,
        "notify": True,
        "storage": "u115",
        "priority": priority,
        "renaming": True,
        "scraping": True,   # 前置刮削：nfo/图片写回 115，供 strm-gen 同步进 Emby
        "media_type": media_type,
        "library_path": library_path,
        "monitor_mode": "fast",
        "monitor_type": "monitor",
        "download_path": download_path,
        "transfer_type": "move",
        "media_category": None,
        "overwrite_mode": "never",
        "library_storage": "u115",
        "media_category_id": None,
        "library_type_folder": False,
        "download_type_folder": False,
        "library_category_folder": False,
        "download_category_folder": False,
    }


DIRECTORY_ENTRIES = [
    _entry("115电视剧", 1, "电视剧", "/影视库/电视剧", "/影视库/电视剧"),
    _entry("115电影", 3, "电影", "/影视库/电影/", "/影视库/电影/"),
    _entry("115纠错-TV源电影库", 4, "电视剧", "/影视库/电影/", "/影视库/电视剧/"),
    _entry("115纠错-MOVIE源剧库", 5, "电影", "/影视库/电视剧/", "/影视库/电影/"),
]


def sh(cmd, check=True):
    r = subprocess.run(cmd, shell=True, capture_output=True, text=True)
    if check and r.returncode != 0:
        sys.exit(f"命令失败：{cmd}\n{r.stderr[:400]}")
    return r.stdout.strip()


def read_directories():
    sql = "select value::text from systemconfig where key='Directories'"
    out = sh(
        f"docker exec {PG_CONTAINER} psql -U moviepilot -d moviepilot -t -A -c \"{sql}\""
    )
    return json.loads(out) if out else []


def current_rename_format():
    return sh(f"docker exec {MP_CONTAINER} sh -c \"grep '^TV_RENAME_FORMAT=' {APP_ENV}\"",
              check=False)


def check():
    dirs = read_directories()
    by_name = {d.get("name"): d for d in dirs}
    print("=== 目录配置 ===")
    for std in DIRECTORY_ENTRIES:
        d = by_name.get(std["name"])
        if not d:
            print(f"  ✗ 缺少「{std['name']}」")
            continue
        drift = {k: (d.get(k), v) for k, v in std.items() if d.get(k) != v}
        print(f"  {'✓' if not drift else '⚠'} {std['name']}: {d.get('download_path')} → {d.get('library_path')}")
        if drift:
            print(f"      偏差：{drift}")
    print(f"  当前共 {len(dirs)} 条目录配置")

    print("\n=== 重命名模板 ===")
    cur = current_rename_format()
    print(f"  当前：{cur or '(未设置)'}")
    print("  " + ("✓ 已是规范模板（带 tmdbid）" if cur == TV_RENAME_FORMAT else "⚠ 与标准不同"))


def apply():
    dirs = read_directories()
    for std in DIRECTORY_ENTRIES:
        idx = next((i for i, d in enumerate(dirs) if d.get("name") == std["name"]), None)
        if idx is None:
            dirs.append(std)
            action = "追加"
        else:
            # 保留线上已有字段（不同版本 MoviePilot 的目录配置字段可能更多），
            # 只用标准条目覆盖同名键，避免整条替换把其他配置抹掉。
            merged = dict(dirs[idx])
            merged.update(std)
            dirs[idx] = merged
            action = "更新"
        print(f"✓ 目录配置 {action}「{std['name']}」")
    payload = json.dumps(dirs, ensure_ascii=False).replace("'", "''")
    sql = f"update systemconfig set value = '{payload}'::json where key='Directories'"
    sh(f"docker exec {PG_CONTAINER} psql -U moviepilot -d moviepilot -c \"{sql}\"")
    print(f"  共 {len(dirs)} 条目录配置")

    # 改 app.env 用容器内 python，避免 shell 吃掉花括号
    code = (
        "import shutil,datetime\n"
        "p='/config/app.env'\n"
        "shutil.copy2(p,p+'.bak-'+datetime.datetime.now().strftime('%Y%m%d%H%M%S'))\n"
        "new=" + repr(TV_RENAME_FORMAT) + "\n"
        "lines=open(p,encoding='utf-8').read().splitlines()\n"
        "out=[new if l.startswith('TV_RENAME_FORMAT=') else l for l in lines]\n"
        "open(p,'w',encoding='utf-8').write('\\n'.join(out)+'\\n')\n"
        "print([l for l in out if l.startswith('TV_RENAME_FORMAT=')][0][:140])\n"
    )
    b64 = subprocess.run(
        ["python3", "-c", "import base64,sys;print(base64.b64encode(sys.stdin.read().encode()).decode())"],
        input=code, capture_output=True, text=True,
    ).stdout.strip()
    out = sh(
        f"docker exec {MP_CONTAINER} sh -c \"echo '{b64}' | base64 -d > /tmp/_fmt.py && python3 /tmp/_fmt.py\""
    )
    print(f"✓ 重命名模板已写入：{out}")

    print("\n需要重启 MoviePilot 才能生效：")
    print(f"  docker restart {MP_CONTAINER}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    if a.apply:
        apply()
    else:
        check()


if __name__ == "__main__":
    main()
