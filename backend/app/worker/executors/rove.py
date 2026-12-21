"""Rove 执行器：把一次 `rove run` 子进程包装成 Executor.run()。

worker 与 Rove 之间是信任边界：Rove 执行的是 LLM 决定的代码，它吐出的每一行都按不可信输入处理。

    准备工作区 + env 白名单 → 在沙箱里启动 → prompt 写 stdin 后关闭
    → 逐行读 JSONL：解析 / 类型白名单 / 清洗 → ctx.emit；checkpoint 事件另外把文件安全读出来存库
    → 等退出 → run_finished（声明）与 returncode（事实）交叉核对得出终态
    → finally：sandbox.stop（SIGTERM → grace → SIGKILL，连同 Rove 起的工具一起收拾）
    → 产物（S2-D4）：相对启动前的基线生成 patch，再在新沙箱里跑测试命令

重派（S4-D3）：之前的 attempt 留下过检查点时，不从头跑，而是
    拷上一个 attempt 的工作区和基线（拷不到就重新检出，并告诉模型工作区被重置了）
    → 写 .rove/resume.json → `rove run --resume .rove/resume.json`，stdin 不写 prompt 直接关闭

多轮对话（P0.5）：新的一轮走的也是上面这条路，只是 resume.json 多一个 follow_up（用户这一轮说的话）。
    带不带 follow_up 看检查点是谁留下的：是上一轮的（attempt < 本轮第一个 attempt）就带——
    包括"本轮第一个 attempt 一份检查点都没写就挂了"的情况，否则用户这句话就丢了；
    是本轮的，说明这句话已经在消息历史里了，按普通的崩溃恢复处理，不带。

跑在哪、怎么隔离、怎么收尾由 app.worker.sandbox 决定，这里不关心是子进程还是容器。
"""

import asyncio
import json
import os
import re
import shutil
import time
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
from app.worker.sandbox import LINE_LIMIT, ExitInfo, LocalSandbox, Sandbox

# 只转发 Rove 协议里已知的事件；未知类型不原样落库
ALLOWED_EVENT_TYPES = frozenset(
    {"run_started", "assistant_text", "tool_call", "tool_result", "usage", "compaction", "run_finished",
     "checkpoint", "resumed",  # S4-D3
     "llm_call"}  # S5-D5
)

# 从 worker 环境透传给 Rove 的变量（Rove 实际读取的那些，见 rove 源码中的 os.getenv）
# 不透传 ROVE_TEAMMATES（headless 不支持）和 ROVE_WORKSPACE（工作区只由 cwd 决定，避免两处不一致）
ENV_PASSTHROUGH = (
    "LLM_API_KEY",
    "LLM_MODEL_ID",
    "LLM_FAST_MODEL_ID",
    "LLM_BASE_URL",
    "LLM_CONTEXT_WINDOW",
    "LLM_TIMEOUT",
    "ROVE_SEARCH_PROVIDER",
    "TAVILY_API_KEY",
)
# 它们的值出现在输出里时替换掉；docker 沙箱下只以变量名出现在 argv 里
SECRET_ENV_KEYS = ("LLM_API_KEY", "TAVILY_API_KEY")

# 翻译层（S2-D6）：Rove 的退出码约定 → 平台的失败类别。Rove 的方言只在这里出现，
# 下游（worker 的 task.py/terminal.py、S4 重试）只认 FailureKind。约定见 rove 源码 headless.py 的 EXIT_CODES。
# 已知不准：Rove 把 408/409 归进 bad_request（退出码 4），其实是临时错误——Rove 待修，这里照单全收
ROVE_EXIT_KINDS: dict[int, FailureKind] = {
    1: FailureKind.AGENT_CRASH,         # crashed
    3: FailureKind.UPSTREAM_TRANSIENT,  # llm_timeout / rate_limited / llm_unavailable
    4: FailureKind.CONFIG,              # auth_failed / bad_request / config_error
    5: FailureKind.AGENT_INCOMPLETE,    # max_steps / max_tokens / refusal / context_overflow / unexpected_stop
}
# 143 cancelled 不在表里：走到 _decide 的取消只可能来自外部 SIGTERM（我们发起的取消在 run() 里就抛出了），按 unknown

MAX_FIELD_CHARS = 20_000  # 落库前单个字符串字段的上限
MESSAGE_CHARS = 200  # message 列只放摘要，完整内容在 payload
VENV_TIMEOUT = 60.0  # 建 venv（含 ensurepip）实测约 2 秒


@dataclass(frozen=True)
class _Resume:
    checkpoint: Checkpoint
    workspace_reused: bool  # False：上一个 attempt 的工作区拷不到，重新检出了
    follow_up: str | None = None  # 不为空：检查点是上一轮的，这一轮的用户消息还不在历史里（P0.5）


class RoveExecutor(Executor):
    name = "rove"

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
        command = list(self.command)
        if resume is not None:
            await self._write_resume_file(ctx, workspace, resume)
            command += ["--resume", checkpoint_files.RESUME_ARG]
        env = self._build_env(ctx.llm)
        secrets = [env[k] for k in SECRET_ENV_KEYS if len(env.get(k, "")) >= 8]
        # 选了 key 才有假 key 可用，才需要连代理；没选就完全断网
        run = self.sandbox.prepare(ctx.task_id, ctx.attempt, workspace, egress=ctx.llm is not None)

        # stderr 直接写文件：不经过 pipe，就不存在"没人读导致写满卡死"；放在工作区外，agent 的 cwd 里看不到
        stderr_path = workspace.parent / f"{ctx.attempt}.stderr.log"
        # S5-D4：sandbox.run 覆盖 Rove 进程的一生（启动 → 读事件 → 退出 → 停沙箱），工具 span 都挂在它下面。
        # 被取消（看门狗 / 超时 / 租约丢了）时 CancelledError 穿过它，span 记为 ERROR 并带上异常
        with (
            tracer.start_as_current_span(
                "sandbox.run",
                attributes={"sandbox.kind": type(self.sandbox).__name__, "rove.resumed": resume is not None},
            ) as run_span,
            stderr_path.open("wb") as stderr_file,
        ):
            proc = await run.start(command, env=env, secret_keys=SECRET_ENV_KEYS, stderr=stderr_file)
            try:
                if resume is None:
                    await self._send_prompt(proc, self._fresh_prompt(ctx))
                else:
                    # 恢复模式下 Rove 不读 stdin（prompt 已经在检查点的消息历史里）。照样写的话，
                    # prompt 比 pipe 缓冲大时 drain 会一直等一个永远不来的读者
                    assert proc.stdin is not None
                    proc.stdin.close()
                finished, dropped = await self._pump_events(proc, ctx, secrets, workspace)
                returncode = await proc.wait()
                run_span.set_attribute("process.exit_code", returncode)
                if returncode != 0:
                    run_span.set_status(Status(StatusCode.ERROR, f"exit {returncode}"))
            finally:
                # 正常结束、抛异常、被取消都走这里。只取消一次时，这里的 await 能执行完；
                # 但 stop 本身也是 await 点，清理途中再来一次取消会把它截断，容器可能残留
                # （experiments/s3d2/cancel_basics.py 场景 B）。目前不防，残留交给 S4 的 reconcile
                await run.stop(proc, self.kill_grace)

        if dropped:
            await ctx.emit("log", f"[rove] 丢弃了 {dropped} 行无法解析或不在白名单内的输出")
        exit_info = run.exit_info(returncode)
        if exit_info.oom_killed and not exit_info.oom_is_cause:
            # 失败矩阵第 7 行：工具被 OOM 杀了但 Rove 没死。不影响终态，但值得让人看到
            await ctx.emit("log", "[sandbox] 运行期间有进程被 OOM killer 杀死（不是 Agent 本身）")
        result = _decide(finished, returncode, exit_info, secrets)
        # 被取消时异常已经从上面传出去了，走不到这里；Rove 失败也照样出产物，便于排查
        await self._collect_artifacts(ctx, workspace)
        return result

    async def _prepare_fresh_workspace(self, ctx: ExecutionContext, workspace: Path) -> None:
        workspace.mkdir(parents=True, exist_ok=True)
        if ctx.repo_url is not None:
            # 先检出再拍基线：基线 = 原始仓库代码，patch 里只剩 Agent 的改动。
            # 失败（拉不到、不是 commit、超限）直接抛出，任务以失败结束，Rove 不会启动
            stats = await repo.checkout(workspace, ctx.repo_url, ctx.commit_sha, protocols=self.repo_protocols)
            await ctx.emit(
                "log",
                f"[repo] 检出 {ctx.commit_sha[:12]}：{stats.files} 个文件，{stats.total_bytes} 字节"
                f"（fetch {stats.fetch_attempts} 次）",
            )
        # 基线必须在 Rove 启动前拍：之后工作区里的一切（包括 .git）都可能被 Agent 改过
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
        """第 2 轮起，在 Rove 启动前拍下这一轮开始时的工作区，turn_patch 相对它算。
        第 1 轮不用拍：它开始时就是原始仓库代码，turn_patch 和 patch 一样（产物里直接复制一份）。"""
        if ctx.turn <= 1:
            return
        try:
            await artifacts.ensure_turn_baseline(workspace, turn_baseline_dir(workspace, ctx.turn))
        except artifacts.ArtifactError as e:
            await ctx.emit("log", f"[artifacts] 这一轮的基线没拍成，不会有这一轮单独的 patch：{e}")

    async def _ensure_venv(self, ctx: ExecutionContext, workspace: Path) -> None:
        """工作区里还没有 venv 就建一个（P0.5）：Agent pip install 的东西装进去，跟着工作区留到下一轮。

        在沙箱里建，不在宿主机上建：venv 里的 python 是指向解释器的链接，得是容器里那个。
        建不成只记一条：pip install 会失败，Agent 能看到报错，其余照常。
        """
        if self.sandbox.venv is None or (workspace / VENV_DIR / "pyvenv.cfg").is_file():
            return
        code, out, status = await self._run_oneshot(ctx, workspace, ["python", "-m", "venv", self.sandbox.venv],
                                                    timeout=VENV_TIMEOUT)
        if code == 0:
            await ctx.emit("log", f"[env] 建好了依赖环境 {VENV_DIR}，装的包会保留到下一轮")
        else:
            await ctx.emit("log", f"[env] 依赖环境没建成（{status}）：{out[-300:].decode(errors='replace')}")

    async def _restore(self, ctx: ExecutionContext, workspace: Path, *, reuse_workspace: bool = True) -> _Resume | None:
        """之前的 attempt 留下过检查点就恢复，返回 None 表示从头跑。

        工作区不进数据库，只拷检查点所属那个 attempt 的目录（不一定是上一个：attempt 2 没写检查点就挂了，
        恢复用的是 attempt 1 的检查点，就拷 attempt 1 的目录，消息和文件才对得上）。
        已知会差一点：检查点之后、被杀之前执行的那个工具改了文件，消息里没有它的结果——
        Rove 补的 INTERRUPTED 结果就是告诉模型"可能执行了一部分"。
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
        # reuse_workspace=False：旧容器没确认停掉，目录可能还在被写，不拷，走重新检出（Rove 会被告知 workspace_reset）
        reused = reuse_workspace and await asyncio.to_thread(checkpoint_files.restore_workspace, prev, workspace)
        where = "工作区沿用该 attempt 的目录" if reused else "找不到该 attempt 的工作区，重新检出，模型会被告知改动丢失"
        if follow_up is not None:
            msg = f"[turn] 第 {ctx.turn} 轮：接在 attempt {cp.attempt} 的检查点 #{cp.seq} 后面，追加这一轮的消息；{where}"
        else:
            msg = f"[checkpoint] 从 attempt {cp.attempt} 的检查点 #{cp.seq}（step {cp.step}）恢复；{where}"
        await ctx.emit("log", msg)
        return _Resume(cp, reused, follow_up)

    @staticmethod
    def _fresh_prompt(ctx: ExecutionContext) -> str:
        """从头跑时发给 Rove 的 prompt。第 2 轮起还从头跑，只会是之前一份检查点都没有（见 _restore）：
        前面的轮次连一次模型回复都没拿到，没有历史可接，把原始需求和这一轮的话拼在一起。"""
        if ctx.follow_up is None:
            return ctx.prompt
        return f"{ctx.prompt}\n\n{ctx.follow_up}"

    @staticmethod
    async def _write_resume_file(ctx: ExecutionContext, workspace: Path, resume: _Resume) -> None:
        """Rove 的 --resume 契约：{"checkpoint": <检查点文件原文>, "from_attempt", "workspace_reset"}，
        多轮对话时再加 "follow_up"（P0.5，Rove 见到它就追加一条用户消息、开始新的一轮）。"""
        doc = {
            "checkpoint": json.loads(resume.checkpoint.data),  # 存库前已校验过是合法 JSON
            "from_attempt": resume.checkpoint.attempt,
            "workspace_reset": not resume.workspace_reused,
        }
        if resume.follow_up is not None:
            doc["follow_up"] = resume.follow_up
        content = json.dumps(doc, ensure_ascii=False).encode("utf-8")
        await asyncio.to_thread(checkpoint_files.write_resume_file, workspace, content)

    async def _ingest_checkpoint(self, ctx: ExecutionContext, workspace: Path, event: dict[str, Any]) -> str | None:
        """Rove 说写好了一份检查点：从工作区安全地读出来、校验、带 fencing 存库。返回没存的原因，存了返回 None。

        任何失败都不影响任务：检查点只在重派时有用，少存一份最多是恢复时退回到更早的一份。
        """
        if ctx.save_checkpoint is None:
            return "未启用"
        try:
            verified = await asyncio.to_thread(
                checkpoint_files.read_checkpoint, workspace,
                seq=event.get("seq"), step=event.get("step"), sha256=event.get("sha256"),
            )
        except checkpoint_files.CheckpointRejected as e:
            return str(e)
        try:
            stored = await ctx.save_checkpoint(event["seq"], event["step"], verified.data, verified.sha256)
        except Exception as e:  # 数据库出错：记下来，不中断执行。取消（CancelledError）照常往外传
            return f"写库失败：{type(e).__name__}"
        # fencing 拒绝说明租约已经不是我的了，心跳会发现并停掉执行，这里不用再做什么
        return None if stored else "未写入（attempt 已不是当前持有者，或重复的 seq）"

    @staticmethod
    async def _ingest_usage(ctx: ExecutionContext, event: dict[str, Any]) -> str | None:
        """把 llm_call 里的累计用量记进库。返回没记的原因，记了返回 None。记账出错不影响任务本身。"""
        if ctx.record_usage is None:
            return "由代理记账" if ctx.llm is not None else "未启用"
        try:
            model, totals = _parse_llm_call(event)
        except ValueError as e:
            return str(e)
        try:
            await ctx.record_usage(model, totals)
        except Exception as e:  # 断连由 run_db 重试，到这里的是重试没用的错误。取消（CancelledError）照常往外传
            return f"写库失败：{type(e).__name__}"
        return None

    async def _collect_artifacts(self, ctx: ExecutionContext, workspace: Path) -> None:
        """产物出错只记一条事件，不改变 Rove 的结果。先出 patch 再跑测试：测试会在工作区里留下缓存。"""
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

    @staticmethod
    def _build_env(llm: LlmAccess | None = None) -> dict[str, str]:
        """白名单：只给 Rove 它需要的；worker 的 DATABASE_URL 等一概不继承。PATH/HOME 由沙箱决定。"""
        env = {
            "LANG": "C.UTF-8",
            "PYTHONUTF8": "1",
        }
        for key in ENV_PASSTHROUGH:
            if key in os.environ:
                env[key] = os.environ[key]
        if llm is not None:
            # 先去掉 worker 环境里所有 LLM 配置，再填代理的：漏掉一个没覆盖的，真 key 就进沙箱了
            env = {k: v for k, v in env.items() if not k.startswith("LLM_")}
            env |= {"LLM_BASE_URL": settings.llm_proxy_url, "LLM_API_KEY": llm.token, "LLM_MODEL_ID": llm.model}
            if llm.fast_model:
                env["LLM_FAST_MODEL_ID"] = llm.fast_model
        return env

    @staticmethod
    async def _send_prompt(proc: asyncio.subprocess.Process, prompt: str) -> None:
        """prompt 走 stdin 而不是 argv：argv 在 ps 里人人可见，且受 ARG_MAX 限制。"""
        assert proc.stdin is not None
        try:
            proc.stdin.write(prompt.encode("utf-8"))
            await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass  # Rove 没读 stdin 就退出了（如参数错误），结果交给 returncode 判断
        finally:
            proc.stdin.close()  # 关闭才会产生 EOF，Rove 的 sys.stdin.read() 才会返回

    async def _pump_events(
        self, proc: asyncio.subprocess.Process, ctx: ExecutionContext, secrets: list[str], workspace: Path
    ) -> tuple[dict[str, Any] | None, int]:
        """逐行读到 EOF。返回 (run_finished 事件或 None, 丢弃的行数)。

        run_finished 之后仍继续读到 EOF（不读的话 Rove 再写可能卡在满的 pipe 上），只是不再转发。
        """
        tools = _ToolSpans()
        try:
            return await self._pump_loop(proc, ctx, secrets, workspace, tools)
        finally:
            # 读到 EOF、Rove 被杀、本协程被取消都走这里：还没等到 tool_result 的工具 span 一律结束掉，
            # 不结束的 span 永远不会被导出，Jaeger 里就看不到"死在哪个工具上"
            tools.close()

    async def _pump_loop(
        self, proc: asyncio.subprocess.Process, ctx: ExecutionContext, secrets: list[str], workspace: Path,
        tools: "_ToolSpans",
    ) -> tuple[dict[str, Any] | None, int]:
        assert proc.stdout is not None
        finished: dict[str, Any] | None = None
        dropped = 0
        while True:
            try:
                line = await proc.stdout.readline()
            except ValueError:
                # 单行超过 LINE_LIMIT：StreamReader 已丢掉这段数据，流可以继续读。
                # 若当时还没读到换行，该行剩下的尾巴会作为下一行出现，按非 JSON 丢弃
                # （见 CPython asyncio.streams.StreamReader.readline 的 LimitOverrunError 分支）
                dropped += 1
                continue
            if not line:
                return finished, dropped
            if finished is not None:
                continue

            try:
                event = json.loads(line)
            except ValueError:  # 含 JSONDecodeError 与非法 UTF-8
                dropped += 1
                continue
            event_type = event.get("type") if isinstance(event, dict) else None
            if event_type not in ALLOWED_EVENT_TYPES:
                dropped += 1
                continue

            payload = _sanitize(event, secrets)
            tools.on_event(payload)
            if event_type == "run_finished":
                finished = payload
            elif event_type == "checkpoint":
                # 用原始 event 里的 seq/step/sha256（清洗只动字符串，但没必要让校验依赖它）
                reason = await self._ingest_checkpoint(ctx, workspace, event)
                payload["stored"] = reason is None
                if reason is not None:
                    payload["not_stored_reason"] = _sanitize(reason, secrets)
            elif event_type == "llm_call":
                # 先记用量再 emit：任务已经不归我时 emit 会抛 FencedOut 停掉执行，但这次调用的钱已经花了
                reason = await self._ingest_usage(ctx, payload)
                payload["recorded"] = reason is None
                if reason is not None:
                    payload["not_recorded_reason"] = _sanitize(reason, secrets)
            await ctx.emit(event_type, _summarize(payload), payload)


# 工具名来自沙箱，是不可信输入，又要拿来拼 span 名：span 名在 Jaeger 里是要被聚合、筛选的维度，
# 不能让沙箱塞进任意字符串（无限多种名字 / 超长名字）。不合规的一律叫 tool.other，原名不记
_TOOL_NAME = re.compile(r"[a-z][a-z0-9_]{0,47}")


class _ToolSpans:
    """S5-D4：把 Rove 的 tool_call / tool_result 按 call_id 配对成 span，父亲是当前 span（sandbox.run）。

    时间用事件里 Rove 打的 ts（工具真正开始、结束的时刻），而不是 worker 读到这一行的时刻。
    ts 同样不可信：夹在 [开始读事件的时刻, 现在] 之间，伪造的时间戳只会让 span 变短，不会把时间轴拉乱。
    LLM 调用不在这里：Rove 没有"开始调用 LLM"的事件，只能推算，留到 D5 改协议后再做。
    """

    def __init__(self) -> None:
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
            span.set_status(Status(StatusCode.ERROR, "no tool_result: rove exited or was stopped mid-call"))
            span.end()
        self._open.clear()


def _decide(
    finished: dict[str, Any] | None, returncode: int, exit_info: ExitInfo, secrets: list[str]
) -> ExecutionResult:
    """终态由 worker 判定：run_finished 是 Rove 的声明（reason），returncode 是事实（facts），两者一致才采信声明。

    exit_info 是沙箱对这次退出的观测（本地的 -9 和容器的 137 是同一件事，OOM 只有容器知道）。
    纯函数：不碰进程和数据库，失败矩阵可以直接表驱动测试。
    """
    facts = exit_info.facts()
    if finished is not None and finished.get("exit_code") == returncode:
        reason = str(finished.get("reason") or f"exit_{returncode}")
        if returncode == 0:
            return ExecutionResult(success=True, message=f"[rove] {reason}")
        detail = finished.get("detail") or ""
        kind = ROVE_EXIT_KINDS.get(returncode, FailureKind.UNKNOWN)  # 约定外的退出码：fail closed
        return ExecutionResult(
            success=False,
            message=f"[rove] {reason}: {detail}".rstrip(": "),
            failure=Failure(kind, reason, facts),
        )

    # 声明缺失或与事实不符：Rove 的话不可信，只按平台自己的观测分类
    if finished is None:
        message = f"[rove] {exit_info.cause}，没有 run_finished"
        reason = "no_run_finished"
    else:
        claimed = _sanitize(f"{finished.get('reason')}/{finished.get('exit_code')}", secrets)
        message = f"[rove] {exit_info.cause}，与 run_finished({claimed}) 不符，以退出码为准"
        reason = "run_finished_mismatch"
        facts["claimed"] = claimed  # 留作证据：Rove 当时说了什么

    if exit_info.docker_error:
        failure = Failure(FailureKind.SANDBOX, f"docker_exit_{returncode}", facts)
    elif exit_info.oom_is_cause:
        failure = Failure(FailureKind.OOM, "oom_killed", facts)
    else:
        failure = Failure(FailureKind.UNKNOWN, reason, facts)
    return ExecutionResult(success=False, message=message, failure=failure)


MAX_COUNT = 10**12  # 单个计数的上限：远大于真实用量，又不会让 BIGINT 溢出


def _parse_llm_call(event: dict[str, Any]) -> tuple[str, UsageTotals]:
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


def _sanitize(value: Any, secrets: list[str]) -> Any:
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
        return {_sanitize(str(k), secrets): _sanitize(v, secrets) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize(v, secrets) for v in value]
    return value


def _summarize(event: dict[str, Any]) -> str:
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
