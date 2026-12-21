"""用户的 LLM key（P0）：可以存多把，每把有名字、厂商和默认模型。key 只进不出，任何接口都不会返回它。

全部用 LoggedInUser（只认登录，不认 API Key）：脚本用的 API Key 泄露了，
不该让人能把任务改成走他自己的 LLM 账号——那样他能在自己的厂商后台看到任务里的代码。
"""

import logging
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import LoggedInUser
from app.core import secretbox
from app.db.session import get_session
from app.models.llm_key import LlmKey
from app.schemas.llm import LlmKeyCreate, LlmKeyRead, LlmKeyUpdate, ProviderRead
from app.services.llm_providers import PROVIDERS

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/llm", tags=["llm"])

DbSession = Annotated[AsyncSession, Depends(get_session)]


def _seal(key: str, user_id: uuid.UUID, key_id: uuid.UUID, provider: str) -> dict:
    """要写进库的两列：密文和末四位。主密钥没配就拒绝，绝不退一步存明文。"""
    try:
        return {"key_ciphertext": secretbox.encrypt(key, user_id, key_id, provider), "key_hint": key[-4:]}
    except secretbox.SecretBoxError:
        logger.error("LLM_KEY_SECRET is not configured, cannot store LLM keys")
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, detail="LLM key storage is not configured"
        ) from None


def _name_taken(e: IntegrityError) -> HTTPException:
    if "uq_llm_keys_user_name" not in str(e.orig):
        raise e  # 不是重名，是别的约束：照常变成 500，不要伪装成用户的错
    return HTTPException(status.HTTP_409_CONFLICT, detail="LLM key name already used")


@router.get("/providers", response_model=list[ProviderRead])
async def list_providers(user: LoggedInUser):
    return list(PROVIDERS.values())


@router.get("/keys", response_model=list[LlmKeyRead])
async def list_keys(user: LoggedInUser, session: DbSession):
    stmt = select(LlmKey).where(LlmKey.user_id == user.id).order_by(LlmKey.created_at, LlmKey.id)
    return (await session.scalars(stmt)).all()


@router.post("/keys", response_model=LlmKeyRead, status_code=status.HTTP_201_CREATED)
async def create_key(body: LlmKeyCreate, user: LoggedInUser, session: DbSession):
    # id 先在这里生成，不等数据库给：加密时就要用它
    key_id = uuid.uuid4()
    sealed = _seal(body.api_key.get_secret_value(), user.id, key_id, body.provider)
    row = LlmKey(id=key_id, user_id=user.id, **body.model_dump(exclude={"api_key"}), **sealed)
    session.add(row)
    try:
        await session.commit()  # 重名由唯一约束裁决，不先查再插：同时提交两次也只有一个成功
    except IntegrityError as e:
        raise _name_taken(e) from None
    await session.refresh(row)  # 时间由数据库生成，要读回来
    logger.info("LLM key created: user_id=%s key_id=%s provider=%s", user.id, key_id, body.provider)
    return row


@router.put("/keys/{key_id}", response_model=LlmKeyRead)
async def update_key(key_id: uuid.UUID, body: LlmKeyUpdate, user: LoggedInUser, session: DbSession):
    """改名字、模型，或者换一把 key（api_key 不填就沿用旧的）。厂商不能改：换厂商就是另一把 key，新建一把。"""
    mine = (LlmKey.id == key_id, LlmKey.user_id == user.id)  # 别人的和不存在的一样是 404
    values = {**body.model_dump(exclude={"api_key"}), "updated_at": func.now()}
    if body.api_key is not None:
        # 这里先查再改是安全的：查的是 provider，它建好后不会变，中间没有人能把它改掉
        provider = await session.scalar(select(LlmKey.provider).where(*mine))
        if provider is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="LLM key not found")
        values |= _seal(body.api_key.get_secret_value(), user.id, key_id, provider)
    try:
        row = await session.scalar(update(LlmKey).where(*mine).values(**values).returning(LlmKey))
        await session.commit()
    except IntegrityError as e:
        raise _name_taken(e) from None
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="LLM key not found")
    logger.info("LLM key updated: user_id=%s key_id=%s key_changed=%s", user.id, key_id, body.api_key is not None)
    return row


@router.delete("/keys/{key_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_key(key_id: uuid.UUID, user: LoggedInUser, session: DbSession) -> None:
    """真的删掉这一行，不是打时间戳：用户不想让平台再留着他的 key。"""
    deleted = await session.scalar(
        delete(LlmKey).where(LlmKey.id == key_id, LlmKey.user_id == user.id).returning(LlmKey.id)
    )
    await session.commit()
    if deleted is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="LLM key not found")
    logger.info("LLM key deleted: user_id=%s key_id=%s", user.id, key_id)
