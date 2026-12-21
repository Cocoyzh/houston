"""加密用户的 LLM key（P0）。只做计算，不碰数据库。

为什么是加密不是哈希：登录密码和 API Key 只需要比对，存哈希就够；LLM key 要原样发给厂商，必须能还原。
它防的是"只有数据库泄露"（备份、只读副本、SQL 注入）：主密钥 LLM_KEY_SECRET 不在库里。
防不了 api 或代理进程本身被攻破：它们手里有主密钥。worker 没有，它用不上。

AES-256-GCM 除了加密还带校验，密文被改过一个比特，解密就直接失败，不会得到一段错误的明文。
存储格式：版本(1 字节) + nonce(12 字节) + 密文和校验值。版本号留给以后换主密钥或换算法，现在只有 1。
"""

import os
import uuid

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.core.config import settings

_VERSION = b"\x01"
_NONCE_BYTES = 12


class SecretBoxError(Exception):
    """主密钥没配，或者密文打不开（被改过、换过主密钥、被挪到了别的行）。"""


def _cipher() -> AESGCM:
    if settings.llm_key_secret is None:
        raise SecretBoxError("LLM_KEY_SECRET is not configured")
    return AESGCM(bytes.fromhex(settings.llm_key_secret.get_secret_value()))


def _context(user_id: uuid.UUID, key_id: uuid.UUID, provider: str) -> bytes:
    """密文绑定的上下文（GCM 的 associated data）：不加密，但解密时必须给出一模一样的。

    没有它的话，能写数据库的人不需要主密钥，也能把 Alice 的密文复制到自己那一行，让平台用 Alice 的 key 替他付钱；
    改掉 provider，让平台把 key 发给另一个厂商；或者把同一个人的两把 key 对调，让个人任务记到公司账上。
    """
    return f"llm-key:{user_id}:{key_id}:{provider}".encode()


def encrypt(plaintext: str, user_id: uuid.UUID, key_id: uuid.UUID, provider: str) -> bytes:
    # 同一把主密钥下 nonce 绝不能重复，所以每次都随机生成；同一个 key 存两次，密文也不一样
    nonce = os.urandom(_NONCE_BYTES)
    return _VERSION + nonce + _cipher().encrypt(nonce, plaintext.encode(), _context(user_id, key_id, provider))


def decrypt(blob: bytes, user_id: uuid.UUID, key_id: uuid.UUID, provider: str) -> str:
    if blob[:1] != _VERSION:
        raise SecretBoxError("unknown ciphertext version")
    nonce, body = blob[1 : 1 + _NONCE_BYTES], blob[1 + _NONCE_BYTES :]
    try:
        return _cipher().decrypt(nonce, body, _context(user_id, key_id, provider)).decode()
    except (InvalidTag, ValueError) as e:  # ValueError：密文被截断，短得不成形
        raise SecretBoxError("ciphertext cannot be decrypted") from e
