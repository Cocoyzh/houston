import uuid
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from app.services.checkpoints import Checkpoint
from app.services.llm_access import LlmAccess
from app.services.usage import UsageTotals
from app.worker.failures import Failure


@dataclass
class ExecutionContext:
    task_id: uuid.UUID
    attempt: int
    title: str
    prompt: str
    # (event_type, message, payload=None) 异步回调闭包，让执行器无需感知数据库细节
    emit: Callable[..., Awaitable[None]] = field(repr=False)
    # 临时流式增量回调（不落库，经 Redis pub/sub 直推 SSE）；为 None 表示不推流式增量
    stream_delta: Callable[[str, str], Awaitable[None]] | None = field(default=None, repr=False)
    test_command: str | None = None
    # 仓库来源（S2-D5）：两者同时有或同时没有（数据库 CHECK 约束保证）。worker 按 commit_sha 拉取
    repo_url: str | None = None
    commit_sha: str | None = None
    # 步骤级检查点（S4-D3），和 emit 一样是绑定了 task_id/attempt 的闭包，执行器不碰数据库。
    # save_checkpoint(seq, step, data, sha256) -> 是否写进去（fencing 拒绝 / 重复 seq 时为 False）
    # load_checkpoint() -> 之前的 attempt 留下的最新一份，没有就是 None
    # 不支持检查点的执行器（mock）不用管它们；为 None 表示这次执行不存也不恢复
    save_checkpoint: Callable[[int, int, bytes, str], Awaitable[bool]] | None = field(default=None, repr=False)
    load_checkpoint: Callable[[], Awaitable[Checkpoint | None]] | None = field(default=None, repr=False)
    # 用量（S5-D5）：record_usage(model, 本 attempt 里这个模型到目前为止的累计值)。为 None 表示这次执行不记
    record_usage: Callable[[str, UsageTotals], Awaitable[None]] | None = field(default=None, repr=False)
    # LLM 代理的临时凭证（P0）。None = 任务没选 key（演示、mock）
    llm: LlmAccess | None = None
    # 多轮对话（P0.5）。prompt 永远是第 1 轮的原始需求；第 2 轮起 follow_up 是这一轮用户说的话。
    # turn_first_attempt：这一轮的第一个 attempt。执行器靠它判断检查点是不是上一轮留下的
    turn: int = 1
    turn_first_attempt: int = 1
    follow_up: str | None = None


@dataclass
class ExecutionResult:
    success: bool
    message: str  # 给人看的一句话：没有契约，程序不解析它
    # 失败分类（S2-D6）：success=False 时由执行器给出；没给就按 unknown 处理（fail closed）
    failure: Failure | None = None


class Executor(ABC):
    name: str

    @abstractmethod
    async def run(self, ctx: ExecutionContext) -> ExecutionResult:
        ...
