"""失败分类（S2-D6）：任务失败时，终态 error 事件的 payload 里写什么。

三层，各回答一个问题：
- kind（FailureKind）：平台该怎么反应？封闭集合，消费方（S4 重试/熔断、报警、前端文案）只看它。
- reason：具体是什么？出错组件的原话（Rove 的 reason、异常类名），开放集合，只给人排查用。
- facts：观察到了什么？平台自己测到的证据（退出码、信号、OOMKilled……），用来核对 reason。

经验法则：会对它写 if 的，必须是 kind；对 reason 写 if，说明缺了一个 kind。
执行器负责把自己的方言翻译成 kind（防腐层），这里只放与具体执行器无关的部分。
"""

from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from app.worker.repo import CheckoutRejected, CheckoutUnavailable
from app.worker.sandbox import SandboxNetworkError


class FailureKind(str, Enum):
    # 按"消费方的反应"划分，不按出错组件划分。值会落库，只能加不能改名
    UPSTREAM_TRANSIENT = "upstream_transient"  # LLM 429/5xx/超时、git 网络：等几分钟再试
    CONFIG = "config"                          # 平台配置坏了（key 失效、执行器未注册）：所有任务都会失败，报警给运维
    REPO_REJECTED = "repo_rejected"            # 这个任务的仓库来源不对：只影响它自己，告诉提交者
    SANDBOX = "sandbox"                        # 容器没跑起来（docker 125/126/127）：运维
    AGENT_INCOMPLETE = "agent_incomplete"      # Agent 没做完（步数/token 用完、拒绝、上下文超长）
    AGENT_CRASH = "agent_crash"                # Agent 自身 bug
    OOM = "oom"                                # Agent 本身被 OOM killer 杀死
    TIMEOUT = "timeout"                        # 平台的总超时先到（S3-D3）：整体太久，不是某一步出错
    UNKNOWN = "unknown"                        # 分类器没覆盖到的一切：fail closed


# "原样再跑一次有没有合理机会成功"。是"能不能"，不是"要不要"：要不要由 S4 的重试策略决定
RETRYABLE: dict[FailureKind, bool] = {
    FailureKind.UPSTREAM_TRANSIENT: True,
    FailureKind.CONFIG: False,
    FailureKind.REPO_REJECTED: False,
    FailureKind.SANDBOX: False,
    FailureKind.AGENT_INCOMPLETE: False,
    FailureKind.AGENT_CRASH: False,
    FailureKind.OOM: False,
    # 原样重跑（从头、同样的时长）大概率还会超时。环境慢导致的那部分，内层超时已经分到 UPSTREAM_TRANSIENT 了
    FailureKind.TIMEOUT: False,
    FailureKind.UNKNOWN: False,  # 看不懂的失败不重试：把永久错误当临时错误，会一直重试下去
}


@dataclass(frozen=True)
class Failure:
    kind: FailureKind
    reason: str
    facts: dict[str, Any] = field(default_factory=dict)

    @property
    def retryable(self) -> bool:
        return RETRYABLE[self.kind]

    def to_payload(self) -> dict[str, Any]:
        # retryable 也落库：记下写入那一刻的判断，以后改了 RETRYABLE 表，历史事件不会跟着变
        return {
            "failure_kind": self.kind.value,
            "retryable": self.retryable,
            "reason": self.reason,
            "facts": self.facts,
        }


def classify_exception(e: BaseException) -> Failure:
    """入口②：执行器没有正常返回，而是抛出了异常。

    分类信息只能来自异常类型本身（带语义的异常，由最了解情况的那一层抛出）。
    没见过的异常（包括我们自己的 bug）一律 UNKNOWN。
    """
    reason = type(e).__name__
    if isinstance(e, CheckoutRejected):
        return Failure(FailureKind.REPO_REJECTED, reason)
    if isinstance(e, CheckoutUnavailable):
        # repo.py 内部已经快速重试过：平台层再试要慢（分钟级延迟重新入队），不能立即重派
        return Failure(FailureKind.UPSTREAM_TRANSIENT, reason)
    if isinstance(e, SandboxNetworkError):
        return Failure(FailureKind.SANDBOX, reason)  # 和容器起不来一样，是这台机器的问题，交给运维
    # CheckoutError 基类（git 起不来、工作区非空）是 worker 本机的问题，归不进上面两类
    return Failure(FailureKind.UNKNOWN, reason)


def unspecified() -> Failure:
    """执行器报告了失败却没给分类：按 fail closed 处理。"""
    return Failure(FailureKind.UNKNOWN, "unspecified")
