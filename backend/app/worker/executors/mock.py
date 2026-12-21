import asyncio

from app.services.usage import UsageTotals
from app.worker.executors.base import ExecutionContext, ExecutionResult, Executor
from app.worker.failures import Failure, FailureKind


class MockExecutor(Executor):
    name = "mock"

    def __init__(self, step_delay: float = 0.3) -> None:
        self.step_delay = step_delay

    async def run(self, ctx: ExecutionContext) -> ExecutionResult:
        await ctx.emit("log", f"[mock] 收到任务：{ctx.title}")
        await asyncio.sleep(self.step_delay)

        await ctx.emit("log", "[mock] 分析任务……")
        await asyncio.sleep(self.step_delay)

        await ctx.emit("log", "[mock] 执行步骤 1/2")
        await asyncio.sleep(self.step_delay)

        await ctx.emit(
            "usage",
            "[mock] token 消耗",
            {"input_tokens": 1200, "output_tokens": 350, "model": "mock-model"},
        )
        if ctx.record_usage is not None:
            await ctx.record_usage("mock-model", UsageTotals(calls=1, input_tokens=1200, output_tokens=350))
        await ctx.emit("log", "[mock] 执行步骤 2/2")
        await asyncio.sleep(self.step_delay)

        if "fail" in ctx.prompt.lower():
            await ctx.emit("log", "[mock] 模拟失败：执行出错", {"error": "simulated failure"})
            return ExecutionResult(
                success=False,
                message="simulated failure",
                failure=Failure(FailureKind.AGENT_INCOMPLETE, "simulated_failure"),
            )

        return ExecutionResult(success=True, message="[mock] 任务完成")
