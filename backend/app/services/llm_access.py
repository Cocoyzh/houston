"""沙箱访问 LLM 的临时凭证，也就是"假 key"（P0）。worker 签发，代理（app/proxy）查验。

每个 attempt 一把，只在"这个 attempt 正在执行"期间有效：任务结束、取消、被回收、被重派，
数据库里的状态一变，下一次调用就被拒绝，不用去通知谁。这是对"花钱"的 fencing：
失联的 worker 拦不住，但它的沙箱手里的凭证已经没用了。
"""

import hashlib
import re
import secrets
import uuid
from dataclasses import dataclass, field

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.llm_key import LlmKey
from app.models.task import Task, TaskStatus
from app.models.usage_record import UsageRecord

# attempt 写在凭证里：重新认领后、新凭证写进库之前有一小段时间，库里还是旧的哈希、状态却已经是 RUNNING。
# 比对 attempt 才能保证旧凭证在这段时间里也不会复活
_TOKEN = re.compile(r"houllm-([0-9a-f]{32})-([0-9]{1,6})-[A-Za-z0-9_-]{43}")


@dataclass(frozen=True)
class LlmAccess:
    """worker 交给执行器的东西：凭证和模型名。没有真 key，worker 自己也拿不到。"""

    token: str = field(repr=False)
    model: str
    fast_model: str | None


@dataclass(frozen=True)
class Grant:
    """代理查到的：这把凭证是谁的、能用什么、用了多少。"""

    task_id: uuid.UUID
    attempt: int
    user_id: uuid.UUID
    models: frozenset[str]
    key_id: uuid.UUID | None  # None：任务执行期间，用户把 key 删了
    provider: str | None
    key_ciphertext: bytes | None = field(repr=False)
    max_tokens: int | None  # None = 不限
    used_tokens: int


def new_token(task_id: uuid.UUID, attempt: int) -> str:
    return f"houllm-{task_id.hex}-{attempt}-{secrets.token_urlsafe(32)}"


def _hash(token: str) -> str:
    # 随机数足够长，猜不到，一次 SHA-256 就够，和 API Key 一样
    return hashlib.sha256(token.encode()).hexdigest()


async def store_token(session: AsyncSession, task_id: uuid.UUID, attempt: int, token: str) -> bool:
    """把凭证的哈希写到任务上。返回 False = 任务已经不归这个 attempt。不 commit。"""
    result = await session.execute(
        update(Task)
        .where(Task.id == task_id, Task.attempt == attempt, Task.status == TaskStatus.RUNNING)
        .values(llm_token_hash=_hash(token))
    )
    return result.rowcount == 1


async def find_grant(session: AsyncSession, token: str) -> Grant | None:
    """凭证 → 授权。格式不对、已过期、已被新 attempt 取代，都是 None。"""
    m = _TOKEN.fullmatch(token)
    if m is None:
        return None
    # 所有 attempt 加起来算：重派一次就给一份新额度的话，上限就形同虚设
    u = UsageRecord
    used = (
        select(func.coalesce(func.sum(
            u.input_tokens + u.cache_read_tokens + u.cache_write_tokens + u.output_tokens), 0))
        .where(u.task_id == Task.id).scalar_subquery()
    )  # fmt: skip
    row = (
        await session.execute(
            select(Task.id, Task.attempt, Task.user_id, Task.llm_model, Task.llm_fast_model,
                   LlmKey.id.label("key_id"), LlmKey.provider, LlmKey.key_ciphertext,
                   LlmKey.max_tokens_per_task, used.label("used"))
            .outerjoin(LlmKey, (LlmKey.id == Task.llm_key_id) & (LlmKey.user_id == Task.user_id))
            .where(
                Task.id == uuid.UUID(m[1]),
                Task.attempt == int(m[2]),
                Task.status == TaskStatus.RUNNING,
                Task.llm_token_hash == _hash(token),
            )
        )
    ).one_or_none()  # fmt: skip
    if row is None:
        return None
    return Grant(
        task_id=row.id, attempt=row.attempt, user_id=row.user_id,
        models=frozenset(m for m in (row.llm_model, row.llm_fast_model) if m),
        key_id=row.key_id, provider=row.provider, key_ciphertext=row.key_ciphertext,
        max_tokens=row.max_tokens_per_task, used_tokens=int(row.used),
    )  # fmt: skip
