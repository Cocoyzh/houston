#!/usr/bin/env bash
# 关闭全栈。deploy/down.sh 保留数据；deploy/down.sh --purge 连数据库、工作区和密钥一起删掉
set -euo pipefail
cd "$(dirname "$0")"
. ./lib.sh

purge=false
case "${1:-}" in
  "") ;;
  --purge) purge=true ;;
  *) echo "用法：$0 [--purge]" >&2; exit 2 ;;
esac
[ -f .env ] || { echo "没有 deploy/.env，全栈没有启动过"; exit 0; }
workspace_root="$(sed -n 's/^WORKSPACE_ROOT=//p' .env)"

# 先停 worker，否则它可能在清理之后又启动新的沙箱
docker compose stop worker
# 沙箱是 worker 让 dockerd 创建的，不在 compose 清单里，compose down 管不到，按标签清理
sandboxes="$(docker ps -aq --filter label=houston-stack.managed=1)"
[ -z "$sandboxes" ] || docker rm -f $sandboxes >/dev/null
# 沙箱网络同理（P0-3）。先把代理断开，网络上还有成员时删不掉
for net in $(docker network ls -q --filter label=houston-stack.managed=1); do
  docker network disconnect -f "$net" houston-proxy >/dev/null 2>&1 || true
  docker network rm "$net" >/dev/null
done

if ! $purge; then
  docker compose down
  exit 0
fi
docker compose down --volumes
# 文件属主可能是 10001，当前用户删不掉，所以在容器里删。只删任务目录（名字是 UUID），
# WORKSPACE_ROOT 万一被误配成别的目录，也不会把里面的东西清空
docker run --rm -v "$workspace_root:/w" alpine:3.22 sh -c '
  for d in /w/*; do
    case "${d#/w/}" in ????????-????-????-????-????????????) rm -rf "$d" ;; esac
  done'
rm -f .env
echo "数据库、工作区和 deploy/.env 已删除"
