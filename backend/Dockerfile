# 后端镜像（S6-D1）：api、worker、迁移共用，启动命令由 compose 决定。
FROM python:3.13-slim AS deps
COPY --from=ghcr.io/astral-sh/uv:0.12.7 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /srv
# 先只复制依赖清单：改业务代码时，装依赖这一层直接用缓存
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project

FROM python:3.13-slim
# git：api 用 ls-remote 解析分支，worker 用它拉代码、算 patch
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
# 只有 docker 命令行，没有 dockerd：worker 用它向宿主机的 dockerd 发指令
COPY --from=docker:28-cli /usr/local/bin/docker /usr/local/bin/docker
# uid 和沙箱（docker/sandbox.Dockerfile）相同：在 Linux 上，worker 建的工作区沙箱才写得进去，反过来也读得到
RUN useradd --uid 10001 --user-group --create-home houston
WORKDIR /srv
COPY --from=deps /srv/.venv .venv
COPY alembic.ini ./
COPY migrations migrations
COPY app app
ENV PATH=/srv/.venv/bin:$PATH PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER 10001:10001
# exec 写法，外面不包 sh：SIGTERM 才能直接到达 uvicorn
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
