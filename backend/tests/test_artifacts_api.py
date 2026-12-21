"""S2-D4 产物 API：白名单防路径穿越、响应头防 XSS、不跟随符号链接。

攻击用例就是实验 4 那一组：../、绝对路径、URL 编码、过滤绕过、名字合法但文件是符号链接。
"""
import os
import uuid
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.task import Task, TaskStatus
from app.models.user import User
from app.services.artifacts import ArtifactName, artifact_path

PATCH = "--- a/README.md\n+++ b/README.md\n+<script>alert(document.cookie)</script>\n"


@pytest.fixture
def root(tmp_path, monkeypatch) -> Path:
    monkeypatch.setattr(settings, "workspace_root", tmp_path)
    (tmp_path / "worker.env").write_text("DATABASE_URL=postgresql://S3CRET\n")
    return tmp_path


async def make_task(db: AsyncSession, attempt: int = 1) -> Task:
    await db.merge(User(id=settings.dev_user_id, username="dev"))  # 同一个测试里可能建多个任务
    await db.flush()  # 两表之间没有 relationship，ORM 不知道要先插 users
    task = Task(user_id=settings.dev_user_id, title="t", prompt="p", status=TaskStatus.SUCCEEDED, attempt=attempt)
    db.add(task)
    await db.commit()
    return task


def put(root: Path, task: Task, name: ArtifactName, content: str, attempt: int | None = None) -> Path:
    p = artifact_path(root, task.id, task.attempt if attempt is None else attempt, name)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content)
    return p


async def test_download_patch_as_plain_text(client: AsyncClient, db_session, root):
    task = await make_task(db_session)
    put(root, task, ArtifactName.PATCH, PATCH)
    r = await client.get(f"/tasks/{task.id}/artifacts/patch")
    assert r.status_code == 200
    assert r.text == PATCH
    assert r.headers["content-type"] == "text/plain; charset=utf-8"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["content-disposition"].startswith("attachment")


async def test_serves_latest_attempt_only(client: AsyncClient, db_session, root):
    task = await make_task(db_session, attempt=2)
    put(root, task, ArtifactName.PATCH, "old attempt\n", attempt=1)
    r = await client.get(f"/tasks/{task.id}/artifacts/patch")
    assert r.status_code == 404
    put(root, task, ArtifactName.PATCH, "attempt 2\n")
    assert (await client.get(f"/tasks/{task.id}/artifacts/patch")).text == "attempt 2\n"


@pytest.mark.parametrize("name", [
    "../../worker.env",
    "..%2F..%2Fworker.env",
    "%2e%2e%2f%2e%2e%2fworker.env",
    "....//....//worker.env",
    "/etc/passwd",
    "patch.diff",       # 真实文件名也不行：用户只能选 key
    "PATCH",
    "stderr",
])  # fmt: skip
async def test_name_whitelist_blocks_traversal(client: AsyncClient, db_session, root, name):
    task = await make_task(db_session)
    put(root, task, ArtifactName.PATCH, PATCH)
    r = await client.get(f"/tasks/{task.id}/artifacts/{name}")
    assert r.status_code in (404, 422), r.status_code
    assert "S3CRET" not in r.text


@pytest.mark.parametrize("task_id", ["..", "..%2F..", "not-a-uuid"])
async def test_task_id_must_be_uuid(client: AsyncClient, root, task_id):
    r = await client.get(f"/tasks/{task_id}/artifacts/patch")
    assert r.status_code in (404, 422)
    assert "S3CRET" not in r.text


async def test_unknown_task_and_missing_artifact(client: AsyncClient, db_session, root):
    assert (await client.get(f"/tasks/{uuid.uuid4()}/artifacts/patch")).status_code == 404
    task = await make_task(db_session)
    put(root, task, ArtifactName.PATCH, PATCH)
    r = await client.get(f"/tasks/{task.id}/artifacts/test_output")
    assert r.status_code == 404 and r.json()["detail"] == "Artifact not found"
    never_ran = await make_task(db_session, attempt=0)
    assert (await client.get(f"/tasks/{never_ran.id}/artifacts/patch")).status_code == 404


async def test_symlinked_artifact_not_followed(client: AsyncClient, db_session, root):
    task = await make_task(db_session)
    p = put(root, task, ArtifactName.TEST_OUTPUT, "")
    p.unlink()
    os.symlink(root / "worker.env", p)  # 名字合法，文件却是链接：只看名字的检查拦不住
    r = await client.get(f"/tasks/{task.id}/artifacts/test_output")
    assert r.status_code == 404
    assert "S3CRET" not in r.text
