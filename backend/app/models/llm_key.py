import uuid
from datetime import datetime

from sqlalchemy import BigInteger, DateTime, ForeignKey, LargeBinary, String, UniqueConstraint, Uuid, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class LlmKey(Base):
    """用户自己的 LLM key（P0）。可以有多把，同一个厂商也可以（比如个人和公司两个账号），靠名字区分。

    和 api_keys 是两回事：那是别人用来调用 Houston 的，只存哈希；这是 Houston 替用户调用厂商的，要能还原。
    """

    __tablename__ = "llm_keys"
    # 同一个人的两把 key 重名的话，新建任务时分不清选的是哪一把。它的索引也顺带服务"列出我的 key"
    __table_args__ = (UniqueConstraint("user_id", "name", name="uq_llm_keys_user_name"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id"))
    name: Mapped[str] = mapped_column(String(32))
    provider: Mapped[str] = mapped_column(String(32))  # services/llm_providers.py 里的 id，建好后不能改
    model: Mapped[str] = mapped_column(String(100))  # 默认用哪个模型
    # 给探索类子任务用的便宜模型，NULL = 和 model 一样
    fast_model: Mapped[str | None] = mapped_column(String(100))
    # 一个任务（所有 attempt 加起来）最多用多少 token，NULL = 不限。防的是 Agent 停不下来，不是精确计费。
    # 默认值是先拍的：缓存命中的也算，长任务很容易上百万。等跑过真实任务再调
    max_tokens_per_task: Mapped[int | None] = mapped_column(BigInteger, default=5_000_000, server_default="5000000")
    key_ciphertext: Mapped[bytes] = mapped_column(LargeBinary)  # core/secretbox.py，绑定了这一行的 id、主人和厂商
    key_hint: Mapped[str] = mapped_column(String(4))  # 明文的最后四位，只用来让用户认出是哪一把
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
