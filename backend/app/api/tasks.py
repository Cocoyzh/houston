import logging
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response, status
from fastapi.responses import FileResponse
from sqlalchemy import case, func, literal, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import CurrentUser
from app.api.limits import limit_submit
from app.core.config import settings
from app.core.tracing import current_trace_context, tag_task_on_current_span
from app.db.session import get_session
from app.models.llm_key import LlmKey
from app.models.task import ExecutorType, Task, TaskStatus
from app.models.task_turn import TaskTurn
from app.models.user import User
from app.schemas.task import TaskCreate, TaskPage, TaskRead, TaskUpdate, TurnCreate, TurnRead
from app.schemas.usage import TaskUsageRead
from app.services.git import GitUnavailable, RefNotFound, resolve_ref
from app.services.artifacts import ARTIFACT_FILES, ArtifactName, artifact_path
from app.services.cursor import InvalidCursor, decode_cursor, encode_cursor
from app.services.events import append_event
from app.services.notify import notify_task
from app.services.state_machine import TERMINAL_STATUSES
from app.services.usage import task_usage

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/tasks", tags=["tasks"])


async def _get_owned_task(session: AsyncSession, task_id: uuid.UUID, user: User) -> Task:
    """按 ID 查当前用户自己的任务；不存在、或者是别人的，都是同一个 404（S5-D2）。

    归属写在 WHERE 里，不是查出来再比较：别人的任务根本不会进内存。
    不用 403：那等于告诉对方"这个 ID 真的存在"。
    按 ID 取任务的接口都走这里，不要直接 session.get(Task, task_id)。
    """
    task = await session.scalar(select(Task).where(Task.id == task_id, Task.user_id == user.id))
    if task is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found")
    return task


@router.post("", response_model=TaskRead, status_code=status.HTTP_201_CREATED)
async def create_task(
    data: TaskCreate,
    response: Response,
    user: CurrentUser,
    session: AsyncSession = Depends(get_session),
    idempotency_key: Annotated[
        str | None,
        Header(min_length=1, max_length=255, description="客户端为每次逻辑提交生成，重试时复用"),
    ] = None,
):
    """创建并提交新任务（S1-D5：幂等提交；S2-D5：仓库来源）。

    新建返回 201；同一用户带同一个 Idempotency-Key 再次提交，返回已有任务和 200。
    唯一性由 UNIQUE(user_id, idempotency_key) 保证。ON CONFLICT DO NOTHING 让冲突
    走正常返回路径（0 行），而不是抛 IntegrityError 把整个事务变成 aborted。

    带 repo_url 时，服务端用 ls-remote 把 ref 解析成 commit_sha 再入库。结构是
    "短事务 → 网络调用 → 短事务"：网络调用夹在两个事务之间，不在任何一个事务里面。
    """
    if idempotency_key is not None:
        # 先按 key 查：第一次提交其实成功了、只是响应丢了的重试，直接返回已有任务，不再依赖 GitHub。
        # 否则重试撞上 GitHub 故障会返回 503，客户端以为失败，任务其实早就建好了。
        # 这一步只是优化，并发下的唯一性仍然靠下面的 ON CONFLICT 兜底
        existing = await session.scalar(
            select(Task).where(
                Task.user_id == user.id,
                Task.idempotency_key == idempotency_key,
            )
        )
        # autobegin：上面的 SELECT 已经开启了事务。在 ls-remote 之前结束它，连接还回连接池，
        # 否则网络等待的几秒里一直占着连接（pg_stat_activity 里是 idle in transaction）。
        # 用 commit 不用 rollback：rollback 总会让 existing 过期（不受 expire_on_commit=False 影响），
        # 之后序列化响应时访问属性会触发懒加载，async 下直接报 MissingGreenlet
        await session.commit()
        if existing is not None:
            tag_task_on_current_span(existing.id, reused=True)
            response.status_code = status.HTTP_200_OK
            logger.info("Task reused before resolve: task_id=%s", existing.id)
            return existing

    # 限流的位置（S5-D3）：在查幂等 key 之后，重试一个已经建好的任务不该被挡；在 ls-remote 之前，
    # 要保护的正是这次最慢的网络调用。所以解析失败的提交也算一次。此时没有事务，等 Redis 不会占着数据库连接
    await limit_submit(user.id)

    llm = {}
    if data.llm_key_id is not None:
        # 只在自己的 key 里找：填别人的 id 和填不存在的一样，否则就能花别人的钱
        key = await session.scalar(select(LlmKey).where(LlmKey.id == data.llm_key_id, LlmKey.user_id == user.id))
        await session.commit()  # 和上面一样，ls-remote 之前结束事务
        if key is None:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail="LLM key not found")
        llm = {"llm_key_id": key.id, "llm_model": data.llm_model or key.model, "llm_fast_model": key.fast_model}
    elif settings.llm_key_required and data.executor_type in (ExecutorType.ROVE, ExecutorType.PI):
        # 现在就说，不要等排队、启动沙箱之后才失败
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail="LLM key required")

    commit_sha = None
    if data.repo_url is not None:
        try:
            commit_sha = await resolve_ref(data.repo_url, data.ref)
        except RefNotFound as e:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(e)) from None
        except GitUnavailable as e:
            logger.warning("git resolve unavailable: repo=%s err=%s", data.repo_url, e)
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="repository host unavailable, retry later",
                headers={"Retry-After": "5"},
            ) from None

    stmt = (
        pg_insert(Task)
        .values(
            title=data.title,
            prompt=data.prompt,
            executor_type=data.executor_type.value,
            test_command=data.test_command,
            repo_url=data.repo_url,
            ref=data.ref,
            commit_sha=commit_sha,
            user_id=user.id,
            idempotency_key=idempotency_key,
            # S5-D4：此刻的当前 span 是 FastAPI 自动埋点生成的 POST span。和任务一起写进同一条 INSERT，
            # 不能事后再 UPDATE：commit 之后任务就对 worker 可见，两步之间被认领会读到 NULL，断成两棵树
            trace_context=current_trace_context(),
            **llm,
        )
        .on_conflict_do_nothing(constraint="uq_tasks_user_idempotency_key")
        .returning(Task.id)
    )
    try:
        task_id = (await session.execute(stmt)).scalar_one_or_none()
    except IntegrityError as e:
        if "fk_tasks_llm_key_id" not in str(e.orig):
            raise
        # 等 ls-remote 的那几秒里，这把 key 被删了
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail="LLM key not found") from None
    if task_id is not None:
        # 第 1 轮（P0.5）：和任务在同一个事务里，任务一可见就有它
        await session.execute(
            pg_insert(TaskTurn).values(
                task_id=task_id,
                turn=1,
                prompt=data.prompt,
                test_command=data.test_command,
                llm_key_id=llm.get("llm_key_id"),
                llm_model=llm.get("llm_model"),
                first_attempt=1,
            )
        )
    await session.commit()

    if task_id is None:
        # 撞了：同 key 的任务已存在，或刚被并发请求创建（INSERT 已等到对方提交）。
        # READ COMMITTED 下这条 SELECT 是新语句、新快照，一定能看到赢家的行
        task = await session.scalar(
            select(Task).where(
                Task.user_id == user.id,
                Task.idempotency_key == idempotency_key,
            )
        )
        tag_task_on_current_span(task.id, reused=True)
        response.status_code = status.HTTP_200_OK
        logger.info("Task reused: task_id=%s idempotency_key=%s", task.id, idempotency_key)
        return task

    # Core 层 insert 不经过 identity map，这里查一次拿到完整的 ORM 对象（含 server_default 列）
    task = await session.get(Task, task_id)
    tag_task_on_current_span(task.id, reused=False)
    logger.info("Task created: task_id=%s title=%s", task.id, task.title)
    return task


@router.get("", response_model=TaskPage)
async def list_tasks(
    user: CurrentUser,
    session: AsyncSession = Depends(get_session),
    limit: Annotated[int, Query(ge=1, le=100, description="每页条数")] = 20,
    status_filter: Annotated[
        TaskStatus | None, Query(alias="status", description="按状态筛选")
    ] = None,
    before: Annotated[
        str | None, Query(description="上一页响应里的 next_cursor")
    ] = None,
    repo_url: Annotated[
        str | None, Query(max_length=2000, description="只看这个仓库的任务（精确匹配）")
    ] = None,
    no_repo: Annotated[
        bool, Query(description="只看没有关联仓库的任务")
    ] = False,
    archived: Annotated[
        bool, Query(description="false（默认）只看没归档的，true 只看归档的")
    ] = False,
):
    """游标分页查询任务列表。按 (created_at DESC, id DESC) 保证严格全序稳定。

    筛选条件只加在 WHERE 上，不影响游标：游标编码的是 (created_at, id) 位置，
    翻页时客户端必须带上同样的筛选参数，否则下一页是在另一个结果集里定位。
    """
    if repo_url is not None and no_repo:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="repo_url and no_repo are mutually exclusive",
        )

    stmt = select(Task).where(Task.user_id == user.id)
    stmt = stmt.where(Task.archived_at.is_not(None) if archived else Task.archived_at.is_(None))

    if status_filter is not None:
        stmt = stmt.where(Task.status == status_filter)
    if repo_url is not None:
        stmt = stmt.where(Task.repo_url == repo_url)
    if no_repo:
        # 要生成 IS NULL：SQL 里 repo_url = NULL 的结果是 NULL（不是 true），永远筛不出行
        stmt = stmt.where(Task.repo_url.is_(None))

    if before is not None:
        try:
            cursor_ts, cursor_id = decode_cursor(before)
        except InvalidCursor:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid cursor",
            ) from None
        # PG 行构造器比较：(created_at, id) < (cursor_ts, cursor_id)
        # 等价于 created_at < cursor_ts OR (created_at = cursor_ts AND id < cursor_id)
        stmt = stmt.where(
            tuple_(Task.created_at, Task.id) < tuple_(cursor_ts, cursor_id)
        )

    # 多取 1 条（limit + 1）探路：只为判断还有没有下一页，避免额外发起昂贵的 COUNT(*)
    stmt = stmt.order_by(Task.created_at.desc(), Task.id.desc()).limit(limit + 1)
    rows = list((await session.execute(stmt)).scalars().all())

    has_more = len(rows) > limit
    items = rows[:limit]
    next_cursor = (
        encode_cursor(items[-1].created_at, items[-1].id)
        if has_more and items
        else None
    )
    return TaskPage(items=items, next_cursor=next_cursor)


@router.get("/{task_id}", response_model=TaskRead)
async def get_task(
    task_id: uuid.UUID,
    user: CurrentUser,
    session: AsyncSession = Depends(get_session),
):
    """根据 ID 查询任务详情"""
    return await _get_owned_task(session, task_id, user)


@router.patch("/{task_id}", response_model=TaskRead)
async def update_task(
    task_id: uuid.UUID,
    data: TaskUpdate,
    user: CurrentUser,
    session: AsyncSession = Depends(get_session),
):
    """重命名会话标题。只改 title，不触碰状态机和工作区，任何状态（含运行中、已归档）都可以改。"""
    stmt = (
        update(Task)
        .where(Task.id == task_id, Task.user_id == user.id)
        .values(title=data.title)
        .returning(Task)
    )
    task = (await session.execute(stmt)).scalar_one_or_none()
    if task is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found")
    await session.commit()
    return task


@router.get("/{task_id}/usage", response_model=list[TaskUsageRead])
async def get_task_usage(
    task_id: uuid.UUID,
    user: CurrentUser,
    session: AsyncSession = Depends(get_session),
):
    """这个任务的 LLM 用量，每次执行、每个模型一行。没有用量时是空列表。"""
    await _get_owned_task(session, task_id, user)
    return await task_usage(session, task_id)


@router.post("/{task_id}/cancel", response_model=TaskRead)
async def cancel_task(
    task_id: uuid.UUID,
    response: Response,
    user: CurrentUser,
    session: AsyncSession = Depends(get_session),
):
    """取消任务接口。每一步都是条件 UPDATE，由 WHERE 一次性裁决，不"先查再改"。

    - pending → 直接改成 cancelled，返回 200（S1-D2）。没有资源要释放，API 自己就能写下"事实"。
      与 claim_conditional 争同一行锁，二者只有一个能成功。
    - running → 只写意图 cancel_requested=true，返回 202（S3-D2）。容器还在跑，只有执行它的 worker
      停完沙箱后才能写 cancelled。取消是请求、尽力而为：worker 看到标记之前 Rove 就跑完了，
      最终会是 succeeded（与 Temporal、Batch API 的语义一致）。
    - 已经 cancelled → 200，幂等：结果已经是调用方想要的，重试不该报错。
    - succeeded / failed / dead → 409。
    - 不存在，或者是别人的任务 → 404（S5-D2）。UPDATE 和下面的兜底查询都要带归属条件：
      只给 UPDATE 加，别人的任务虽然取消不了，兜底查询却会把它的状态和内容返回出去。

    pending 和 running 两个分支放在**同一条** UPDATE 里（S4-D2）。原来是两条：先 WHERE pending、再
    WHERE running。它默认状态只往前走（pending → running），所以两条之间被认领也能由第二条接住；
    回收器加了往回走的 running → pending 之后，任务在两条之间（或第二条等锁时）退回 pending，
    两条都是 0 行，可取消的任务被报 409，取消意图丢失、任务被重新执行（test_reaper.py ⑪）。
    合并后只有一条语句，WHERE 覆盖所有可取消的状态：等锁期间状态怎么变，PG 都按最新版本重新判断，
    SET 里的 CASE 也按最新版本计算，不存在"两条语句之间"的窗口。
    """
    status_type = Task.__table__.c.status.type
    is_pending = Task.status == TaskStatus.PENDING
    stmt = (
        update(Task)
        .where(
            Task.id == task_id,
            Task.user_id == user.id,
            # 白名单：以后状态机加了新状态，默认不可取消，而不是默认可取消。
            # running 带 cancel_requested=false：只有第一次请求会命中，事件只记一条；重复请求走兜底，同样返回 202
            (is_pending | ((Task.status == TaskStatus.RUNNING) & Task.cancel_requested.is_(False))),
        )
        .values(
            # CASE 里的 status 是这一行更新前的值（SET 的所有右侧都基于同一个旧版本计算，不会互相影响）
            status=case((is_pending, literal(TaskStatus.CANCELLED, type_=status_type)), else_=Task.status),
            # pending 分支保持原样（false）：直接取消不需要"请求"，标记只对 running 有意义
            cancel_requested=case((is_pending, Task.cancel_requested), else_=True),
        )
        .returning(Task)
    )
    task = (await session.execute(stmt)).scalar_one_or_none()

    # RETURNING 返回的是更新后的值：CANCELLED 说明原来是 pending，RUNNING 说明打上了取消标记
    if task is not None and task.status == TaskStatus.CANCELLED:
        await session.commit()
        # 这条路径不写事件，但状态到了终态：正在看这个任务的 SSE 要醒来查一次才能结束，否则要等兜底超时
        await notify_task(task.id)
        logger.info("Task cancelled: task_id=%s", task.id)
        return task

    if task is not None:
        # 和标记同一个事务：SSE 上能看到"取消请求已收到"。append_event 要锁任务行，这一行刚被上面的 UPDATE 锁住，不会多等
        await append_event(
            session,
            task_id,
            attempt=task.attempt,
            type="cancel_requested",
            message="收到取消请求，等待 worker 停止执行",
        )
        await session.commit()
        await notify_task(task_id)
        logger.info("Task cancel requested: task_id=%s attempt=%s", task_id, task.attempt)
        response.status_code = status.HTTP_202_ACCEPTED
        return task

    # 0 行：这次查询只用来给出准确的状态码（TOCTOU：它是"现在"的值，不据此再写任何东西）。
    # 这里不会读到 pending：UPDATE 没命中说明当时已是终态、或是 running 且已请求取消；
    # 后者只会被 worker 或回收器写成终态（回收器见到 cancel_requested 写 CANCELLED，不会放回 pending）
    await session.commit()
    existing = await _get_owned_task(session, task_id, user)
    if existing.status == TaskStatus.RUNNING and existing.cancel_requested:
        response.status_code = status.HTTP_202_ACCEPTED
        return existing
    if existing.status == TaskStatus.CANCELLED:
        return existing
    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail=f"Cannot cancel task in '{existing.status.value}' status",
    )

@router.get("/{task_id}/turns", response_model=list[TurnRead])
async def list_turns(
    task_id: uuid.UUID,
    user: CurrentUser,
    session: AsyncSession = Depends(get_session),
):
    """这个会话的每一轮，按轮次升序。"""
    await _get_owned_task(session, task_id, user)
    return (await session.scalars(select(TaskTurn).where(TaskTurn.task_id == task_id).order_by(TaskTurn.turn))).all()


@router.post("/{task_id}/turns", response_model=TaskRead, status_code=status.HTTP_201_CREATED)
async def create_turn(
    task_id: uuid.UUID,
    data: TurnCreate,
    response: Response,
    user: CurrentUser,
    session: AsyncSession = Depends(get_session),
    idempotency_key: Annotated[
        str | None,
        Header(min_length=1, max_length=255, description="客户端为每次追问生成，重试时复用"),
    ] = None,
):
    """追问（P0.5）：在已经结束的任务上开始新的一轮。返回更新后的任务，新建 201，幂等重试 200。

    只有终态（succeeded / failed / cancelled / dead）的任务能追问；正在排队或运行的返回 409：
    同一个会话同一时刻只跑一轮，运行中发的消息不排队（ROADMAP 里延后的项）。

    检查和修改要是一个原子操作，否则两个追问（用户连点两次发送）可能都看到"已结束"，各开一轮。
    这里用 SELECT ... FOR UPDATE 锁住任务行，再在 Python 里判断状态，然后改：
      - 行锁让第二个请求等第一个提交，READ COMMITTED 下它醒来读到的是最新版本（已经是 PENDING），拿到 409
      - 不用"一条条件 UPDATE"的原因：要把上一轮的终态抄进 task_turns，UPDATE 之后旧状态就没了；
        锁住之后先读出来再改，读到的值在提交前不会被别人改掉
    幂等：key 的检查放在拿到锁之后。两个带同一个 key 的重试，第二个等锁时第一个已经建好了那一轮，
    醒来查得到，返回 200；放在锁之前查，第二个会查不到、再撞上 PENDING 报 409，客户端以为没发出去。
    唯一约束 uq_task_turns_task_idempotency_key 兜底。

    状态机：终态 → PENDING 只有这一条路。终态"不可再变"原本是为了防僵尸 worker 复活任务，这里不会：
    僵尸的写都带"attempt = 它的 attempt AND status = RUNNING"，任务回到 PENDING 时条件不成立；
    重新认领后 attempt 又加 1，还是对不上。attempt 跨轮只增不减，所以上一轮的僵尸永远写不进新一轮。
    """
    task = await session.scalar(
        select(Task).where(Task.id == task_id, Task.user_id == user.id).with_for_update()
    )
    if task is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found")

    if idempotency_key is not None:
        existing = await session.scalar(
            select(TaskTurn.turn).where(TaskTurn.task_id == task_id, TaskTurn.idempotency_key == idempotency_key)
        )
        if existing is not None:
            await session.commit()
            response.status_code = status.HTTP_200_OK
            return task

    if task.status not in TERMINAL_STATUSES:
        await session.commit()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Task is '{task.status.value}': wait for the current turn to finish or cancel it",
        )
    if task.archived_at is not None:
        await session.commit()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Task is archived: unarchive it first")

    # 模型：不传沿用；传 key 就换 key（只在自己的 key 里找）；只传模型就在当前这把 key 上换模型
    llm_key_id, llm_model, llm_fast_model = task.llm_key_id, task.llm_model, task.llm_fast_model
    if data.llm_key_id is not None:
        key = await session.scalar(select(LlmKey).where(LlmKey.id == data.llm_key_id, LlmKey.user_id == user.id))
        if key is None:
            await session.commit()
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail="LLM key not found")
        llm_key_id, llm_model, llm_fast_model = key.id, data.llm_model or key.model, key.fast_model
    elif data.llm_model is not None:
        if task.llm_key_id is None:
            await session.commit()
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail="llm_model requires an LLM key")
        llm_model = data.llm_model
    test_command = data.test_command if "test_command" in data.model_fields_set else task.test_command

    # 上一轮的结局抄进它自己那一行：这之后 tasks 上的状态就是新一轮的了
    await session.execute(
        update(TaskTurn)
        .where(TaskTurn.task_id == task_id, TaskTurn.turn == task.turn)
        .values(status=task.status, finished_at=task.finished_at)
    )
    previous_attempt = task.attempt
    new_turn = task.turn + 1
    await session.execute(
        update(Task)
        .where(Task.id == task_id)
        .values(
            status=TaskStatus.PENDING,
            turn=new_turn,
            turn_start_attempt=previous_attempt,
            # 上一轮留下的痕迹清掉：取消标记只对那一轮有效；结束时间、认领者、租约属于上一轮
            cancel_requested=False,
            finished_at=None,
            started_at=None,
            worker_id=None,
            lease_expires_at=None,
            llm_key_id=llm_key_id,
            llm_model=llm_model,
            llm_fast_model=llm_fast_model,
            test_command=test_command,
        )
        .execution_options(synchronize_session=False)
    )
    session.add(
        TaskTurn(
            task_id=task_id,
            turn=new_turn,
            prompt=data.prompt,
            test_command=test_command,
            llm_key_id=llm_key_id,
            llm_model=llm_model,
            first_attempt=previous_attempt + 1,
            idempotency_key=idempotency_key,
        )
    )
    # 记在上一轮最后一个 attempt 名下（新一轮还没有 attempt）；SSE 上看得到"第 N 轮开始"
    await append_event(
        session,
        task_id,
        attempt=previous_attempt,
        type="turn_started",
        message=f"第 {new_turn} 轮：收到追问",
        payload={"turn": new_turn, "first_attempt": previous_attempt + 1},
    )
    try:
        await session.commit()
    except IntegrityError as e:
        await session.rollback()
        if "fk_task_turns_llm_key_id" in str(e.orig) or "fk_tasks_llm_key_id" in str(e.orig):
            # 上面查到 key 之后、提交之前，这把 key 被删了
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail="LLM key not found") from None
        if "uq_task_turns_task_idempotency_key" not in str(e.orig):
            raise
        # 带同一个 key 的并发请求已经被行锁排好了队，正常走不到这里；真走到了也按幂等处理
        response.status_code = status.HTTP_200_OK
        return await _get_owned_task(session, task_id, user)
    await notify_task(task_id)
    logger.info("Turn created: task_id=%s turn=%s", task_id, new_turn)
    await session.refresh(task)
    return task


async def _lock_finished_task(session: AsyncSession, task_id: uuid.UUID, user: User, action: str) -> Task:
    """锁住自己的、已经结束的任务。没结束的 409：正在跑的任务归档或删除，worker 还在往它的工作区和表里写。

    行锁和追问、worker 清理循环是同一把：归档 / 取消归档 / 删除和它们互相排队，不会交错。
    """
    task = await session.scalar(
        select(Task).where(Task.id == task_id, Task.user_id == user.id).with_for_update()
    )
    if task is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found")
    if task.status not in TERMINAL_STATUSES:
        await session.commit()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Task is '{task.status.value}': cancel it or wait for it to finish before {action}",
        )
    return task


@router.post("/{task_id}/archive", response_model=TaskRead)
async def archive_task(task_id: uuid.UUID, user: CurrentUser, session: AsyncSession = Depends(get_session)):
    """归档（P0.5）：列表默认不再显示，worker 的清理循环随后删掉它的工作区，产物和记录都留着。
    已经归档的再归档什么都不变（幂等，归档时间不刷新）。"""
    task = await _lock_finished_task(session, task_id, user, "archiving")
    if task.archived_at is None:
        task.archived_at = func.now()
    await session.commit()
    await session.refresh(task)
    return task


@router.post("/{task_id}/unarchive", response_model=TaskRead)
async def unarchive_task(task_id: uuid.UUID, user: CurrentUser, session: AsyncSession = Depends(get_session)):
    """取消归档。工作区可能已经被清理：之后追问时 worker 找不到它，会重新检出，模型会被告知之前的改动不在了。"""
    task = await _lock_finished_task(session, task_id, user, "unarchiving")
    task.archived_at = None
    await session.commit()
    await session.refresh(task)
    return task


@router.delete("/{task_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_task(task_id: uuid.UUID, user: CurrentUser, session: AsyncSession = Depends(get_session)):
    """删除（P0.5）。轮次、事件、检查点跟着删；用量记录留下（task_id 置空），花费统计不变。
    磁盘上的目录 api 删不了（它只读挂载 workspace_root），由 worker 的清理循环发现"任务不存在了"再删。"""
    task = await _lock_finished_task(session, task_id, user, "deleting")
    await session.delete(task)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/{task_id}/artifacts/{name}", response_class=FileResponse)
async def get_artifact(
    task_id: uuid.UUID,
    name: ArtifactName,
    user: CurrentUser,
    session: AsyncSession = Depends(get_session),
    turn: int | None = Query(None, ge=1, description="第几轮的产物；不传是最近一次 attempt 的"),
):
    """下载产物（S2-D4）。不传 turn：最近一次 attempt 的；传 turn：那一轮最后一个 attempt 的（P0.5）。

    patch 是到那一轮为止的全部改动，turn_patch 只有那一轮的改动。
    防路径穿越靠类型，不靠过滤：task_id 必须是 UUID，name 只能是白名单里的枚举值，turn 是正整数，
    其余输入 FastAPI 直接 422；真实文件名由 ARTIFACT_FILES 决定，用户输入从不参与路径拼接。
    产物是 worker 写在挂载范围外的文件，不是工作区里 Agent 留下的文件。
    """
    task = await _get_owned_task(session, task_id, user)
    attempt = task.attempt if turn is None else await _last_attempt_of_turn(session, task, turn)
    if attempt is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Artifact not found")
    path = artifact_path(settings.workspace_root, task.id, attempt, name)
    # 纵深防御：path 由已 resolve 的 workspace_root 拼成，本身就是规范路径；
    # resolve 后还不相等，说明链上某一段是符号链接，不跟
    if not path.is_file() or path.resolve() != path:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Artifact not found")
    # 内容来自 Agent：一律当纯文本，禁止浏览器猜类型，直接下载
    return FileResponse(
        path,
        media_type="text/plain; charset=utf-8",
        filename=ARTIFACT_FILES[name],
        headers={"X-Content-Type-Options": "nosniff"},
    )


async def _last_attempt_of_turn(session: AsyncSession, task: Task, turn: int) -> int | None:
    """第 turn 轮的最后一个 attempt；这一轮不存在或一次都没执行过（还在排队、排队时就取消了）返回 None。

    每轮的 first_attempt 是开始时的 attempt + 1，所以第 n 轮的最后一个 attempt = 第 n+1 轮的 first_attempt - 1；
    当前这一轮就是 tasks.attempt。算出来比这一轮的 first_attempt 还小，说明这一轮没被认领过，
    那个 attempt 是上一轮的，不能把上一轮的产物当成这一轮的给出去。
    """
    rows = dict((await session.execute(
        select(TaskTurn.turn, TaskTurn.first_attempt)
        .where(TaskTurn.task_id == task.id, TaskTurn.turn.in_((turn, turn + 1)))
    )).all())
    if turn not in rows:
        return None
    last = task.attempt if turn == task.turn else rows.get(turn + 1, 0) - 1
    return last if last >= rows[turn] else None
