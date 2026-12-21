"""代理放行什么样的请求（P0）。只做检查，不碰网络和数据库。

沙箱断网后，厂商的 API 是它唯一的出口，而厂商自己能上网：让它"读一下这个网址的图片"、"调用这个 MCP 服务器"、
"搜索一下"，就等于借厂商的手把代码发出去。所以用白名单：认识的字段才放行，其余一律拒绝，不是列出坏的再去挡。
代价是厂商出新功能时，要在这里加一行才能用。
"""

from typing import Any

_FIELDS = frozenset({
    "model", "messages", "system", "tools", "tool_choice", "max_tokens", "stream", "stop_sequences",
    "temperature", "top_p", "top_k", "thinking", "output_config", "cache_control", "metadata",
})  # fmt: skip
_PLAIN_BLOCKS = frozenset({"text", "tool_use", "thinking", "redacted_thinking"})


class Rejected(Exception):
    """请求不合规。文字会原样返回给沙箱里的 Agent。"""


def check_request(body: Any, models: frozenset[str]) -> None:
    if not isinstance(body, dict):
        raise Rejected("request body must be a JSON object")
    if unknown := sorted(set(body) - _FIELDS):
        raise Rejected(f"field not allowed: {unknown[0][:50]}")
    # 只能用用户给这个任务选的模型，否则被注入的 Agent 可以挑最贵的
    if not isinstance(body.get("model"), str) or body["model"] not in models:
        raise Rejected("model not allowed for this task")
    for tool in _list(body.get("tools"), "tools"):
        # 不写 type 或写 custom = 由 Rove 在沙箱里执行；其他都是厂商那边执行的（联网搜索、抓网页、跑代码）
        if not isinstance(tool, dict) or tool.get("type", "custom") != "custom":
            raise Rejected("only custom tools are allowed")
    _check_content(body.get("system"))
    for message in _list(body.get("messages"), "messages"):
        if not isinstance(message, dict):
            raise Rejected("invalid message")
        _check_content(message.get("content"))


def _list(value: Any, name: str) -> list:
    if value is None:
        return []
    if not isinstance(value, list):
        raise Rejected(f"{name} must be a list")
    return value


def _check_content(content: Any) -> None:
    if content is None or isinstance(content, str):
        return
    for block in _list(content, "content"):
        kind = block.get("type") if isinstance(block, dict) else None
        if kind == "tool_result":
            _check_content(block.get("content"))
        elif kind in ("image", "document"):
            source = block.get("source")
            source_type = source.get("type") if isinstance(source, dict) else None
            if source_type == "content":
                _check_content(source.get("content"))
            elif source_type not in ("base64", "text"):  # url、file：由厂商去取，不放行
                raise Rejected("only inline images and documents are allowed")
        elif kind not in _PLAIN_BLOCKS:
            raise Rejected("content block type not allowed")
