import uuid
from datetime import datetime
from typing import Annotated

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, SecretStr, StringConstraints, field_validator

from app.services.llm_providers import PROVIDERS

# 会成为沙箱的环境变量和请求体里的字段，只放行模型名里真实出现过的字符，如 deepseek-flash[1M]
ModelName = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100, pattern=r"^[A-Za-z0-9._:/@\[\]-]+$")
]

# 不许有控制字符：PG 存不了 NUL，换行会打乱列表和日志
KeyName = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=32, pattern=r"^[^\x00-\x1f\x7f]+$")
]


class ProviderRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    models: list[str]


def _clean_key(v: SecretStr) -> SecretStr:
    key = v.get_secret_value().strip()  # 复制时常常带上首尾的空格或换行
    # 会原样写进请求头：中间不能有空白或控制字符。下限保证"最后四位"只是很小的一部分
    if not 16 <= len(key) <= 512 or not all("\x21" <= c <= "\x7e" for c in key):
        raise ValueError("does not look like an API key")
    return SecretStr(key)


ProviderKey = Annotated[SecretStr, AfterValidator(_clean_key)]


class _LlmKeyFields(BaseModel):
    name: KeyName
    model: ModelName
    fast_model: ModelName | None = None
    max_tokens_per_task: int | None = Field(5_000_000, ge=1, le=10**12, description="每个任务的 token 上限，null = 不限")


class LlmKeyCreate(_LlmKeyFields):
    provider: str
    api_key: ProviderKey

    @field_validator("provider")
    @classmethod
    def _known(cls, v: str) -> str:
        if v not in PROVIDERS:
            raise ValueError("unknown provider")
        return v


class LlmKeyUpdate(_LlmKeyFields):
    # 多余的字段要报错：不然有人传了 provider，会以为厂商已经改掉了
    model_config = ConfigDict(extra="forbid")

    api_key: ProviderKey | None = Field(None, description="不填 = 沿用已保存的 key")


class LlmKeyRead(BaseModel):
    """没有任何字段能放下完整的 key：响应里不会出现它，靠的是类型，不是记得去掉。"""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    provider: str
    model: str
    fast_model: str | None
    max_tokens_per_task: int | None
    key_hint: str
    created_at: datetime
    updated_at: datetime
