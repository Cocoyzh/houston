#!/usr/bin/env bash
# 构建 Houston 沙箱镜像。
#   ROVE_SRC   Rove 项目目录（默认 ~/Projects/CodeHarness）
#   IMAGE      镜像名（默认 houston-sandbox:dev，与 settings.sandbox_image 一致）
#
# 为什么要先拷到临时目录：Rove 项目根目录里有 .env、.venv、.git。直接把它当构建上下文，
# 这些都会被发给 dockerd，一条写错的 COPY 就会把密钥打进镜像层。临时目录里只放需要的两样。
set -euo pipefail

ROVE_SRC="${ROVE_SRC:-$HOME/Projects/CodeHarness}"
IMAGE="${IMAGE:-houston-sandbox:dev}"
HERE="$(cd "$(dirname "$0")" && pwd)"

stage="$(mktemp -d)"
trap 'rm -rf "$stage"' EXIT
cp "$ROVE_SRC/pyproject.toml" "$stage/"
rsync -a --exclude '__pycache__' --exclude '*.pyc' "$ROVE_SRC/src" "$stage/"

docker build \
  --file "$HERE/sandbox.Dockerfile" \
  --target agents \
  --build-context rove-src="$stage" \
  --tag "$IMAGE" \
  "$HERE"
echo "built $IMAGE"
