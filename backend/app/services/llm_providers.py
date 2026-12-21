"""预设的 LLM 厂商（P0）。地址写死在代码里，用户只能选，不能填。

让用户自己填地址会带来 SSRF：代理连着平台内网，填 http://postgres:5432 就等于借代理的手访问内网。
只收录官方文档写明兼容 Anthropic Messages 接口的：Rove 只会说这一种协议。文档查于 2026-12-20。
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Provider:
    id: str  # 存进数据库，也参与加密（core/secretbox.py）。改名会让已存的 key 打不开
    name: str
    base_url: str  # SDK 会在后面拼 /v1/messages
    models: tuple[str, ...]  # 只是输入框的建议，不限制：厂商随时会出新模型
    bearer: bool = False  # key 放在哪个请求头：默认 x-api-key，True 是 Authorization: Bearer

    def auth_headers(self, key: str) -> dict[str, str]:
        return {"authorization": f"Bearer {key}"} if self.bearer else {"x-api-key": key}


_ALL = (
    Provider("anthropic", "Anthropic", "https://api.anthropic.com",
             ("claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5")),
    # https://api-docs.deepseek.com/guides/anthropic_api
    Provider("deepseek", "DeepSeek", "https://api.deepseek.com/anthropic", ("deepseek-flash", "deepseek-v4-pro")),
    # https://platform.minimax.io/docs/token-plan/claude-code ，国内站和国际站的地址不同
    Provider("minimax", "MiniMax（国际站）", "https://api.minimax.io/anthropic", (), bearer=True),
    Provider("minimax-cn", "MiniMax（国内站）", "https://api.minimax.cn/anthropic", (), bearer=True),
)  # fmt: skip
PROVIDERS: dict[str, Provider] = {p.id: p for p in _ALL}
