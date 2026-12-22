from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
import uuid
from pathlib import Path
from typing import Literal

class Settings(BaseSettings):
    # hide_input_in_errors：密钥格式不对时启动会报错，默认的报错里带着原值，会进日志（SecretStr 挡不住这一处）
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", hide_input_in_errors=True)
    # 只给 seed、脚本和测试用。S5-D1 起接口不再读它，当前用户一律来自凭证（api/deps.py）
    dev_user_id: uuid.UUID = uuid.UUID("00000000-0000-0000-0000-000000000001")
    database_url: str
    test_database_url: str = (
        "postgresql+asyncpg://agentrunner:agentrunner@localhost:54329/agentrunner_test"
    )

    # 鉴权（S5-D1）。JWT 密钥：谁拿到它谁就能冒充任何用户，所以只从环境变量读，也没有默认值，
    # 没配就启动失败。生成：python3 -c "import secrets; print(secrets.token_urlsafe(32))"
    # SecretStr：打印 settings 或进了异常信息时只显示 **********。
    # 已知限制：worker 用同一个 Settings，也会读到这个它用不上的密钥
    jwt_secret: SecretStr = Field(min_length=32)
    # 有效期越长，JWT 被偷后能用的时间越长（签发后无法单独撤回）；越短，用户越常重新登录
    jwt_expires_seconds: int = Field(24 * 3600, gt=0)
    # 登录 Cookie 只走 HTTPS（S6-D1）。本机演示是 http，默认关；上了 HTTPS 必须打开，否则 JWT 会在明文请求里传出去
    session_cookie_secure: bool = False

    # 加密用户 LLM key 的主密钥（P0，core/secretbox.py）：64 个十六进制字符 = 32 字节。只给 api 和代理。
    # 不配 = 不能保存 key（503），其他功能照常，所以 worker 和迁移不用给。
    # 丢了或换了，已保存的 key 全部打不开，用户要重新填。生成：python3 -c "import secrets; print(secrets.token_hex(32))"
    llm_key_secret: SecretStr | None = None
    # 提交 rove 任务时必须选一把 key。演示模式的假 Rove 不调用模型，所以默认不要求
    llm_key_required: bool = False
    # LLM 代理（P0，app/proxy）。沙箱里的 Rove 用这个地址当 LLM_BASE_URL，所以要写沙箱看得到的地址
    llm_proxy_url: str = "http://proxy:8000"
    # 同一个任务同时最多几个调用。上限是"用量记完才看得到"，已经放行的仍会跑完，所以它也决定了最多超出多少
    llm_max_concurrent_calls: int = Field(2, ge=1)

    # RoveExecutor：环境变量里用 JSON 写，如 ROVE_COMMAND='["rove", "run"]'
    # docker 沙箱下这是容器里的命令；local 下在宿主机 PATH 里解析
    # full_access：Rove 默认的 workspace 模式会把 python3、pytest 这类命令判成"需要审批"，
    # headless 下没有人可问就一律拒绝，Agent 连测试都跑不了（S2-D5 e2e 实测）。
    # 隔离靠的是一次性容器（cap-drop、只读根、资源上限），不靠 Rove 的审批；硬拒绝和越界写入在此模式下仍然生效。
    # 只在 sandbox=docker 时这么配：sandbox=local 跑在宿主机上，应在环境变量里改回 workspace
    rove_command: list[str] = ["rove", "run", "--approval-mode", "full_access"]
    # PiExecutor：RPC 模式启动，禁用项目 .pi/ 信任、扩展、MCP、技能、模板与主题发现
    pi_command: list[str] = ["pi", "--mode", "rpc", "-na", "-ne", "--no-mcp", "-ns", "-np", "--no-themes"]
    # Pi 的默认 thinking effort（配合 models.json 的 reasoning + forceAdaptiveThinking 发 output_config.effort）
    pi_thinking_level: Literal["off", "minimal", "low", "medium", "high", "xhigh", "max"] = "high"
    # 必须在 Colima 共享给 VM 的目录下（~/.colima/default/colima.yaml 的 mounts），否则 --mount 报错；
    # 不放仓库里：Agent 写的东西不该出现在源码树中
    workspace_root: Path = Path.home() / "houston-workspaces"
    rove_kill_grace: float = 5.0

    # 沙箱（S2-D3）。local 只是宿主机子进程，不是隔离边界，仅供开发
    sandbox: Literal["docker", "local"] = "docker"
    sandbox_prefix: str = "houston"  # 容器名 houston-<task_id>-<attempt>、label houston.*
    sandbox_image: str = "houston-sandbox:dev"  # docker/build-sandbox.sh 构建
    sandbox_cpus: float = 1.0
    sandbox_memory: str = "1g"
    sandbox_pids_limit: int = 256
    sandbox_tmpfs_size: str = "64m"  # 远小于 sandbox_memory：tmpfs 计入容器内存
    sandbox_user: str = "10001:10001"
    # P0-3：LLM 代理的容器名。配了，选了 key 的任务会建一个只连着代理的网络；不配，沙箱一律断网
    sandbox_proxy_container: str | None = None
    # 沙箱网络从这里切 /28 子网。不能和机器上已有的网段重叠（公司内网、VPN 常用 10.x，冲突就换一段）
    sandbox_network_pool: str = "10.213.0.0/16"

    # 产物（S2-D4）：patch 与测试输出各自的大小上限；测试命令的总超时
    artifact_max_bytes: int = 5 << 20
    test_timeout: float = 600.0

    # 仓库来源（S2-D5）：POST /tasks 里 ls-remote 的总超时。请求在等它，越短越好；
    # 但走代理时实测一次 ls-remote 要 20 多秒（2026-11-13，本机），太短会把正常请求误判成 503
    git_resolve_timeout: float = 30.0
    # 仓库检出上限（防 git bomb）：默认 10 万文件 / 500 MiB，覆盖大型 monorepo，同时挡住百万级 git bomb
    repo_max_files: int = Field(100_000, ge=1)
    repo_max_bytes: int = Field(500 << 20, ge=1)

    # Redis："有新事件"的通知（S3-D5）和限流计数（S5-D3）。都是丢了也没关系的数据，数据库仍是唯一真相源
    redis_url: str = "redis://localhost:63799/0"

    # 限流（S5-D3）：每分钟的次数，滑动窗口。按什么计数见 api/limits.py
    rate_limit_prefix: str = "rl"  # Redis key 前缀；测试每个用例换一个，互不影响
    submit_limit_per_minute: int = Field(10, ge=1)  # 按用户
    login_limit_per_minute: int = Field(10, ge=1)  # 按 IP + 用户名
    register_limit_per_minute: int = Field(10, ge=1)  # 按 IP

    # 每个用户最多同时跑几个任务（S5-D3），认领时检查，超出的继续排队，不会被拒绝。
    # 3 是默认值，不是算出来的：要小于 worker 总数，否则一个人仍然能占满；太小又会让 worker 闲着
    max_running_per_user: int = Field(3, ge=1)

    # 事件流 SSE（S3-D1）
    # S3-D5 起，平时由 Redis 通知唤醒读者，下面两个间隔都是兜底：
    sse_poll_interval: float = 0.5  # Redis 不可用时退化成轮询，每轮查库的间隔
    # 订阅正常时，最多等这么久没收到通知也自己查一次库。兜的是"通知丢了"（pub/sub 至多一次）：
    # 丢一条通知，日志最多晚这么久；代价是每条空闲的 SSE 每隔这么久一次主键查询
    sse_notify_timeout: float = 5.0
    sse_heartbeat_interval: float = 15.0  # 这么久没发任何东西就发一行 ": ping"，防代理掐掉空闲连接
    sse_retry_ms: int = 2000  # 告诉浏览器断线后多久重连
    sse_batch_size: int = 200  # 每轮最多读多少条；积压时不睡眠，下一轮立刻接着读

    # 运行中取消（S3-D2）：看门狗查 cancel_requested 的间隔。
    # 取消延迟 ≈ 这个间隔 + rove_kill_grace；每个运行中的任务每个间隔一次主键查询
    cancel_poll_interval: float = 1.0

    # 总超时（S3-D3）：从执行器开始跑算起，checkout、Rove、跑测试都算在内（平台层，和执行器无关）。
    # 要明显大于内层超时之和（test_timeout + git fetch），否则内层的超时永远轮不到触发。
    # 已知限制：每次 attempt 各自计时。S4 重派后秒表从零开始，总时长最多 task_timeout × attempt 上限；
    # 演进方向是认领时在数据库里写一个固定的 deadline_at
    task_timeout: float = Field(3600.0, gt=0)

    # 租约与心跳（S4-D1）。租约的到期时间由数据库的 now() 计算，回收器也用数据库的 now() 判断，同一个时钟
    # 间隔约为 TTL 的 1/3：连续丢两次心跳租约仍然有效；每个运行中的任务每个间隔一次主键 UPDATE
    lease_seconds: float = Field(30.0, gt=0)
    heartbeat_interval: float = Field(10.0, gt=0)

    # 回收器（S4-D2）。每个 worker 进程跑一个回收循环，多个回收器同时跑也安全（条件 UPDATE），只是多几次查询。
    # worker 失联到任务被收回，最多约 lease_seconds + reaper_interval
    reaper_interval: float = Field(10.0, gt=0)
    # 工作区清理循环（P0.5）：删已删除任务的目录、已归档任务的工作区。不急，十分钟一轮
    workspace_gc_interval: float = Field(600.0, gt=0)
    # 最多执行几次（含第一次）。回收时 attempt >= max_attempts 就进 DEAD，不再放回队列：
    # 毒任务（每次都把 worker 弄死或卡住）不能无限循环，也不能轮流打死整个 worker 集群
    max_attempts: int = Field(3, ge=1)

    # 追踪（S5-D4）：OTLP/HTTP 的接收地址，如 http://localhost:4318/v1/traces（compose 里的 Jaeger）。
    # 不配 = 不启用：不安装 TracerProvider，OTel 的 API 全是空操作，不产生任何 span。
    # 新任务的 trace_context 一般为 NULL；例外是请求头自带 traceparent：空操作的 span 仍会把它原样往下传，
    # 于是会被存下来（无害，worker 这边同样是空操作）。
    # 测试自己安装一个带 InMemory 导出器的 provider（tests/conftest.py）。
    # 不给默认地址：没起 Jaeger 的机器上，进程退出时 shutdown 会对着没人监听的端口重试（实测约 8 秒）
    otel_endpoint: str | None = None
    # 浏览器能打开的 Jaeger 地址，如 http://localhost:16686。和上面不同：那是容器网络里发数据用的。不配 = 页面不显示链接
    trace_ui_url: str | None = None

    @field_validator("llm_key_secret")
    @classmethod
    def _is_256_bit_hex(cls, v: SecretStr | None) -> SecretStr | None:
        # 启动时就报错，不要等用户保存 key 时才发现
        if v is not None:
            raw = v.get_secret_value()
            if len(raw) != 64 or not set(raw) <= set("0123456789abcdefABCDEF"):
                raise ValueError("must be 64 hex characters")
        return v

    @model_validator(mode="after")
    def _heartbeat_faster_than_lease(self) -> "Settings":
        if self.heartbeat_interval >= self.lease_seconds:
            raise ValueError("heartbeat_interval 必须小于 lease_seconds，否则每次续租之间租约都会过期")
        return self


settings = Settings()
