import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, String, Uuid, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class ApiKey(Base):
    """给脚本和 CI 用的长期凭证（S5-D1）。一个用户可以有多把：先发新的、再作废旧的，换 Key 时脚本不中断。"""

    __tablename__ = "api_keys"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id"), index=True)
    name: Mapped[str] = mapped_column(String(64))
    # 明文的开头几个字符，只用来让用户认出是哪一把
    prefix: Mapped[str] = mapped_column(String(16))
    # SHA-256 的十六进制。唯一约束自带索引，鉴权时每个请求都按它查一次
    key_hash: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # 作废是打时间戳，不是删行：事后查得到这把 Key 存在过、什么时候作废的
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
