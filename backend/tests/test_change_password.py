"""P0.5 改密码：要当前密码；改完之前签发的 JWT 全部作废，当前请求换发新的；API Key 不能用来改。"""

from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app.models.user import User
from tests.test_auth import PASSWORD, create_key, fast_bcrypt, jwt_headers, login, sign  # noqa: F401 fast_bcrypt 是 autouse fixture

NEW = "brand-new-pw-123"


async def _token_issued_ago(anon_client, headers, seconds: int) -> dict[str, str]:
    """和 headers 同一个用户、签发时间在 seconds 秒前的 JWT（模拟"改密码之前就被偷走的那份"）。"""
    me = (await anon_client.get("/auth/me", headers=headers)).json()
    now = datetime.now(UTC)
    return sign({"sub": me["id"], "iat": now - timedelta(seconds=seconds), "exp": now + timedelta(hours=1)})


async def test_change_password_revokes_older_tokens(anon_client, db_session):
    h = await jwt_headers(anon_client)
    stolen = await _token_issued_ago(anon_client, h, 5)
    assert (await anon_client.get("/tasks", headers=stolen)).status_code == 200

    r = await anon_client.post("/auth/password", headers=h, json={"current_password": PASSWORD, "new_password": NEW})
    assert r.status_code == 200, r.text
    fresh = {"Authorization": f"Bearer {r.json()['access_token']}"}
    assert "set-cookie" in r.headers                                           # 浏览器拿到新 Cookie，不用重新登录
    anon_client.cookies.clear()

    assert (await anon_client.get("/tasks", headers=stolen)).status_code == 401  # 改之前签发的：作废
    assert (await anon_client.get("/tasks", headers=fresh)).status_code == 200   # 刚换发的：同一秒内也有效
    assert (await login(anon_client, password=PASSWORD)).status_code == 401
    assert (await login(anon_client, password=NEW)).status_code == 200
    changed = await db_session.scalar(select(User.password_changed_at).where(User.username == "alice"))
    assert changed is not None and changed.microsecond == 0


async def test_wrong_current_password_changes_nothing(anon_client, db_session):
    h = await jwt_headers(anon_client)
    r = await anon_client.post("/auth/password", headers=h, json={"current_password": "nope-nope", "new_password": NEW})
    assert r.status_code == 403                                                 # 不是 401：前端会把 401 当成登录过期
    assert (await anon_client.get("/tasks", headers=h)).status_code == 200
    assert (await login(anon_client, password=PASSWORD)).status_code == 200
    assert await db_session.scalar(select(User.password_changed_at).where(User.username == "alice")) is None


async def test_api_key_cannot_change_password(anon_client):
    h = await jwt_headers(anon_client)
    key = await create_key(anon_client, h)
    r = await anon_client.post("/auth/password", headers={"X-API-Key": key["key"]},
                               json={"current_password": PASSWORD, "new_password": NEW})
    assert r.status_code == 401
    assert (await login(anon_client, password=PASSWORD)).status_code == 200


async def test_api_keys_survive_password_change(anon_client):
    h = await jwt_headers(anon_client)
    key = await create_key(anon_client, h)
    await anon_client.post("/auth/password", headers=h, json={"current_password": PASSWORD, "new_password": NEW})
    assert (await anon_client.get("/tasks", headers={"X-API-Key": key["key"]})).status_code == 200


async def test_new_password_rules(anon_client):
    h = await jwt_headers(anon_client)
    for bad in ("short", "x" * 73):
        r = await anon_client.post("/auth/password", headers=h, json={"current_password": PASSWORD, "new_password": bad})
        assert r.status_code == 422, bad
