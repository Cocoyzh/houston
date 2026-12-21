"""注册、登录、API Key 管理（S5-D1）。"""

import logging
import uuid
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import SESSION_COOKIE, CurrentUser, LoggedInUser
from app.api.limits import limit_login, limit_register
from app.core.config import settings
from app.core.security import (
    create_access_token,
    generate_api_key,
    hash_api_key,
    hash_password,
    verify_password,
)
from app.db.session import get_session
from app.models.api_key import ApiKey
from app.models.user import User
from app.schemas.auth import (
    ApiKeyCreate,
    ChangePasswordBody,
    ApiKeyCreated,
    ApiKeyRead,
    LoginBody,
    RegisterBody,
    TokenRead,
    UserRead,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth", tags=["auth"])

DbSession = Annotated[AsyncSession, Depends(get_session)]


@router.post("/register", response_model=UserRead, status_code=status.HTTP_201_CREATED)
async def register(body: RegisterBody, request: Request, session: DbSession):
    """注册。重名由唯一约束裁决，不先查再插：两个人并发注册同一个名字，先查会都查到"没有"。"""
    await limit_register(request)  # 在 bcrypt 之前，否则 CPU 已经花掉了
    # 先算哈希再碰数据库：0.2 秒的计算不该占着连接
    password_hash = await hash_password(body.password.get_secret_value())
    user_id = await session.scalar(
        pg_insert(User)
        .values(username=body.username, password_hash=password_hash)
        .on_conflict_do_nothing(index_elements=[User.username])
        .returning(User.id)
    )
    await session.commit()
    if user_id is None:
        raise HTTPException(status.HTTP_409_CONFLICT, detail="Username already taken")
    logger.info("User registered: user_id=%s", user_id)
    return UserRead(id=user_id, username=body.username)


@router.post("/login", response_model=TokenRead)
async def login(body: LoginBody, request: Request, response: Response, session: DbSession):
    """用密码换 JWT。用户不存在和密码错误返回同一个 401，耗时也一样（见 verify_password）。

    同一个 JWT 给两份：响应体里的给脚本，Cookie 里的给浏览器（S6-D1）。
    """
    # 成功失败都计数。超限后密码正确也拒绝：否则攻击者看到"没被挡"，就知道猜中了
    await limit_login(request, body.username)
    row = (
        await session.execute(select(User.id, User.password_hash).where(User.username == body.username))
    ).one_or_none()
    # 结束事务、归还连接，再去算 bcrypt
    await session.commit()
    if not await verify_password(body.password.get_secret_value(), row.password_hash if row else None):
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            detail="Invalid username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    logger.info("User logged in: user_id=%s", row.id)
    return _issue_session(response, row.id)


def _issue_session(response: Response, user_id: uuid.UUID) -> TokenRead:
    token = create_access_token(user_id)
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=settings.jwt_expires_seconds,  # 和 JWT 同时过期
        httponly=True,  # 页面脚本读不到：页面被注入恶意脚本时，偷不走 JWT
        # 从别的网站发起的请求一律不带它，防 CSRF。strict 不影响从外部链接点进来：
        # 打开的是静态页面，页面自己再请求 /api 时已经是同站请求
        samesite="strict",
        secure=settings.session_cookie_secure,
    )
    return TokenRead(access_token=token, expires_in=settings.jwt_expires_seconds)


@router.post("/password", response_model=TokenRead)
async def change_password(
    body: ChangePasswordBody, request: Request, response: Response, user: LoggedInUser, session: DbSession
):
    """改密码（P0.5）。要再输一次当前密码：拿到一个已登录的浏览器（或偷到 JWT）的人不能顺手把密码改掉、把主人锁在外面。

    改完之后，之前签发的所有 JWT 都作废（其他设备要重新登录），当前这个请求换发一份新的，自己不用重新登录。
    API Key 不受影响：它们是单独的凭证，要作废去 API Key 页面逐个撤销。
    只接受 JWT（LoggedInUser）：和管理 API Key 一样，偷到一把 Key 的人不能拿它改密码。
    当前密码的猜测和登录共用限流：否则这里就成了一个不限次数猜密码的入口。
    """
    await limit_login(request, user.username)
    current_hash = await session.scalar(select(User.password_hash).where(User.id == user.id))
    await session.commit()  # bcrypt 之前归还连接
    if not await verify_password(body.current_password.get_secret_value(), current_hash):
        # 不用 401：前端看到 401 会当成"登录过期"把人登出
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Current password is incorrect")
    new_hash = await hash_password(body.new_password.get_secret_value())
    # 取整到秒，和 JWT 的 iat 同一个精度（见 api/deps.py）。用应用的时钟而不是数据库的 now()：
    # 紧接着签发的新 JWT 的 iat 也来自应用的时钟，两边不会因为时钟差把新 JWT 判成"改密码之前的"
    changed_at = datetime.now(UTC).replace(microsecond=0)
    await session.execute(
        update(User).where(User.id == user.id).values(password_hash=new_hash, password_changed_at=changed_at)
    )
    await session.commit()
    logger.info("Password changed: user_id=%s", user.id)
    return _issue_session(response, user.id)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(response: Response) -> None:
    """让浏览器删掉 Cookie。不要求凭证：JWT 已经过期的人也要能登出。

    已知限制：JWT 本身没有作废，之前被复制走的那一份在过期前仍然能用（S5-D1 的取舍：JWT 不存库，无法单独撤回）。
    """
    response.delete_cookie(
        SESSION_COOKIE, httponly=True, samesite="strict", secure=settings.session_cookie_secure
    )


@router.get("/me", response_model=UserRead)
async def me(user: CurrentUser):
    """当前是谁。浏览器读不到 HttpOnly 的 Cookie，只能问服务端自己登录了没有。"""
    return UserRead(id=user.id, username=user.username)


@router.post("/api-keys", response_model=ApiKeyCreated, status_code=status.HTTP_201_CREATED)
async def create_api_key(body: ApiKeyCreate, user: LoggedInUser, session: DbSession, response: Response):
    """创建 API Key。完整的 Key 只出现在这一个响应里，库里只有哈希，丢了只能重新建一把。"""
    raw = generate_api_key()
    api_key = ApiKey(user_id=user.id, name=body.name, prefix=raw[:10], key_hash=hash_api_key(raw))
    session.add(api_key)
    await session.commit()
    # created_at 由数据库生成，要读回来
    await session.refresh(api_key)
    # 禁止浏览器和中间代理缓存这个响应
    response.headers["Cache-Control"] = "no-store"
    logger.info("API key created: user_id=%s key_id=%s", user.id, api_key.id)
    return ApiKeyCreated(**ApiKeyRead.model_validate(api_key).model_dump(), key=raw)


@router.get("/api-keys", response_model=list[ApiKeyRead])
async def list_api_keys(user: LoggedInUser, session: DbSession):
    """列出自己的 Key，包括已作废的。只有前缀，看不到完整的 Key。"""
    stmt = select(ApiKey).where(ApiKey.user_id == user.id).order_by(ApiKey.created_at.desc(), ApiKey.id)
    return (await session.scalars(stmt)).all()


@router.delete("/api-keys/{key_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_api_key(key_id: uuid.UUID, user: LoggedInUser, session: DbSession) -> None:
    """作废自己的一把 Key，立刻生效（每个请求都查库）。重复作废也返回 204，保留第一次的时间。"""
    revoked_id = await session.scalar(
        update(ApiKey)
        # 带上 user_id：别人的 Key 和不存在的 Key 一样是 404
        .where(ApiKey.id == key_id, ApiKey.user_id == user.id)
        .values(revoked_at=func.coalesce(ApiKey.revoked_at, func.now()))
        .returning(ApiKey.id)
    )
    await session.commit()
    if revoked_id is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="API key not found")
    logger.info("API key revoked: user_id=%s key_id=%s", user.id, key_id)
