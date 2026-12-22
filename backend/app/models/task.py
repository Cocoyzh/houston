import uuid
from datetime import datetime
from enum import Enum

from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy import Boolean, Uuid, String, ForeignKey, DateTime, false, func, Text, Index, Integer, UniqueConstraint, CheckConstraint
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy import Enum as SAEnum
from app.core.tracing import trace_url
from app.db.base import Base

class TaskStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    # S4-D2：回收器的熔断出口。和 FAILED 的区别在"谁知道什么"：FAILED 由执行它的 worker 写，知道结果；
    # DEAD 由回收器写，意思是"执行了 max_attempts 次，每次 worker 都失联了，平台放弃"，结果未知，要人排查
    DEAD = "dead"

class ExecutorType(str, Enum):
    MOCK = "mock"
    ROVE = "rove"
    PI = "pi"

class Task(Base):
    __tablename__ = "tasks"
    __table_args__ = (
        Index("ix_tasks_status_created_at", "status", "created_at"),
        # 回收器（S4-D2）：只扫 RUNNING 的行，部分索引的大小和运行中任务数成正比，和表的总行数无关。
        # 查询的 WHERE 必须带 status = 'RUNNING' 才用得上它。注意库里存的是枚举名（大写），不是值
        Index(
            "ix_tasks_running_lease_expires_at",
            "lease_expires_at",
            postgresql_where="status = 'RUNNING'",
        ),
        # 列表游标分页（S1-D6）：等值列 user_id 在前，排序列 (created_at, id) 在后；
        # ORDER BY 全 DESC 时走 Index Scan Backward，不需要在索引里声明 DESC
        Index("ix_tasks_user_id_created_at_id", "user_id", "created_at", "id"),
        # 幂等提交（S1-D5）：同一用户的同一个 key 只能对应一个任务。
        # key 为 NULL 时互不相等，所以不带 key 的请求不受影响
        UniqueConstraint("user_id", "idempotency_key", name="uq_tasks_user_idempotency_key"),
        # 仓库来源（S2-D5）：要么都为空（调研类任务），要么都有值（代码任务钉死在某个 commit）。
        # 只有 URL 没有 SHA，worker 不知道 checkout 哪个版本；只有 SHA 没有 URL，不知道是哪个仓库
        CheckConstraint(
            "(repo_url IS NULL) = (commit_sha IS NULL)",
            name="ck_tasks_repo_url_commit_sha_paired",
        ),
        # 完整的小写十六进制 SHA：SHA-1 是 40 位，SHA-256 仓库是 64 位。
        # 不接受缩写（abc123）：缩写会随仓库增长变得有歧义，钉不住版本
        CheckConstraint(
            "commit_sha ~ '^[0-9a-f]{40}([0-9a-f]{24})?$'",
            name="ck_tasks_commit_sha_format",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id"))
    title: Mapped[str] = mapped_column(String(200))
    prompt: Mapped[str] = mapped_column(Text)
    # Rove 结束后 worker 在同一个沙箱里跑的命令，输出存为 test_output 产物（S2-D4）。
    # 来自提交者而不是仓库：Agent 能改仓库里的任何文件，包括测试脚本
    test_command: Mapped[str | None] = mapped_column(Text)
    # 提交时由服务端 ls-remote 把分支解析成 commit_sha，worker 按 SHA 拉取，重试时拿到的是同一份代码
    repo_url: Mapped[str | None] = mapped_column(Text)
    commit_sha: Mapped[str | None] = mapped_column(String(64))
    # 用户填的分支或标签（P0.5），NULL = 默认分支。只用来显示和"重跑 / 下次默认填什么"：
    # 代码以 commit_sha 为准，分支之后再怎么动，这个任务（包括后面的每一轮）都是那一个 commit
    ref: Mapped[str | None] = mapped_column(String(255))
    executor_type: Mapped[str] = mapped_column(String(20), default=ExecutorType.MOCK.value, server_default=ExecutorType.MOCK.value)
    status: Mapped[TaskStatus] = mapped_column(SAEnum(TaskStatus, name="task_status"), default=TaskStatus.PENDING)
    idempotency_key: Mapped[str | None] = mapped_column(String(255))
    attempt: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # 多轮对话（P0.5）：当前是第几轮，以及这一轮开始前 attempt 的值（这一轮的第一个 attempt 是它 + 1）。
    # attempt 跨轮继续往上加、从不重置：fencing 靠"attempt 只增不减"挡住上一轮的僵尸 worker。
    # 所以"这一轮执行了几次"要用 attempt - turn_start_attempt 算，回收器的熔断按这个数，不按 attempt
    turn: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    turn_start_attempt: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # 归档（P0.5）：列表默认不显示；worker 的清理循环会删掉它的工作区（产物留着）。只有终态的任务能归档
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # 认领者与租约：pending 时为空，认领时写入；S4 的回收器按 lease_expires_at 判断 worker 是否失联
    worker_id: Mapped[str | None] = mapped_column(String(64))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # 这个任务已分配出去的最大事件序号（S3-D1），见 TaskEvent.seq
    event_seq: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # 运行中取消（S3-D2）：这是"意图"，由 API 写；status=CANCELLED 是"事实"，由执行它的 worker 停完沙箱后写。
    # 单独一列而不是新增一个 CANCELLING 状态：状态机和 fencing 条件（WHERE status=RUNNING）都不用动
    cancel_requested: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    # 追踪（S5-D4）：建任务时 API 所在 span 的 W3C 上下文，如 {"traceparent": "00-<trace_id>-<span_id>-01"}。
    # worker 认领后用它当 task.execute 的父亲，API 和 worker 的 span 才在同一条 trace 里。
    # 存整个 carrier 而不只是 trace_id：挂到谁下面要 span_id，是否采样要 flags。
    # 和其他列在同一条 INSERT 里写入：任务一旦对 worker 可见，这一列就已经在了。NULL = 没启用追踪或老任务
    trace_context: Mapped[dict | None] = mapped_column(JSONB)
    # 用哪把 LLM key、哪个模型（P0）。提交时就定下来：之后用户改了 key 的默认模型，或者任务被重派，都不受影响。
    # key 被删掉时这一列变 NULL，任务还在；llm_model 有值而它是 NULL，就说明是这种情况
    llm_key_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("llm_keys.id", name="fk_tasks_llm_key_id", ondelete="SET NULL"), index=True
    )
    llm_model: Mapped[str | None] = mapped_column(String(100))
    llm_fast_model: Mapped[str | None] = mapped_column(String(100))
    # 当前 attempt 的沙箱访问代理用的凭证的哈希，见 services/llm_access.py
    llm_token_hash: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    @property
    def trace_url(self) -> str | None:
        return trace_url(self.trace_context)