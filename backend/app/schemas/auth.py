import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

from app.core.security import BCRYPT_MAX_BYTES


# PostgreSQL 的 text 存不了 NUL 字符，不挡住的话 asyncpg 报错，接口变成 500
_NO_NUL = r"^[^\x00]*$"


class RegisterBody(BaseModel):
    # 只收小写：否则 alice 和 Alice 是两个账号，容易被用来冒充
    username: str = Field(min_length=3, max_length=64, pattern=r"^[a-z0-9_-]+$")
    password: SecretStr = Field(min_length=8)

    @field_validator("password")
    @classmethod
    def _fits_bcrypt(cls, v: SecretStr) -> SecretStr:
        if len(v.get_secret_value().encode()) > BCRYPT_MAX_BYTES:
            raise ValueError(f"password must be at most {BCRYPT_MAX_BYTES} bytes in UTF-8")
        return v


class ChangePasswordBody(BaseModel):
    current_password: SecretStr
    new_password: SecretStr = Field(min_length=8)

    @field_validator("new_password")
    @classmethod
    def _fits_bcrypt(cls, v: SecretStr) -> SecretStr:
        if len(v.get_secret_value().encode()) > BCRYPT_MAX_BYTES:
            raise ValueError(f"password must be at most {BCRYPT_MAX_BYTES} bytes in UTF-8")
        return v


class LoginBody(BaseModel):
    # 登录不校验注册规则：不符合规则的用户名或密码，一律按"凭证错误"返回 401
    username: str = Field(max_length=64, pattern=_NO_NUL)
    password: SecretStr


class UserRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    username: str


class TokenRead(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int  # 秒


class ApiKeyCreate(BaseModel):
    name: str = Field(min_length=1, max_length=64, pattern=_NO_NUL, description="给自己看的名字，比如 ci")


class ApiKeyRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    prefix: str
    created_at: datetime
    revoked_at: datetime | None


class ApiKeyCreated(ApiKeyRead):
    key: str = Field(description="完整的 Key，只在创建时返回这一次")
