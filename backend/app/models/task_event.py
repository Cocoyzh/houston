import uuid
from datetime import datetime

from sqlalchemy.orm import mapped_column, Mapped, validates
from sqlalchemy import Uuid, DateTime, ForeignKey, Text, func, BigInteger, String, Index, Integer, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from app.db.base import Base

from typing import Any

# 落库前单条 message 的上限，和 Rove 翻译层的 MAX_FIELD_CHARS 一致
MAX_MESSAGE_CHARS = 20_000


def _scrub(value: Any) -> Any:
    r"""去掉 NUL：PG 的 text 存不了 \x00，jsonb 也不接受 \u0000，一个 NUL 就让整个事务回滚。

    递归处理 dict 的键和值、list 的元素；其余类型原样返回。
    """
    if isinstance(value, str):
        return value.replace("\x00", "")
    if isinstance(value, dict):
        return {_scrub(k): _scrub(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrub(v) for v in value]
    return value


class TaskEvent(Base):
    __tablename__ = "task_events"
    __table_args__ = (
        Index("ix_task_events_task_id_id", "task_id", "id"),
        # SSE 续传的游标（S3-D1）。唯一约束顺带建了 (task_id, seq) 索引，续传查询
        # WHERE task_id = ? AND seq > ? ORDER BY seq 直接走它；
        # 它也是兜底：分配逻辑哪天写错了，重复的 seq 会被数据库拒绝，而不是悄悄发出两条同号事件
        UniqueConstraint("task_id", "seq", name="uq_task_events_task_id_seq"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    task_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("tasks.id", ondelete="CASCADE"))
    # 任务内序号，从 1 开始连续递增。只能由 app/services/events.py 的 append_event 分配：
    # 它在插入事件的同一个事务里给 tasks.event_seq 加一，靠这一行的行锁保证"序号顺序 = 提交顺序"。
    # 不用全局自增的 id 做游标：id 在 INSERT 时分配、COMMIT 后才可见，
    # 先拿号的事务可能后提交，游标越过它就永久漏掉（experiments/s3d1/cursor_gap.sh）
    seq: Mapped[int] = mapped_column(Integer)
    attempt: Mapped[int] = mapped_column(default=0)
    message: Mapped[str | None] = mapped_column(Text)
    type: Mapped[str] = mapped_column(String(40))
    payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    # S4-D2（修 S2-D6 的 NUL bug）：在出口统一清洗，而不是在每个来源打补丁。
    # 事件和终态在同一个事务里，一条带 NUL 的事件会把终态一起回滚，任务卡在 RUNNING，
    # 有了回收器之后变成"回收 → 重跑 → 同样失败"的毒任务。来源很多（git stderr、异常文本、Rove 输出），
    # 总会漏一处，所以在所有事件都要经过的模型上兜底。密钥脱敏仍由 Rove 的 _sanitize 负责，这里只管"存得进去"
    @validates("message")
    def _clean_message(self, _key: str, value: str | None) -> str | None:
        if value is None:
            return None
        value = _scrub(value)
        if len(value) > MAX_MESSAGE_CHARS:
            value = value[:MAX_MESSAGE_CHARS] + f"…[truncated {len(value) - MAX_MESSAGE_CHARS} chars]"
        return value

    @validates("payload")
    def _clean_payload(self, _key: str, value: dict[str, Any] | None) -> dict[str, Any] | None:
        return None if value is None else _scrub(value)
