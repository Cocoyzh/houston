import uuid
from datetime import datetime

from sqlalchemy import BigInteger, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint, Uuid, func
from sqlalchemy import Enum as SAEnum
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.task import TaskStatus


class TaskTurn(Base):
    """多轮对话（P0.5）的一轮：用户的一条消息，以及为它跑的那些 attempt。

    一个任务就是一个会话。tasks 表上的 status / test_command / llm_model 是"当前这一轮"的；
    这里存每一轮自己的输入，以及**已经结束的**那些轮的结局。

    - status / finished_at：只在下一轮开始时由追问接口写入（把 tasks 上当时的终态抄过来）。
      当前这一轮的这两列是 NULL，看 tasks 表。这样终态只有 tasks 一处写，worker、回收器、取消接口都不用改。
    - first_attempt：这一轮的第一个 attempt。attempt 在整个任务里只增不减（fencing 靠它），
      一条事件属于哪一轮，用它的 attempt 和各轮的 first_attempt 比一下就知道，事件表不用加列。
    """

    __tablename__ = "task_turns"
    __table_args__ = (
        UniqueConstraint("task_id", "turn", name="uq_task_turns_task_turn"),
        # 追问的幂等（同 tasks 的 uq_tasks_user_idempotency_key）：同一个任务里同一个 key 只建一轮
        UniqueConstraint("task_id", "idempotency_key", name="uq_task_turns_task_idempotency_key"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    task_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("tasks.id", ondelete="CASCADE"))
    turn: Mapped[int] = mapped_column(Integer)
    prompt: Mapped[str] = mapped_column(Text)
    test_command: Mapped[str | None] = mapped_column(Text)
    llm_key_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("llm_keys.id", name="fk_task_turns_llm_key_id", ondelete="SET NULL"), index=True
    )
    llm_model: Mapped[str | None] = mapped_column(String(100))
    first_attempt: Mapped[int] = mapped_column(Integer)
    status: Mapped[TaskStatus | None] = mapped_column(SAEnum(TaskStatus, name="task_status", create_type=False))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    idempotency_key: Mapped[str | None] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
