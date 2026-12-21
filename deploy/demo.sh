#!/usr/bin/env bash
# 演示完整流程。在 api 容器里跑 demo.py，宿主机不需要装 Python；请求照样经过 nginx，和浏览器走同一条路。
#   deploy/demo.sh           登录 → 提交 → 实时日志 → 越权检查 → 产物
#   deploy/demo.sh --crash   执行到一半强杀 worker，看任务从检查点继续
set -euo pipefail
cd "$(dirname "$0")"
. ./lib.sh

case "${1:-}" in
  "") crash= ;;
  --crash) crash=1 ;;
  *) echo "用法：$0 [--crash]" >&2; exit 2 ;;
esac
web="$(docker compose port web 80)" || { echo "全栈没有启动，先运行 deploy/up.sh" >&2; exit 1; }
public="http://${web/127.0.0.1/localhost}"

if [ -z "$crash" ]; then
  docker compose exec -T -e PUBLIC_URL="$public" api python -u - < demo.py
  exit
fi

# demo.py 看到第 2 个检查点后打印一行 CRASH_NOW <task_id>，由这里去杀：api 容器里没有 docker.sock
docker compose exec -T -e PUBLIC_URL="$public" -e CRASH=1 api python -u - < demo.py | while IFS= read -r line; do
  case "$line" in
    "CRASH_NOW "*)
      task="${line#CRASH_NOW }"
      for c in $(docker compose ps -q worker); do
        # 不用 grep -q：它提前退出会让 docker logs 收到 SIGPIPE，pipefail 下整条管道算失败
        if docker logs "$c" 2>&1 | grep "claimed task_id=$task" >/dev/null; then
          docker kill --signal KILL "$c" >/dev/null
          echo "   >>> kill -9 worker 容器 ${c:0:12}，租约 30 秒后过期，等别的 worker 接手 …"
          docker start "$c" >/dev/null  # 手动 kill 的容器不会自动重启，补回来
        fi
      done ;;
    *) printf '%s\n' "$line" ;;
  esac
done
