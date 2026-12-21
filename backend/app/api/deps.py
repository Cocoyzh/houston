"""鉴权依赖（S5-D1）：把请求里的凭证变成一个 User，业务接口只认识 User。

三种带法，按这个顺序只看第一个出现的，无效直接 401，不再退回去试下一个：客户端发了一个坏凭证，应该让它知道。
- Authorization: Bearer <JWT>  脚本、调试用
- X-API-Key: <key>             脚本用
- Cookie houston_session=<JWT>  浏览器用（S6-D1）。EventSource 不能自定义请求头，只有 Cookie 会自动带上
Cookie 放最后：请求头是调用方明确写的，Cookie 是浏览器自动附上的，两者都有时以明确的为准。
"""

from typing import Annotated

from fastapi import Depends, HTTPException, status
from fastapi.security import APIKeyCookie, APIKeyHeader, HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.security import decode_access_token, hash_api_key
from app.db.session import get_sessionmaker
from app.models.api_key import ApiKey
from app.models.user import User

# auto_error=False：缺少时给 None，由下面统一返回 401。用这两个类还让 /docs 页面出现 Authorize 按钮
_bearer = HTTPBearer(auto_error=False)
_api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)
SESSION_COOKIE = "houston_session"
_session_cookie = APIKeyCookie(name=SESSION_COOKIE, auto_error=False)

BearerToken = Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)]
ApiKeyValue = Annotated[str | None, Depends(_api_key_header)]
SessionCookie = Annotated[str | None, Depends(_session_cookie)]
SessionMaker = Annotated[async_sessionmaker[AsyncSession], Depends(get_sessionmaker)]


def _unauthorized() -> HTTPException:
    # 不说明具体原因（过期、签名错、Key 已作废），对外都是同一句
    return HTTPException(
        status.HTTP_401_UNAUTHORIZED,
        detail="Invalid or missing credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )


async def _user_from_jwt(sessionmaker: async_sessionmaker[AsyncSession], token: str) -> User | None:
    claims = decode_access_token(token)
    if claims is None:
        return None
    user_id, issued_at = claims
    # 验签本身不用查库，这里多查一次主键：用户被删掉后，没过期的 JWT 也立刻失效
    async with sessionmaker() as session:
        user = await session.get(User, user_id)
    # 改密码之前签发的 JWT 作废（P0.5）：密码泄露后改密码，偷走的那份 JWT 也跟着失效。
    # 两边都是秒：iat 在 JWT 里本来就是整数秒，password_changed_at 存的时候取整到秒。
    # 代价：改密码那一秒之内、改之前签发的 JWT 还能用（不到 1 秒的窗口）；反过来用毫秒比，
    # 改完密码立刻签发的新 JWT 的 iat 被取整后可能比 password_changed_at 还小，自己刚登录就被踢出去
    if user is not None and user.password_changed_at is not None:
        if issued_at < int(user.password_changed_at.timestamp()):
            return None
    return user


async def _user_from_api_key(sessionmaker: async_sessionmaker[AsyncSession], raw: str) -> User | None:
    stmt = (
        select(User)
        .join(ApiKey, ApiKey.user_id == User.id)
        .where(ApiKey.key_hash == hash_api_key(raw), ApiKey.revoked_at.is_(None))
    )
    async with sessionmaker() as session:
        return await session.scalar(stmt)


async def get_current_user(
    sessionmaker: SessionMaker, bearer: BearerToken, api_key: ApiKeyValue, cookie: SessionCookie
) -> User:
    """凭证 → User；没有凭证或凭证无效 → 401，业务代码不会执行。

    自己开一个短 session，用完立刻还连接，不用 Depends(get_session)。后者的清理要等整个响应结束：
    SSE 会推流几分钟，鉴权查的那一次就会让连接一直停在 idle in transaction（S3-D1 的同一个坑）；
    create_task 里的 ls-remote 也会在网络等待时占着连接。
    返回的 User 已脱离 session，只能读已加载的列，不能直接改了再 commit。
    """
    user = None
    if bearer is not None:
        user = await _user_from_jwt(sessionmaker, bearer.credentials)
    elif api_key is not None:
        user = await _user_from_api_key(sessionmaker, api_key)
    elif cookie is not None:
        user = await _user_from_jwt(sessionmaker, cookie)
    if user is None:
        raise _unauthorized()
    return user


async def get_logged_in_user(sessionmaker: SessionMaker, bearer: BearerToken, cookie: SessionCookie) -> User:
    """只接受 JWT（请求头或 Cookie），用于管理 API Key。

    如果用 Key 也能创建 Key，偷到一把的人先给自己造一把新的，原来那把作废了也拦不住他。
    """
    token = bearer.credentials if bearer is not None else cookie
    user = await _user_from_jwt(sessionmaker, token) if token is not None else None
    if user is None:
        raise _unauthorized()
    return user


CurrentUser = Annotated[User, Depends(get_current_user)]
LoggedInUser = Annotated[User, Depends(get_logged_in_user)]
