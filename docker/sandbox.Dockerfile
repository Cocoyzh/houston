# Houston 执行沙箱镜像：每次运行起一个一次性容器（S2-D3）。
# 构建：docker/build-sandbox.sh（只把 Rove 的 pyproject.toml + src 放进构建上下文）
#
# 三个 stage：
#   base —— 运行时环境 + 非 root 用户。测试镜像 FROM 它，再装假 Rove，保证测的是同一套环境
#   rove —— base + 装好的 Rove，生产用
# 镜像里没有后端源码、没有 .env、没有数据库驱动；安全参数（cap-drop、只读根、资源上限）
# 不写在镜像里，由 worker 的 docker run 给出：镜像谁都能换，启动参数才是边界。
FROM python:3.13-slim AS base
# git：Agent 要用 git status / diff / log 看自己改了什么。worker 检出时已经建好了 .git。
# 补丁不受影响：patch 由 worker 的私有仓库计算，Agent 怎么改工作区里的 .git 都动不了基线（artifacts.py）。
# safe.directory：工作区的属主是 worker 的用户，不一定是 10001，否则 git 会以"属主不对"为由拒绝。
# 这项检查防的是"读别人仓库里的配置被执行命令"，而容器里工作区本来就完全归 Agent 管，关掉不损失什么
RUN apt-get update \
 && apt-get install --yes --no-install-recommends git \
 && rm -rf /var/lib/apt/lists/* \
 && git config --system --add safe.directory /workspace
# home 指向 /tmp（运行时是 tmpfs）：工具的缓存写在这里，容器一删就没，不混进工作区产物
RUN useradd --uid 10001 --user-group --no-create-home --home-dir /tmp --shell /usr/sbin/nologin agent
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
WORKDIR /workspace
USER 10001:10001

# demo —— base + 演示用的假 Rove（S6-D1），不需要 Rove 源码和 LLM key
FROM base AS demo
COPY demo_agent.py /opt/houston/demo_agent.py

FROM base AS rove
USER root
# rove-src 是构建脚本传进来的具名上下文（--build-context），里面只有 pyproject.toml 和 src/
RUN --mount=type=bind,from=rove-src,target=/src,rw \
    pip install --no-cache-dir /src
USER 10001:10001
