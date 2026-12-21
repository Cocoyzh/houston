import uuid
from datetime import datetime

from sqlalchemy import BigInteger, DateTime, ForeignKey, Integer, LargeBinary, String, UniqueConstraint, Uuid, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class TaskCheckpoint(Base):
    """S4-D3 步骤级检查点：Rove 每写完一个工具结果存一份完整的消息历史，重派时从最新一份恢复。

    只能由 app/services/checkpoints.py 的 save_checkpoint 写：那里的 INSERT 带 fencing，
    被回收 / 重派之后旧 worker 再也写不进来。
    data 存 Rove 写出的原始字节（JSON），平台不解析消息结构，只校验 sha256 和大小。
    工作区文件不在这里：重派时拷贝上一个 attempt 的目录，拷不到就重新 checkout 并告诉模型。
    """

    __tablename__ = "task_checkpoints"
    __table_args__ = (
        # 一次 attempt 内 seq 唯一。seq 而不是 step：一步里可能有多个工具调用，每个工具结果都存一份。
        # 唯一约束顺带建了 (task_id, attempt, seq) 索引，"取最新一份"直接走它
        UniqueConstraint("task_id", "attempt", "seq", name="uq_task_checkpoints_task_attempt_seq"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    task_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("tasks.id", ondelete="CASCADE"))
    attempt: Mapped[int] = mapped_column(Integer)
    seq: Mapped[int] = mapped_column(Integer)    # Rove 的检查点序号，跨 attempt 连续
    step: Mapped[int] = mapped_column(Integer)   # 写这份检查点时的 LLM 轮次，恢复时从 step+1 开始
    data: Mapped[bytes] = mapped_column(LargeBinary)
    sha256: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
