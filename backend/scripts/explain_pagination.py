"""S1-D6 分页执行计划对比：OFFSET vs 游标，在不同页深下各跑一次 EXPLAIN (ANALYZE, BUFFERS)。

用法：
    uv run python scripts/explain_pagination.py                       # 5 万行，页深 1/50/500/2000
    uv run python scripts/explain_pagination.py --pages 1 10 100 1000  # 自定义页深
    uv run python scripts/explain_pagination.py --show-plan 2000       # 额外打印该页深两条查询的完整文本计划
    uv run python scripts/explain_pagination.py --skip-seed            # 不重建表和数据，直接复测（改了 models 的索引后不要加）
    uv run python scripts/explain_pagination.py --drop-index ix_tasks_user_id_created_at_id  # 复现加索引之前

设计要点：
1. 只跑在测试库上：drop_all + create_all 按当前 models 建表，所以 models 里加的索引会自动生效；
   每次都重新灌数据，random.seed 固定，前后两次实验的数据完全一样；
2. SQL 与 GET /tasks 的查询形状一致（WHERE user_id、ORDER BY created_at DESC, id DESC、LIMIT 21）。
   参数直接内联成字面量：值都是脚本自己生成的，不存在注入；也避开 prepared statement 的 generic plan 干扰；
3. 游标取"上一页最后一条"：OFFSET 版第 p 页跳过 (p-1)*20 行，游标就是第 (p-1)*20 行（从 1 数）的 (created_at, id)；
4. 每条查询跑两遍取第二遍，排除冷缓存；Buffers 看 shared hit/read，比毫秒数更稳定。
"""

import argparse
import asyncio
import json
import os
import random
import sys
from pathlib import Path

DEFAULT_DB_URL = "postgresql+asyncpg://agentrunner:agentrunner@localhost:54329/agentrunner_test"

# 必须在导入 app 之前设置：app.db.session 在导入时就用 settings.database_url 建好了 engine
_db_url = os.environ.get("EXPLAIN_DB_URL", DEFAULT_DB_URL)
os.environ["DATABASE_URL"] = _db_url

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import text  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402

import app.models  # noqa: E402,F401 确保所有表注册到 Base.metadata
from app.core.config import settings  # noqa: E402
from app.db.base import Base  # noqa: E402
from app.db.session import engine  # noqa: E402
from scripts.seed import seed  # noqa: E402

PAGE_SIZE = 20

BASE_SQL = """
SELECT * FROM tasks
WHERE user_id = '{uid}'{cursor}
ORDER BY created_at DESC, id DESC
LIMIT {limit}{offset}
"""


def offset_sql(page: int) -> str:
    return BASE_SQL.format(
        uid=settings.dev_user_id, cursor="", limit=PAGE_SIZE + 1, offset=f" OFFSET {(page - 1) * PAGE_SIZE}"
    )


def cursor_sql(ts, cid) -> str:
    cond = "" if ts is None else f"\n  AND (created_at, id) < ('{ts.isoformat()}'::timestamptz, '{cid}'::uuid)"
    return BASE_SQL.format(uid=settings.dev_user_id, cursor=cond, limit=PAGE_SIZE + 1, offset="")


async def rebuild(n: int, drop_index: str | None) -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
        if drop_index:
            await conn.exec_driver_sql(f'DROP INDEX "{drop_index}"')
    random.seed(42)
    await seed(n)
    async with engine.begin() as conn:
        await conn.exec_driver_sql("ANALYZE tasks")


async def cursor_for(page: int):
    """第 page 页的游标 = 上一页最后一条；第 1 页没有游标。"""
    if page == 1:
        return None, None
    async with engine.connect() as conn:
        row = (
            await conn.execute(
                text(
                    "SELECT created_at, id FROM tasks WHERE user_id = :uid "
                    "ORDER BY created_at DESC, id DESC OFFSET :k LIMIT 1"
                ),
                {"uid": settings.dev_user_id, "k": (page - 1) * PAGE_SIZE - 1},
            )
        ).one()
    return row.created_at, row.id


def leaves(node: dict):
    children = node.get("Plans", [])
    if not children:
        yield node
    for c in children:
        yield from leaves(c)


async def explain(sql: str, fmt: str = "JSON"):
    async with engine.connect() as conn:
        q = text(f"EXPLAIN (ANALYZE, BUFFERS, FORMAT {fmt}) {sql}")
        await conn.execute(q)  # 第一遍：预热缓存
        result = await conn.execute(q)
        if fmt == "TEXT":
            return "\n".join(r[0] for r in result)
        raw = result.scalar_one()  # asyncpg 会把 json 列自动解码成 list，其他驱动可能给 str
        return (json.loads(raw) if isinstance(raw, str) else raw)[0]


def summarize(plan: dict) -> dict:
    root = plan["Plan"]
    scan = next(leaves(root))  # 本实验的计划只有一条链，取最底层的扫描节点
    cond = "Index Cond" if "(created_at, id)" in scan.get("Index Cond", "") else (
        "Filter" if "created_at" in scan.get("Filter", "") else "-"
    )
    return {
        "ms": plan["Execution Time"],
        "node": scan["Node Type"],
        "scanned": scan["Actual Rows"] + scan.get("Rows Removed by Filter", 0),
        "hit": root.get("Shared Hit Blocks", 0),
        "read": root.get("Shared Read Blocks", 0),
        "cursor_cond": cond,
    }


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("-n", type=int, default=50000, help="灌入的任务数")
    parser.add_argument("--pages", type=int, nargs="+", default=[1, 50, 500, 2000])
    parser.add_argument("--show-plan", type=int, help="打印该页深两条查询的完整文本计划")
    parser.add_argument("--skip-seed", action="store_true")
    parser.add_argument("--drop-index", help="建表后删掉这个索引再灌数据，用来复现修复前的计划")
    args = parser.parse_args()

    db_name = make_url(_db_url).database or ""
    if not db_name.endswith("_test"):
        sys.exit(f"拒绝运行：脚本会 drop_all，只允许测试库。当前库名 {db_name!r}")

    max_page = args.n // PAGE_SIZE
    if any(p < 1 or p > max_page for p in args.pages):
        sys.exit(f"页深必须在 1..{max_page} 之间（n={args.n}, 每页 {PAGE_SIZE}）")

    if not args.skip_seed:
        await rebuild(args.n, args.drop_index)

    async with engine.connect() as conn:
        idx = (await conn.execute(text("SELECT indexdef FROM pg_indexes WHERE tablename = 'tasks'"))).scalars().all()
    print("tasks 上的索引：")
    for d in idx:
        print(f"  {d}")
    print()

    header = "| 页深 | OFFSET ms | OFFSET 扫描节点 | 扫描行数 | buffers hit/read | 游标 ms | 游标扫描节点 | 扫描行数 | buffers hit/read | 游标条件位置 |"
    print(header)
    print("|" + "---|" * (header.count("|") - 1))
    for page in args.pages:
        ts, cid = await cursor_for(page)
        o = summarize(await explain(offset_sql(page)))
        c = summarize(await explain(cursor_sql(ts, cid)))
        print(
            f"| {page} | {o['ms']:.2f} | {o['node']} | {o['scanned']} | {o['hit']}/{o['read']} "
            f"| {c['ms']:.2f} | {c['node']} | {c['scanned']} | {c['hit']}/{c['read']} | {c['cursor_cond']} |"
        )

    if args.show_plan:
        ts, cid = await cursor_for(args.show_plan)
        for name, sql in (("OFFSET", offset_sql(args.show_plan)), ("游标", cursor_sql(ts, cid))):
            print(f"\n===== 页深 {args.show_plan} · {name} =====\n{sql.strip()}\n")
            print(await explain(sql, fmt="TEXT"))

    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
