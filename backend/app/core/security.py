"""密码、JWT、API Key 的底层函数（S5-D1）。只做计算，不碰数据库，也不认识 HTTP。

三种凭证在服务端的存法不同，原因也不同：
- 密码：人想出来的，猜得到 → bcrypt（自动加盐 + 故意慢）
- API Key：服务端生成的随机数，猜不到 → 一次 SHA-256 就够，而且能直接建索引按哈希查
- JWT：不存，靠签名证明是自己签发的
"""

import asyncio
import hashlib
import secrets
import uuid
from datetime import UTC, datetime, timedelta

import bcrypt
import jwt

from app.core.config import settings

# bcrypt 只处理前 72 字节，bcrypt>=5 遇到更长的输入直接抛 ValueError。按字节算：一个汉字占 3 字节
BCRYPT_MAX_BYTES = 72
JWT_ALGORITHM = "HS256"
API_KEY_PREFIX = "hou_"

# 用户不存在时拿它跑一次 bcrypt，见 verify_password
_DUMMY_HASH = bcrypt.hashpw(b"dummy", bcrypt.gensalt())


async def hash_password(password: str) -> str:
    """bcrypt 一次约 0.2 秒，是纯 CPU 计算。直接在协程里调用，这段时间整个事件循环都停住，
    所有请求、所有 SSE 一起卡。放进线程：bcrypt 计算时释放 GIL，事件循环照常运行。
    """
    hashed = await asyncio.to_thread(bcrypt.hashpw, password.encode(), bcrypt.gensalt())
    return hashed.decode()


async def verify_password(password: str, password_hash: str | None) -> bool:
    """password_hash 为 None 表示用户不存在或没设密码：一定返回 False，但照样花同样的时间。

    否则"用户不存在"几毫秒就返回、"密码错误"要 0.2 秒，攻击者看响应时间就知道哪些用户名存在。
    """
    raw = password.encode()
    if len(raw) > BCRYPT_MAX_BYTES:
        return False  # 注册时就不允许，不可能是任何人的密码；和用户是否存在无关，提前返回不泄露信息
    stored = password_hash.encode() if password_hash is not None else _DUMMY_HASH
    matched = await asyncio.to_thread(bcrypt.checkpw, raw, stored)
    return matched and password_hash is not None


def create_access_token(user_id: uuid.UUID) -> str:
    now = datetime.now(UTC)
    # payload 谁都能解码，只放用户 ID，不放任何秘密
    payload = {"sub": str(user_id), "iat": now, "exp": now + timedelta(seconds=settings.jwt_expires_seconds)}
    return jwt.encode(payload, settings.jwt_secret.get_secret_value(), algorithm=JWT_ALGORITHM)


def decode_access_token(token: str) -> tuple[uuid.UUID, int] | None:
    """有效就返回 (用户 ID, 签发时间的 Unix 秒数)，否则返回 None。签名错、过期、缺字段、sub 不是 UUID，对调用方都一样。

    签发时间用来让改密码之前的 JWT 作废（P0.5，见 api/deps.py）。create_access_token 一直都写 iat，
    所以要求它存在不会让已经发出去的 JWT 失效。
    """
    try:
        payload = jwt.decode(
            token,
            settings.jwt_secret.get_secret_value(),
            # 写死允许的算法。header 是对方发来的，不能由它决定怎么验
            algorithms=[JWT_ALGORITHM],
            # PyJWT 默认不要求 exp 存在：没有这一行，一张不带 exp 的 JWT 永久有效
            options={"require": ["sub", "exp", "iat"]},
        )
        return uuid.UUID(payload["sub"]), int(payload["iat"])
    except (jwt.InvalidTokenError, ValueError, TypeError):
        return None


def generate_api_key() -> str:
    """24 字节随机数，2^192 种可能。固定前缀让人和密钥扫描工具一眼认出这是什么。"""
    return API_KEY_PREFIX + secrets.token_urlsafe(24)


def hash_api_key(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()
