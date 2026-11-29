#!/usr/bin/env bash
# 整理后重建 strm —— 让 strm/Emby 跟上 115 上的新路径
#
# 为什么必须这么做：
#   整理把「剧名 + 文件名」全改了，strm-gen 下一轮会认为原路径的文件全没了。
#   这批待删数量一旦超过 PRUNE_MAX_PERCENT（默认 50%），安全阀会整批跳过，
#   结果是新旧两套 strm 并存（8 集的剧显示 16 个文件）。
#
#   正确姿势是：停同步 → 备份并清空该映射的 /out 与清单 → 起服务全量重建。
#
# 用法：
#   ./rebuild_strm.sh              # 标准流程
#   ./rebuild_strm.sh --purge-dead # 额外清理 Emby 里路径已不存在的僵尸 Series

set -euo pipefail

OUT_DIR="/vol1/1000/docker/strm-gen/strmgen-out"
COMPOSE="/vol1/1000/docker/strm-gen/docker-compose.yml"
KEY="/media/每日更新/电视剧"
WEBHOOK="http://127.0.0.1:5679/refresh"
EMBY="http://127.0.0.1:2345"
TV_HOST="$OUT_DIR/media/每日更新/电视剧"

# 凭证不写进仓库：优先读同目录 secrets.env，其次读环境变量。
# secrets.env 示例（chmod 600，已被 .gitignore 忽略）：
#   STRM_WEBHOOK_TOKEN=你的webhook令牌
#   EMBY_API_KEY=你的Emby密钥
# 也可以直接 export 这两个变量再运行本脚本。
_SECRETS="$(dirname "$0")/secrets.env"
if [ -f "$_SECRETS" ]; then
  # shellcheck disable=SC1090
  . "$_SECRETS"
fi
TOKEN_X="${STRM_WEBHOOK_TOKEN:-}"
EMBY_KEY="${EMBY_API_KEY:-}"

if [ -z "$TOKEN_X" ]; then
  echo "缺少 STRM_WEBHOOK_TOKEN：请在 secrets.env 配置，或 export 后重试" >&2
  exit 1
fi

say() { printf '\n\033[1m%s\033[0m\n' "$*"; }
SUDO() { sudo "$@"; }

if ! sudo -n true 2>/dev/null; then
  echo "需要 sudo 权限，请输入密码："
  sudo -v || exit 1
fi

say "1/5 停止 strm-gen"
SUDO docker compose -f "$COMPOSE" stop

say "2/5 备份 /out 并清空电视剧目录"
if [ -d "$TV_HOST" ]; then
  BAK="/vol1/1000/docker/strm-gen/tv_backup_$(date +%Y%m%d%H%M%S)"
  mv "$TV_HOST" "$BAK"
  N=$(find "$BAK" -name '*.strm' | wc -l)
  echo "   已备份到 $BAK（$N 个 strm）"
else
  echo "   目录不存在，跳过"
fi

say "3/5 清空清单里该映射的记录"
python3 - "$OUT_DIR" "$KEY" <<'PY'
import json, os, sys
root, key = sys.argv[1], sys.argv[2]
mf = os.path.join(root, ".strm_manifest.json")
if not os.path.exists(mf):
    print("   无清单文件，跳过")
    raise SystemExit
m = json.load(open(mf, encoding="utf-8"))
paths = m.get("paths") or {}
old = len(paths.pop(key, []) or [])
m["paths"] = paths
tmp = mf + ".tmp"
json.dump(m, open(tmp, "w", encoding="utf-8"), ensure_ascii=False)
os.replace(tmp, mf)
print(f"   已移除 {old} 条记录，保留其它映射：{list(paths.keys())}")
PY

say "4/5 启动 strm-gen 并触发全量同步"
SUDO docker compose -f "$COMPOSE" up -d >/dev/null
sleep 15
curl -s -o /dev/null -w "   health: %{http_code}\n" http://127.0.0.1:5679/health
curl -s -m 30 -X POST -H "X-Webhook-Token: $TOKEN_X" "$WEBHOOK" >/dev/null
echo "   已触发，等待同步（约 3 分钟）"

say "5/5 查看结果"
for i in $(seq 1 12); do
  sleep 20
  if tail -c 4000 "$OUT_DIR/run.log" 2>/dev/null | grep -q '\[DONE\]'; then
    break
  fi
done
tail -c 3000 "$OUT_DIR/run.log" | tr -d '\r' | grep -aE '^\[OK\]|^\[PRUNE\]|^\[SYNC\]|^\[DONE\]|^\[WARN\]' | tail -25

if [ "${1:-}" = "--purge-dead" ]; then
  if [ -z "$EMBY_KEY" ]; then
    say "附加：跳过僵尸清理（未配置 EMBY_API_KEY）"
  else
  say "附加：清理路径已不存在的僵尸 Series"
  python3 - "$EMBY" "$EMBY_KEY" "$TV_HOST" <<'PY'
import json, os, sys, urllib.parse, urllib.request, urllib.error
emby, key, tv_host = sys.argv[1], sys.argv[2], sys.argv[3]
prefix = "/media/每日更新/电视剧/"
def get(u):
    return json.load(urllib.request.urlopen(u, timeout=90))
u = f"{emby}/emby/Items?Recursive=true&IncludeItemTypes=Series&Fields=Path&Limit=5000&api_key={key}"
items = [s for s in get(u).get("Items", []) if (s.get("Path") or "").startswith(prefix)]
dead = []
for s in items:
    rel = s["Path"][len(prefix):]
    if not os.path.isdir(os.path.join(tv_host, rel)):
        dead.append(s)
print(f"   扫描 {len(items)} 个 Series，路径失效 {len(dead)} 个")
for s in dead:
    req = urllib.request.Request(f"{emby}/emby/Items/{s['Id']}?api_key={key}", method="DELETE")
    try:
        code = urllib.request.urlopen(req, timeout=90).status
    except urllib.error.HTTPError as e:
        code = e.code
    print(f"   DEL {s.get('Name')} ({s['Id']}) -> {code}")
PY
  fi
fi

say "完成"
echo "   strm 总数：$(find "$TV_HOST" -name '*.strm' 2>/dev/null | wc -l)"
