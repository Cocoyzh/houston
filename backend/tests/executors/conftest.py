import pytest


@pytest.fixture(autouse=True)
def clean_db() -> None:
    """覆盖根 conftest 的 autouse clean_db：executor 测试不碰数据库，不需要先起 PG。"""
