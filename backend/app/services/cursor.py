"""
游标分页编解码器
"""

import base64
import uuid
from datetime import datetime


class InvalidCursor(ValueError):
    """客户端传入的游标格式非法"""

    pass


def encode_cursor(created_at: datetime, task_id: uuid.UUID) -> str:
    """将 (created_at, task_id) 编码为 URL 安全的 Base64 不透明游标字符串"""
    raw = f"{created_at.isoformat()}|{task_id}"
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("utf-8")


def decode_cursor(cursor: str) -> tuple[datetime, uuid.UUID]:
    """将 Base64 游标字符串解码还原为 (created_at, task_id)"""
    try:
        raw = base64.urlsafe_b64decode(cursor.encode("utf-8")).decode("utf-8")
        ts_str, task_id_str = raw.split("|", 1)
        return datetime.fromisoformat(ts_str), uuid.UUID(task_id_str)
    except Exception as e:
        raise InvalidCursor("Malformed cursor") from e
