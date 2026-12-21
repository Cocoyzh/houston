"""P0 第 1 步：用户的 LLM key 可以存多把，加密保存，只进不出，别人看不到也挪不走。"""

import asyncio
import uuid

import pytest
from pydantic import ValidationError
from sqlalchemy import func, select, text

from app.core import secretbox
from app.core.config import Settings, settings
from app.models.llm_key import LlmKey
from tests.test_auth import create_key, fast_bcrypt, jwt_headers  # noqa: F401 fast_bcrypt 是 autouse fixture

KEY = "sk-test-0123456789-abcdefWXYZ"
KEY2 = "sk-work-0123456789-abcdefABCD"
BODY = {"name": "个人", "provider": "deepseek", "model": "deepseek-flash", "api_key": KEY}
EDIT = {"name": "个人", "model": "deepseek-v4-pro"}


async def add(c, h, **change) -> dict:
    r = await c.post("/llm/keys", headers=h, json=BODY | change)
    assert r.status_code == 201, r.text
    return r.json()


def opened(row: LlmKey) -> str:
    return secretbox.decrypt(row.key_ciphertext, row.user_id, row.id, row.provider)


async def rows(session) -> dict[str, LlmKey]:
    session.expire_all()
    return {r.name: r for r in await session.scalars(select(LlmKey))}


async def test_key_is_stored_encrypted_and_never_returned(anon_client, db_session, caplog):
    caplog.set_level("DEBUG")
    h = await jwt_headers(anon_client)
    assert (await anon_client.get("/llm/keys", headers=h)).json() == []
    created = await add(anon_client, h)
    listed = await anon_client.get("/llm/keys", headers=h)
    put = await anon_client.put(f"/llm/keys/{created['id']}", headers=h, json=EDIT | {"api_key": KEY})
    assert listed.json() == [created] and created["key_hint"] == "WXYZ" and put.status_code == 200
    assert KEY not in str(created) + listed.text + put.text + caplog.text

    # 整行转成文本也搜不到明文；bytea 会显示成十六进制，所以十六进制也要查
    row = await db_session.scalar(text("SELECT llm_keys::text FROM llm_keys"))
    assert KEY not in row and KEY.encode().hex() not in row
    assert opened((await rows(db_session))["个人"]) == KEY


async def test_several_keys_for_the_same_provider(anon_client, db_session):
    h = await jwt_headers(anon_client)
    await add(anon_client, h)
    await add(anon_client, h, name="公司", api_key=KEY2)
    await add(anon_client, h, name="Claude", provider="anthropic", model="claude-opus-5-5")
    assert [k["name"] for k in (await anon_client.get("/llm/keys", headers=h)).json()] == ["个人", "公司", "Claude"]
    saved = await rows(db_session)
    assert (opened(saved["个人"]), opened(saved["公司"])) == (KEY, KEY2)


def test_ciphertext_cannot_be_moved_or_modified():
    """能写数据库但没有主密钥的人：把密文挪到别的用户、别的 key，改厂商，改内容，都解不开。"""
    alice, bob, personal, work = (uuid.uuid4() for _ in range(4))
    blob = secretbox.encrypt(KEY, alice, personal, "deepseek")
    assert secretbox.decrypt(blob, alice, personal, "deepseek") == KEY
    for args in [
        (blob, bob, personal, "deepseek"),
        (blob, alice, work, "deepseek"),
        (blob, alice, personal, "anthropic"),
        (blob[:-1] + bytes([blob[-1] ^ 1]), alice, personal, "deepseek"),
        (blob[:15], alice, personal, "deepseek"),
        (b"\x02" + blob[1:], alice, personal, "deepseek"),
        (b"", alice, personal, "deepseek"),
    ]:
        with pytest.raises(secretbox.SecretBoxError):
            secretbox.decrypt(*args)


def test_same_key_encrypts_differently_each_time():
    ids = uuid.uuid4(), uuid.uuid4()
    assert len({secretbox.encrypt(KEY, *ids, "deepseek") for _ in range(20)}) == 20


async def test_others_key_looks_nonexistent_and_is_untouched(anon_client, db_session):
    a, b = await jwt_headers(anon_client, "alice"), await jwt_headers(anon_client, "bob")
    key_id = (await add(anon_client, a))["id"]
    assert (await anon_client.get("/llm/keys", headers=b)).json() == []
    for target in (key_id, uuid.uuid4()):
        for json in (EDIT, EDIT | {"api_key": KEY2}):
            assert (await anon_client.put(f"/llm/keys/{target}", headers=b, json=json)).status_code == 404
        assert (await anon_client.delete(f"/llm/keys/{target}", headers=b)).status_code == 404
    row = (await rows(db_session))["个人"]
    assert row.model == "deepseek-flash" and opened(row) == KEY
    await add(anon_client, b)  # 名字只在自己名下要求唯一


async def test_update_keeps_or_replaces_the_key(anon_client, db_session):
    h = await jwt_headers(anon_client)
    url = f"/llm/keys/{(await add(anon_client, h))['id']}"
    r = await anon_client.put(url, headers=h, json=EDIT | {"fast_model": "deepseek-flash"})
    assert (r.json()["model"], r.json()["fast_model"], r.json()["key_hint"]) == ("deepseek-v4-pro", "deepseek-flash", "WXYZ")
    assert opened((await rows(db_session))["个人"]) == KEY
    r = await anon_client.put(url, headers=h, json=EDIT | {"api_key": KEY2})
    assert (r.json()["fast_model"], r.json()["key_hint"]) == (None, "ABCD")
    assert opened((await rows(db_session))["个人"]) == KEY2


async def test_provider_cannot_be_changed(anon_client):
    h = await jwt_headers(anon_client)
    url = f"/llm/keys/{(await add(anon_client, h))['id']}"
    assert (await anon_client.put(url, headers=h, json=EDIT | {"provider": "anthropic"})).status_code == 422


async def test_duplicate_name_is_409_even_when_concurrent(anon_client, db_session):
    h = await jwt_headers(anon_client)
    rs = await asyncio.gather(*(anon_client.post("/llm/keys", headers=h, json=BODY) for _ in range(8)))
    assert sorted(r.status_code for r in rs) == [201] + [409] * 7
    other = (await add(anon_client, h, name="公司"))["id"]
    assert (await anon_client.put(f"/llm/keys/{other}", headers=h, json=EDIT)).status_code == 409
    assert set(await rows(db_session)) == {"个人", "公司"}


async def test_delete_removes_only_that_row(anon_client, db_session):
    h = await jwt_headers(anon_client)
    key_id = (await add(anon_client, h))["id"]
    await add(anon_client, h, name="公司")
    assert (await anon_client.delete(f"/llm/keys/{key_id}", headers=h)).status_code == 204
    assert (await anon_client.delete(f"/llm/keys/{key_id}", headers=h)).status_code == 404
    assert set(await rows(db_session)) == {"公司"}


async def test_platform_api_key_cannot_touch_llm_keys(anon_client):
    h = await jwt_headers(anon_client)
    one = f"keys/{(await add(anon_client, h))['id']}"
    x = {"X-API-Key": (await create_key(anon_client, h))["key"]}
    assert (await anon_client.get("/tasks", headers=x)).status_code == 200  # 这把 Key 本身有效
    for method, path in [("GET", "providers"), ("GET", "keys"), ("POST", "keys"), ("PUT", one), ("DELETE", one)]:
        assert (await anon_client.request(method, f"/llm/{path}", headers=x, json=BODY)).status_code == 401


@pytest.mark.parametrize("change", [
    {"provider": "http://postgres:5432"}, {"provider": "openai"},
    {"name": "  "}, {"name": "a\nb"}, {"name": "a\x00"}, {"name": "x" * 33},
    {"model": ""}, {"model": "a b"}, {"model": "x\ny"}, {"model": "x" * 101}, {"fast_model": "a\x00"},
    {"api_key": None}, {"api_key": "short"}, {"api_key": "sk-0123456789\r\nX-Evil: 1"},
    {"api_key": "钥" * 20}, {"api_key": "k" * 513},
])  # fmt: skip
async def test_rejects_bad_input(anon_client, change):
    h = await jwt_headers(anon_client)
    assert (await anon_client.post("/llm/keys", headers=h, json=BODY | change)).status_code == 422


async def test_key_whitespace_is_trimmed(anon_client, db_session):
    await add(anon_client, await jwt_headers(anon_client), api_key=f"  {KEY}\n")
    assert opened((await rows(db_session))["个人"]) == KEY


async def test_missing_master_key_is_503_not_plaintext(anon_client, db_session, monkeypatch):
    h = await jwt_headers(anon_client)
    key_id = (await add(anon_client, h))["id"]
    monkeypatch.setattr(settings, "llm_key_secret", None)
    assert (await anon_client.post("/llm/keys", headers=h, json=BODY | {"name": "公司"})).status_code == 503
    assert (await anon_client.put(f"/llm/keys/{key_id}", headers=h, json=EDIT | {"api_key": KEY2})).status_code == 503
    assert await db_session.scalar(select(func.count()).select_from(LlmKey)) == 1


@pytest.mark.parametrize("bad", ["", "00" * 16, "zz" * 32, "00" * 33])
def test_malformed_master_key_fails_at_startup_without_leaking(monkeypatch, bad):
    monkeypatch.setenv("LLM_KEY_SECRET", bad)
    monkeypatch.setenv("JWT_SECRET", "too-short-jwt")
    with pytest.raises(ValidationError) as e:
        Settings()
    assert "llm_key_secret" in str(e.value)
    assert not bad or bad not in str(e.value)
    assert "too-short-jwt" not in str(e.value)


async def test_providers_do_not_expose_urls(anon_client):
    r = await anon_client.get("/llm/providers", headers=await jwt_headers(anon_client))
    assert {p["id"] for p in r.json()} >= {"anthropic", "deepseek"}
    assert all(set(p) == {"id", "name", "models"} for p in r.json())
