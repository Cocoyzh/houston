"""成功的健康检查不记日志；失败的、以及别的请求照常记。"""

import logging

import pytest

from app.core.logging import HealthProbeFilter


@pytest.mark.parametrize(
    ("path", "status", "kept"),
    [("/health", 200, False), ("/health", 503, True), ("/tasks", 200, True)],
)
def test_uvicorn_access_filter(path, status, kept):
    record = logging.LogRecord(
        "uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:1", "GET", path, "1.1", status), None,
    )  # fmt: skip
    assert HealthProbeFilter().filter(record) is kept


def test_filter_keeps_records_of_unknown_shape():
    assert HealthProbeFilter().filter(logging.LogRecord("uvicorn.access", logging.INFO, "", 0, "hi", None, None))


async def test_middleware_skips_only_healthy_probe(client, caplog):
    caplog.set_level(logging.INFO, logger="app.middleware")
    await client.get("/health")
    await client.get("/no-such-path")
    lines = [r.getMessage() for r in caplog.records if r.name == "app.middleware"]
    assert len(lines) == 1 and lines[0].startswith("GET /no-such-path -> 404")
