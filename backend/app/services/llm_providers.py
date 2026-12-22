"""预设的 LLM 厂商（P0）。地址写死在代码里，用户只能选，不能填。

让用户自己填地址会带来 SSRF：代理连着平台内网，填 http://postgres:5432 就等于借代理的手访问内网。
只收录官方文档写明兼容 Anthropic Messages 接口的：Rove 只会说这一种协议。文档查于 2026-12-20。
"""

import logging
from dataclasses import dataclass

logger = logging.getLogger("app.services.llm_providers")


@dataclass(frozen=True)
class ModelLimits:
    """模型的上下文窗口、单次输出上限与思考能力，给需要显式配置的 Agent（如 Pi 的 models.json）使用。"""

    context_window: int
    max_tokens: int
    reasoning: bool = True


# 未收录的自定义模型默认给 1M 上下文、64K 单轮输出、开启 reasoning
DEFAULT_MODEL_LIMITS = ModelLimits(context_window=1_000_000, max_tokens=65_536, reasoning=True)

MODEL_LIMITS: dict[str, ModelLimits] = {
    # DeepSeek（1M 上下文 + reasoning + adaptive thinking effort；思考模式单轮输出支持 64K–128K+，避免长思考撞顶）
    "deepseek-flash": ModelLimits(context_window=1_000_000, max_tokens=131_072, reasoning=True),
    "deepseek-flash[1M]": ModelLimits(context_window=1_000_000, max_tokens=131_072, reasoning=True),
    "deepseek-v4-pro": ModelLimits(context_window=1_000_000, max_tokens=131_072, reasoning=True),
    "deepseek-chat": ModelLimits(context_window=128_000, max_tokens=8_192, reasoning=False),
    "deepseek-reasoner": ModelLimits(context_window=128_000, max_tokens=65_536, reasoning=True),
    # Anthropic 预设模型
    "claude-opus-5-5": ModelLimits(context_window=1_000_000, max_tokens=64_000, reasoning=True),
    "claude-sonnet-5-5": ModelLimits(context_window=1_000_000, max_tokens=64_000, reasoning=True),
    "claude-haiku-5-5": ModelLimits(context_window=200_000, max_tokens=16_384, reasoning=True),
}


def model_limits(model: str) -> ModelLimits:
    """按模型名查上下文窗口和输出上限；未收录时返回保守默认值并记一条日志。"""
    limits = MODEL_LIMITS.get(model)
    if limits is not None:
        return limits
    logger.warning(
        "model %r not in MODEL_LIMITS; falling back to conservative limits (%d / %d)",
        model, DEFAULT_MODEL_LIMITS.context_window, DEFAULT_MODEL_LIMITS.max_tokens,
    )
    return DEFAULT_MODEL_LIMITS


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
