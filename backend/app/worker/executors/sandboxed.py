"""沙箱化 Agent 执行器的公共基类：与具体 Agent 协议无关的工作区、沙箱、产物、测试、追踪与清洗逻辑。

子类（如 RoveExecutor、PiExecutor）只负责自己协议的 6 个钩子：
    build_command / build_env(+secret_env_keys) / write_resume_state /
    send_input / pump_events / decide
（以及可选的 prepare_agent_files，用于在启动前写入工作区内的配置文件）。

主流程（run）：
    停掉本机旧 attempt 孤儿 → 恢复检查点与工作区 → 清理旧工作区 → 检出/拍基线 → 轮次基线 → venv
    → 写配置文件 / 恢复状态 → 在沙箱里启动 → 发输入 → 逐行读事件 → 等退出 → finally 停沙箱
    → 交叉核对得出终态 → 生成 patch / turn_patch → 在新沙箱里跑测试命令
"""

import asyncio
import json
import re
import shutil
import time
from abc import abstractmethod
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any

from opentelemetry.trace import Span, Status, StatusCode

from app.core.config import settings
from app.core.tracing import tracer
from app.services.artifacts import ARTIFACT_FILES, VENV_DIR, ArtifactName, artifacts_dir, turn_baseline_dir
from app.services.checkpoints import Checkpoint
from app.services.llm_access import LlmAccess
from app.services.usage import UsageTotals
from app.worker import artifacts, checkpoint_files, repo, test_results
from app.worker.executors.base import ExecutionContext, ExecutionResult, Executor
from app.worker.failures import Failure, FailureKind
from app.worker.sandbox import ExitInfo, LocalSandbox, Sandbox

MAX_FIELD_CHARS = 100_000  # 落库前单个字符串字段的上限（长调研报告通常 2–5 万字，10 万字兼顾完整性与防爆库）
MESSAGE_CHARS = 200  # message 列只放摘要，完整内容在 payload
VENV_TIMEOUT = 60.0  # 建 venv（含 ensurepip）实测约 2 秒
MAX_COUNT = 10**12  # 单个计数的上限：远大于真实用量，又不会让 BIGINT 溢出


@dataclass(frozen=True)
class ResumeState:
    checkpoint: Checkpoint
    workspace_reused: bool  # False：上一个 attempt 的工作区拷不到，重新检出了
    follow_up: str | None = None  # 不为空：检查点是上一轮的，这一轮的用户消息还不在历史里（P0.5）


@dataclass
class AgentOutcome:
    """一次 Agent stdout 读取的汇总。子类按协议继承扩展字段，再交给 decide() 判终态。"""

    dropped: int = 0


class SandboxedAgentExecutor(Executor):
    """在沙箱里运行外部 CLI Agent 的通用执行器基类。"""

    # 它们的值出现在输出里时替换掉；docker 沙箱下只以变量名出现在 argv 里
    secret_env_keys: tuple[str, ...] = ()

    def __init__(
        self,
        command: list[str],
        workspace_root: Path,
        kill_grace: float = 5.0,
        sandbox: Sandbox | None = None,
        artifact_max_bytes: int = 5 << 20,
        test_timeout: float = 600.0,
        repo_protocols: tuple[str, ...] = ("https",),  # 只给测试改成 ("file",)，见 app.worker.repo
    ) -> None:
        self.command = list(command)
        self.workspace_root = Path(workspace_root).resolve()
        self.kill_grace = kill_grace
        self.sandbox = sandbox or LocalSandbox()
        self.artifact_max_bytes = artifact_max_bytes
        self.test_timeout = test_timeout
        self.repo_protocols = repo_protocols

    # ---------- 子类钩子 ----------

    async def prepare_agent_files(
        self, ctx: ExecutionContext, workspace: Path, resume: ResumeState | None
    ) -> None:
        """可选：启动前向工作区写入 Agent 需要的配置文件（如 Pi 的 models.json）。默认无操作。"""

    @abstractmethod
    def build_command(self, ctx: ExecutionContext, resume: ResumeState | None) -> list[str]:
        """构造要在沙箱里执行的完整 argv。"""

    @abstractmethod
    def build_env(self, llm: LlmAccess | None = None) -> dict[str, str]:
        """白名单构造环境变量；worker 的 DATABASE_URL 等一概不继承。PATH/HOME 由沙箱决定。"""

    @abstractmethod
    async def write_resume_state(self, ctx: ExecutionContext, workspace: Path, resume: ResumeState) -> None:
        """恢复模式下把检查点写回工作区（如 Rove 的 .rove/resume.json、Pi 的会话文件）。"""

    @abstractmethod
    async def send_input(
        self, proc: asyncio.subprocess.Process, ctx: ExecutionContext, resume: ResumeState | None
    ) -> None:
        """进程启动后往 stdin 写输入（或直接关闭 stdin）。"""

    @abstractmethod
    async def pump_events(
        self,
        proc: asyncio.subprocess.Process,
        ctx: ExecutionContext,
        secrets: list[str],
        workspace: Path,
    ) -> AgentOutcome:
        """逐行读 stdout 到 EOF，完成解析 / 清洗 / emit，返回供 decide() 使用的结果对象。"""

    @abstractmethod
    def decide(
        self,
        outcome: AgentOutcome,
        returncode: int,
        exit_info: ExitInfo,
        secrets: list[str],
    ) -> ExecutionResult:
        """结合事件流观测与进程退出事实，判定本次执行的终态与失败分类。"""

    async def on_decided(
        self,
        ctx: ExecutionContext,
        outcome: AgentOutcome,
        result: ExecutionResult,
        returncode: int,
        secrets: list[str],
    ) -> None:
        """可选：终态判定后、收产物前的收尾回调（如 Pi 在此处合成并发送 run_finished）。默认无操作。"""

    # ---------- 主流程 ----------

    async def run(self, ctx: ExecutionContext) -> ExecutionResult:
        # 每个 attempt 一个目录：租约过期后僵尸 worker 醒来，也不会和新 attempt 写同一个工作区
        workspace = self.workspace_root / str(ctx.task_id) / str(ctx.attempt)
        # S4-D5：上一个 attempt 的容器可能还活着（worker 被 kill -9，没走到 stop）。先停它：
        # 拷一个还在被写的目录，拷到的只是某一刻的切片；不停它，它还会一直跑、一直花钱
        prev_stopped = ctx.attempt <= 1 or await self.sandbox.stop_previous_attempts(ctx.task_id, ctx.attempt)
        if not prev_stopped:
            await ctx.emit("log", "[sandbox] 没能确认上一个 attempt 的容器已经停掉：不沿用它的工作区")
        resume = await self._restore(ctx, workspace, reuse_workspace=prev_stopped)
        if prev_stopped and ctx.attempt > 1:
            await self._prune(ctx, workspace, keep=resume.checkpoint.attempt if resume is not None else None)
        if resume is None or not resume.workspace_reused:
            await self._prepare_fresh_workspace(ctx, workspace)
        await self._ensure_turn_baseline(ctx, workspace)
        await self._ensure_venv(ctx, workspace)
        await self.prepare_agent_files(ctx, workspace, resume)
        if resume is not None:
            await self.write_resume_state(ctx, workspace, resume)
        command = self.build_command(ctx, resume)
        env = self.build_env(ctx.llm)
        secrets = [env[k] for k in self.secret_env_keys if len(env.get(k, "")) >= 8]
        # 选了 key 才有假 key 可用，才需要连代理；没选就完全断网
        run = self.sandbox.prepare(ctx.task_id, ctx.attempt, workspace, egress=ctx.llm is not None)

        # stderr 直接写文件：不经过 pipe，就不存在"没人读导致写满卡死"；放在工作区外，agent 的 cwd 里看不到
        stderr_path = workspace.parent / f"{ctx.attempt}.stderr.log"
        # S5-D4：sandbox.run 覆盖 Agent 进程的一生（启动 → 读事件 → 退出 → 停沙箱），工具 span 都挂在它下面。
        # 被取消（看门狗 / 超时 / 租约丢了）时 CancelledError 穿过它，span 记为 ERROR 并带上异常
        with (
            tracer.start_as_current_span(
                "sandbox.run",
                attributes={"sandbox.kind": type(self.sandbox).__name__, f"{self.name}.resumed": resume is not None},
            ) as run_span,
            stderr_path.open("wb") as stderr_file,
        ):
            proc = await run.start(command, env=env, secret_keys=self.secret_env_keys, stderr=stderr_file)
            try:
                await self.send_input(proc, ctx, resume)
                outcome = await self.pump_events(proc, ctx, secrets, workspace)
                returncode = await proc.wait()
                run_span.set_attribute("process.exit_code", returncode)
                if returncode != 0:
                    run_span.set_status(Status(StatusCode.ERROR, f"exit {returncode}"))
            finally:
                # 正常结束、抛异常、被取消都走这里。只取消一次时，这里的 await 能执行完；
                # 但 stop 本身也是 await 点，清理途中再来一次取消会把它截断，容器可能残留
                # （experiments/s3d2/cancel_basics.py 场景 B）。目前不防，残留交给 S4 的 reconcile
                await run.stop(proc, self.kill_grace)

        if outcome.dropped:
            await ctx.emit("log", f"[{self.name}] 丢弃了 {outcome.dropped} 行无法解析或不在白名单内的输出")
        exit_info = run.exit_info(returncode)
        if exit_info.oom_killed and not exit_info.oom_is_cause:
            # 失败矩阵第 7 行：工具被 OOM 杀了但 Agent 没死。不影响终态，但值得让人看到
            await ctx.emit("log", "[sandbox] 运行期间有进程被 OOM killer 杀死（不是 Agent 本身）")
        result = self.decide(outcome, returncode, exit_info, secrets)
        await self.on_decided(ctx, outcome, result, returncode, secrets)
        # 被取消时异常已经从上面传出去了，走不到这里；Agent 失败也照样出产物，便于排查
        await self._collect_artifacts(ctx, workspace)
        return result

    # ---------- 工作区、基线、环境与恢复 ----------

    async def _prepare_fresh_workspace(self, ctx: ExecutionContext, workspace: Path) -> None:
        workspace.mkdir(parents=True, exist_ok=True)
        if ctx.repo_url is not None:
            # 先检出再拍基线：基线 = 原始仓库代码，patch 里只剩 Agent 的改动。
            # 失败（拉不到、不是 commit、超限）直接抛出，任务以失败结束，Agent 不会启动
            stats = await repo.checkout(
                workspace,
                ctx.repo_url,
                ctx.commit_sha,
                protocols=self.repo_protocols,
                max_files=settings.repo_max_files,
                max_bytes=settings.repo_max_bytes,
            )
            await ctx.emit(
                "log",
                f"[repo] 检出 {ctx.commit_sha[:12]}：{stats.files} 个文件，{stats.total_bytes} 字节"
                f"（fetch {stats.fetch_attempts} 次）",
            )
            # 刚完成 checkout，workspace/.git 尚未暴露给 Agent，直接复用其 pack 建私有基线，避开大仓重哈希
            await artifacts.snapshot_baseline_from_checkout(workspace, ctx.commit_sha)
            return
        # 无仓库任务：工作区为空，拍空树基线
        await artifacts.snapshot_baseline(workspace)

    async def _prune(self, ctx: ExecutionContext, workspace: Path, *, keep: int | None) -> None:
        """在拷完要沿用的工作区之后删旧的（见 checkpoint_files.prune_workspaces）。删不掉只记一条，不影响执行。"""
        try:
            removed = await asyncio.to_thread(
                checkpoint_files.prune_workspaces, workspace.parent, current=ctx.attempt, keep=keep, turn=ctx.turn
            )
        except OSError as e:
            await ctx.emit("log", f"[workspace] 清理旧工作区失败：{type(e).__name__}")
            return
        if removed:
            await ctx.emit("log", f"[workspace] 清理了用不到的旧工作区：{', '.join(removed)}")

    async def _ensure_turn_baseline(self, ctx: ExecutionContext, workspace: Path) -> None:
        """第 2 轮起，在 Agent 启动前拍下这一轮开始时的工作区，turn_patch 相对它算。
        第 1 轮不用拍：它开始时就是原始仓库代码，turn_patch 和 patch 一样（产物里直接复制一份）。"""
        if ctx.turn <= 1:
            return
        try:
            await artifacts.ensure_turn_baseline(workspace, turn_baseline_dir(workspace, ctx.turn))
        except artifacts.ArtifactError as e:
            await ctx.emit("log", f"[artifacts] 这一轮的基线没拍成，不会有这一轮单独的 patch：{e}")

    @staticmethod
    def _needs_python_venv(ctx: ExecutionContext, workspace: Path) -> bool:
        """无仓库任务、测试命令涉及 Python，或仓库本身含 Python 项目特征时建 venv；
        纯非 Python 仓库（如 TypeScript/Go/Rust 调研）跳过，省去一次独立容器启动。"""
        if ctx.repo_url is None:
            return True
        if ctx.test_command and re.search(r"\b(python3?|pytest|pip3?|uv|unittest)\b", ctx.test_command):
            return True
        markers = ("pyproject.toml", "setup.py", "setup.cfg", "Pipfile", "tox.ini", "requirements.txt")
        if any((workspace / m).is_file() for m in markers):
            return True
        if (workspace / "backend" / "pyproject.toml").is_file():
            return True
        try:
            for entry in workspace.iterdir():
                name = entry.name
                if name.endswith(".py") or (name.startswith("requirements") and name.endswith(".txt")):
                    return True
        except OSError:
            pass
        return False

    async def _ensure_venv(self, ctx: ExecutionContext, workspace: Path) -> None:
        """工作区里还没有 venv 且任务需要 Python 环境时建一个（P0.5）：Agent pip install 的东西装进去，跟着工作区留到下一轮。

        在沙箱里建，不在宿主机上建：venv 里的 python 是指向解释器的链接，得是容器里那个。
        建不成只记一条：pip install 会失败，Agent 能看到报错，其余照常。
        """
        if self.sandbox.venv is None or (workspace / VENV_DIR / "pyvenv.cfg").is_file():
            return
        if not self._needs_python_venv(ctx, workspace):
            return
        code, out, status = await self._run_oneshot(
            ctx, workspace, ["python", "-m", "venv", "--system-site-packages", self.sandbox.venv], timeout=VENV_TIMEOUT
        )
        if code == 0:
            await ctx.emit("log", f"[env] 建好了依赖环境 {VENV_DIR}，装的包会保留到下一轮")
        else:
            await ctx.emit("log", f"[env] 依赖环境没建成（{status}）：{out[-300:].decode(errors='replace')}")

    async def _restore(
        self, ctx: ExecutionContext, workspace: Path, *, reuse_workspace: bool = True
    ) -> ResumeState | None:
        """之前的 attempt 留下过检查点就恢复，返回 None 表示从头跑。

        工作区不进数据库，只拷检查点所属那个 attempt 的目录（不一定是上一个：attempt 2 没写检查点就挂了，
        恢复用的是 attempt 1 的检查点，就拷 attempt 1 的目录，消息和文件才对得上）。
        """
        if ctx.load_checkpoint is None:
            return None
        cp = await ctx.load_checkpoint()
        if cp is None:
            if ctx.follow_up is not None:
                await ctx.emit("log", f"[turn] 第 {ctx.turn} 轮：之前的轮次没留下检查点（还没调过模型就结束了），"
                                      "从头跑，把原始需求和这一轮的消息一起发给模型")
            return None
        # 检查点是上一轮留下的：这一轮用户说的话还不在消息历史里，要带上
        follow_up = ctx.follow_up if ctx.follow_up is not None and cp.attempt < ctx.turn_first_attempt else None
        prev = self.workspace_root / str(ctx.task_id) / str(cp.attempt)
        # 拷目录可能很慢，放进线程池：卡住事件循环会饿死心跳，租约过期被回收（S4-D1）。
        # reuse_workspace=False：旧容器没确认停掉，目录可能还在被写，不拷，走重新检出（模型会被告知改动丢失）
        reused = reuse_workspace and await asyncio.to_thread(checkpoint_files.restore_workspace, prev, workspace)
        where = "工作区沿用该 attempt 的目录" if reused else "找不到该 attempt 的工作区，重新检出，模型会被告知改动丢失"
        if follow_up is not None:
            msg = f"[turn] 第 {ctx.turn} 轮：接在 attempt {cp.attempt} 的检查点 #{cp.seq} 后面，追加这一轮的消息；{where}"
        else:
            msg = f"[checkpoint] 从 attempt {cp.attempt} 的检查点 #{cp.seq}（step {cp.step}）恢复；{where}"
        await ctx.emit("log", msg)
        return ResumeState(cp, reused, follow_up)

    @staticmethod
    def _fresh_prompt(ctx: ExecutionContext) -> str:
        """从头跑时发给 Agent 的 prompt。第 2 轮起还从头跑，只会是之前一份检查点都没有（见 _restore）：
        前面的轮次连一次模型回复都没拿到，没有历史可接，把原始需求和这一轮的话拼在一起。"""
        if ctx.follow_up is None:
            return ctx.prompt
        return f"{ctx.prompt}\n\n{ctx.follow_up}"

    @staticmethod
    async def _ingest_usage(ctx: ExecutionContext, event: dict[str, Any]) -> str | None:
        """把 llm_call 里的累计用量记进库。返回没记的原因，记了返回 None。记账出错不影响任务本身。"""
        if ctx.record_usage is None:
            return "由代理记账" if ctx.llm is not None else "未启用"
        try:
            model, totals = parse_llm_call(event)
        except ValueError as e:
            return str(e)
        try:
            await ctx.record_usage(model, totals)
        except Exception as e:  # 断连由 run_db 重试，到这里的是重试没用的错误。取消（CancelledError）照常往外传
            return f"写库失败：{type(e).__name__}"
        return None

    # ---------- 产物与测试 ----------

    async def _collect_artifacts(self, ctx: ExecutionContext, workspace: Path) -> None:
        """产物出错只记一条事件，不改变 Agent 的结果。先出 patch 再跑测试：测试会在工作区里留下缓存。"""
        out_dir = artifacts_dir(workspace)
        out_dir.mkdir(exist_ok=True)
        try:
            size = await artifacts.write_patch(
                workspace, out_dir / ARTIFACT_FILES[ArtifactName.PATCH], self.artifact_max_bytes
            )
            await ctx.emit("log", f"[artifacts] patch {size} 字节")
        except artifacts.ArtifactError as e:
            await ctx.emit("log", f"[artifacts] patch 未生成：{e}")
        await self._collect_turn_patch(ctx, workspace, out_dir)

        if ctx.test_command:
            await self._run_tests(ctx, workspace, out_dir)

    async def _collect_turn_patch(self, ctx: ExecutionContext, workspace: Path, out_dir: Path) -> None:
        """这一轮单独的改动（P0.5）。第 1 轮和 patch 相同，复制一份；之后相对这一轮的基线算。"""
        dest = out_dir / ARTIFACT_FILES[ArtifactName.TURN_PATCH]
        patch = out_dir / ARTIFACT_FILES[ArtifactName.PATCH]
        try:
            if ctx.turn <= 1:
                if patch.is_file():
                    await asyncio.to_thread(shutil.copyfile, patch, dest)
                return
            turn_git = turn_baseline_dir(workspace, ctx.turn)
            if not (turn_git / artifacts.TURN_BASELINE_READY).is_file():
                return  # 基线没拍成，启动前已经记过
            size = await artifacts.write_patch(workspace, dest, self.artifact_max_bytes, git_dir=turn_git)
            await ctx.emit("log", f"[artifacts] 第 {ctx.turn} 轮的 patch {size} 字节")
        except (artifacts.ArtifactError, OSError) as e:
            await ctx.emit("log", f"[artifacts] 这一轮的 patch 未生成：{e}")

    async def _run_oneshot(
        self, ctx: ExecutionContext, workspace: Path, argv: list[str], *, timeout: float
    ) -> tuple[int | None, bytes, str]:
        """在新的沙箱里跑一条命令（断网、不给任何密钥），返回 (退出码，超时是 None；输出结尾；一句话状态)。
        stdout 和 stderr 合在一起，太长只留结尾（报错和汇总都在最后）。"""
        run = self.sandbox.prepare(ctx.task_id, ctx.attempt, workspace)
        env = {"LANG": "C.UTF-8", "PYTHONUTF8": "1"}
        proc = await run.start(argv, env=env, secret_keys=(),
                               stderr=asyncio.subprocess.STDOUT)  # type: ignore[arg-type]
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.close()
        tail = bytearray()
        timed_out = False
        try:
            async with asyncio.timeout(timeout):  # 卡死不能拖住 worker
                while chunk := await proc.stdout.read(1 << 16):
                    tail = (tail + chunk)[-self.artifact_max_bytes :]
                await proc.wait()
        except TimeoutError:
            timed_out = True
        finally:
            await run.stop(proc, self.kill_grace)
        if timed_out:
            return None, bytes(tail), f"超过 {timeout:g}s 被终止"
        return proc.returncode, bytes(tail), run.exit_info(proc.returncode).cause

    async def _run_tests(self, ctx: ExecutionContext, workspace: Path, out_dir: Path) -> None:
        """在新的沙箱里跑测试命令：跑测试就是执行 Agent 写的代码，绝不能在宿主机上跑。

        产出两份：完整输出（test_output.txt）和结构化摘要（test_result.json，P0.5）。
        摘要同时作为 test_result 事件发出去，前端从事件流里就能拿到，不用等任务结束再下载。
        """
        assert ctx.test_command is not None
        started = time.monotonic()
        code, tail, status = await self._run_oneshot(ctx, workspace, ["sh", "-c", ctx.test_command],
                                                     timeout=self.test_timeout)
        result = test_results.summarize(ctx.test_command, code, tail, status, time.monotonic() - started)
        (out_dir / ARTIFACT_FILES[ArtifactName.TEST_OUTPUT]).write_bytes(
            f"$ {ctx.test_command}\n# {status}\n\n".encode() + tail
        )
        (out_dir / ARTIFACT_FILES[ArtifactName.TEST_RESULT]).write_text(json.dumps(result, ensure_ascii=False))
        await ctx.emit("test_result", f"[tests] {status}", result)


# ---------- 公共辅助：工具追踪、用量校验、清洗、摘要、异常退出分类 ----------

# 工具名来自沙箱，是不可信输入，又要拿来拼 span 名：span 名在 Jaeger 里是要被聚合、筛选的维度，
# 不能让沙箱塞进任意字符串（无限多种名字 / 超长名字）。不合规的一律叫 tool.other，原名不记
_TOOL_NAME = re.compile(r"[a-z][a-z0-9_]{0,47}")


class ToolSpans:
    """S5-D4：把 tool_call / tool_result 按 call_id 配对成 span，父亲是当前 span（sandbox.run）。

    时间优先用事件里带的 ts（工具真正开始、结束的时刻），没有就用读到的时刻。
    ts 同样不可信：夹在 [开始读事件的时刻, 现在] 之间，伪造的时间戳只会让 span 变短，不会把时间轴拉乱。
    """

    def __init__(self, agent_name: str = "agent") -> None:
        self._agent_name = agent_name
        self._open: dict[str, Span] = {}
        self._floor = time.time_ns()

    def _ts(self, event: dict[str, Any]) -> int:
        now = time.time_ns()
        ts = event.get("ts")
        if isinstance(ts, bool) or not isinstance(ts, (int, float)):
            return now
        try:
            return min(max(int(ts * 1_000_000_000), self._floor), now)
        except (OverflowError, ValueError):  # inf / nan
            return now

    def on_event(self, event: dict[str, Any]) -> None:
        kind = event.get("type")
        call_id = event.get("call_id")
        if not isinstance(call_id, str):
            return
        if kind == "tool_call" and call_id not in self._open:
            name = event.get("name")
            name = name if isinstance(name, str) and _TOOL_NAME.fullmatch(name) else "other"
            self._open[call_id] = tracer.start_span(
                f"tool.{name}", start_time=self._ts(event), attributes={"tool.call_id": call_id[:64]}
            )
        elif kind == "tool_result" and (span := self._open.pop(call_id, None)) is not None:
            if event.get("is_error") is True:
                # 工具失败不等于任务失败（模型会换个办法），但这个工具调用本身是失败的
                kind_ = event.get("error_kind")
                span.set_status(Status(StatusCode.ERROR, kind_[:64] if isinstance(kind_, str) else "tool error"))
            span.end(end_time=self._ts(event))

    def close(self) -> None:
        for span in self._open.values():
            span.set_status(
                Status(StatusCode.ERROR, f"no tool_result: {self._agent_name} exited or was stopped mid-call")
            )
            span.end()
        self._open.clear()


def classify_abnormal_exit(exit_info: ExitInfo, reason: str, facts: dict[str, Any]) -> Failure:
    """Agent 没按协议正常结束时，按平台自己的观测（docker 错误 / OOM / 其他）分类。"""
    if exit_info.docker_error:
        return Failure(FailureKind.SANDBOX, f"docker_exit_{exit_info.returncode}", facts)
    if exit_info.oom_is_cause:
        return Failure(FailureKind.OOM, "oom_killed", facts)
    return Failure(FailureKind.UNKNOWN, reason, facts)


def parse_llm_call(event: dict[str, Any]) -> tuple[str, UsageTotals]:
    """校验沙箱报来的用量，不合规就抛 ValueError。只校验形状，数字真不真平台无从得知（要靠网关自己计量）。"""
    model, total = event.get("model"), event.get("total")
    if not isinstance(model, str) or not 1 <= len(model) <= 100:
        raise ValueError("model 不合法")
    if not isinstance(total, dict):
        raise ValueError("缺少 total")
    counts = {}
    for f in fields(UsageTotals):
        n = total.get(f.name, 0)
        # bool 是 int 的子类，要单独排除；负数会把账冲掉
        if isinstance(n, bool) or not isinstance(n, int) or not 0 <= n <= MAX_COUNT:
            raise ValueError(f"total.{f.name} 不合法")
        counts[f.name] = n
    return model, UsageTotals(**counts)


def sanitize(value: Any, secrets: list[str]) -> Any:
    """递归清洗：去掉 NUL（PG text/jsonb 存不了）、替换密钥、截断超长字符串。

    其余控制字符和 HTML 原样保留，由显示端转义（前端用 textContent 渲染）。
    """
    if isinstance(value, str):
        value = value.replace("\x00", "")
        for secret in secrets:
            value = value.replace(secret, "***")
        if len(value) > MAX_FIELD_CHARS:
            value = value[:MAX_FIELD_CHARS] + f"…[truncated {len(value) - MAX_FIELD_CHARS} chars]"
        return value
    if isinstance(value, dict):
        return {sanitize(str(k), secrets): sanitize(v, secrets) for k, v in value.items()}
    if isinstance(value, list):
        return [sanitize(v, secrets) for v in value]
    return value


def summarize_event(event: dict[str, Any]) -> str:
    """message 列的一行摘要，完整内容在 payload。"""
    match event.get("type"):
        case "assistant_text":
            text = str(event.get("text", ""))
        case "tool_call":
            text = f"调用 {event.get('name')}"
        case "tool_result":
            status = "失败" if event.get("is_error") else "完成"
            text = f"{event.get('name')} {status}"
        case "usage":
            text = f"tokens in={event.get('input_tokens')} out={event.get('output_tokens')}"
        case "llm_call":
            text = f"调用模型 {event.get('model')}（{event.get('latency_ms')} ms）"
        case "run_finished":
            text = f"结束：{event.get('reason')}（exit_code={event.get('exit_code')}）"
        case "checkpoint":
            text = f"检查点 #{event.get('seq')}（step {event.get('step')}）"
            if not event.get("stored"):
                text += f" 未保存：{event.get('not_stored_reason')}"
        case "resumed":
            text = f"从检查点 #{event.get('seq')} 恢复（检查点在 step {event.get('step')}）"
        case other:
            text = str(other)
    return text[:MESSAGE_CHARS]
