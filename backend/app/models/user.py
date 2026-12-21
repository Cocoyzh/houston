import uuid
from datetime import datetime

from sqlalchemy import DateTime, String, Uuid, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class User(Base):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    # 唯一约束不只是校验：两个人并发注册同一个名字，由它裁决谁成功（api/auth.py register）
    username: Mapped[str] = mapped_column(String(64), unique=True)
    # bcrypt 哈希固定 60 个字符，算法、成本、盐都在里面。NULL = 没设密码，不能用密码登录（S5-D1 之前的 dev 用户）
    password_hash: Mapped[str | None] = mapped_column(String(60))
    # 最近一次改密码的时间（P0.5），取整到秒。签发时间（JWT 的 iat）早于它的 JWT 一律作废，见 api/deps.py
    password_changed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
