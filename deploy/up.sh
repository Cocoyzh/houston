#!/usr/bin/env bash
# 一条命令启动全栈。只要求装了 Docker（含 compose 和 buildx）。可以重复运行。
#   deploy/up.sh          演示模式：假 Rove，不需要 LLM key
#   deploy/up.sh --rove   真 Rove：要有 Rove 源码（ROVE_SRC），LLM key 由每个用户在网页的“模型”页填写
set -euo pipefail
cd "$(dirname "$0")"

mode=demo
case "${1:-}" in
  "") ;;
  --rove) mode=rove ;;
  *) echo "用法：$0 [--rove]" >&2; exit 2 ;;
esac

docker info >/dev/null 2>&1 || { echo "连不上 Docker，请先启动它（Colima：colima start）" >&2; exit 1; }

# 密钥只在第一次生成，之后沿用：PG 的密码写在数据卷里，换了就连不上；JWT 密钥换了所有人都要重新登录
random_hex() { od -An -N32 -tx1 /dev/urandom | tr -d ' \n'; }
if [ ! -f .env ]; then
  (umask 077; cat > .env <<EOF
# deploy/up.sh 生成，不要提交。改完重新运行 up.sh
POSTGRES_PASSWORD=$(random_hex)
JWT_SECRET=$(random_hex)
# 工作区在宿主机上的绝对路径。用 Colima 时必须在它共享给虚拟机的目录下
WORKSPACE_ROOT=$HOME/houston-workspaces/stack
EOF
  )
  echo "已生成 deploy/.env"
fi
# 旧的 .env 里没有这一项，补上（P0）。和 PG 密码一样只生成一次：换了它，已保存的 LLM key 全部打不开
if ! grep -q '^LLM_KEY_SECRET=' .env; then
  printf '\n# 加密用户 LLM key 的主密钥。丢了只能让用户重新填 key\nLLM_KEY_SECRET=%s\n' "$(random_hex)" >> .env
fi
workspace_root="$(sed -n 's/^WORKSPACE_ROOT=//p' .env)"
case "$workspace_root" in
  /*) ;;
  *) echo "deploy/.env 里的 WORKSPACE_ROOT 必须是绝对路径" >&2; exit 1 ;;
esac
mkdir -p "$workspace_root"

# 以下几项每次现算，不写进 .env
# docker.sock 的属组：从容器里看，Mac 上看到的才是虚拟机里的那个
DOCKER_GID="$(docker run --rm -v /var/run/docker.sock:/s alpine:3.22 stat -c %g /s)"
export DOCKER_GID
if [ "$(uname)" = Linux ]; then
  # 容器里的用户是 10001，目录是当前用户建的，不改属主就写不进去。Mac 的文件共享不检查这个
  docker run --rm -v "$workspace_root:/w" alpine:3.22 chown 10001:10001 /w
fi

if [ "$mode" = rove ]; then
  export LLM_KEY_REQUIRED=true
  export SANDBOX_IMAGE=houston-sandbox:dev
  export ROVE_COMMAND='["rove", "run", "--approval-mode", "full_access"]'
  ../docker/build-sandbox.sh
else
  export SANDBOX_IMAGE=houston-sandbox:demo
  export ROVE_COMMAND='["python", "/opt/houston/demo_agent.py"]'
  docker build --quiet --file ../docker/sandbox.Dockerfile --target demo --tag "$SANDBOX_IMAGE" ../docker
fi

docker compose build
docker compose up --detach --wait --remove-orphans

web="$(docker compose port web 80)"
echo
echo "已启动（$mode 模式）：http://${web/127.0.0.1/localhost}"
echo "演示：deploy/demo.sh    关闭：deploy/down.sh"
