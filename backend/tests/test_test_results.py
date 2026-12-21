"""P0.5 结构化测试结果：结论只看退出码，计数从 pytest 汇总行里认，只用于显示。"""

import pytest

from app.worker.test_results import parse_pytest_counts, summarize


@pytest.mark.parametrize("line, expected", [
    ("========== 1 failed, 2 passed in 0.12s ==========", {"failed": 1, "passed": 2}),
    ("3 passed, 1 skipped, 2 warnings in 1.50s", {"passed": 3, "skipped": 1, "warnings": 2}),
    ("=== 1 error, 1 warning in 62.10s (0:01:02) ===", {"errors": 1, "warnings": 1}),
    ("5 passed, 1 xfailed, 2 deselected in 3s", {"passed": 5, "xfailed": 1, "deselected": 2}),
])  # fmt: skip
def test_pytest_summary_lines(line, expected):
    assert parse_pytest_counts(f"collected 3 items\n\ntest_a.py ..F\n{line}\n") == expected


@pytest.mark.parametrize("output", [
    "Ran 3 tests in 0.001s\n\nOK\n",                          # unittest：不认
    "========= no tests ran in 0.01s =========\n",              # 一项计数都没有
    "3 apples, 2 passed in 0.1s\n",                             # 有一段不认识：不是汇总行
    "",
])  # fmt: skip
def test_unrecognized_output_gives_no_counts(output):
    assert parse_pytest_counts(output) is None


def test_last_summary_line_wins():
    out = "1 failed in 0.1s\n...\nrerun:\n2 passed in 0.2s\n"
    assert parse_pytest_counts(out) == {"passed": 2}


@pytest.mark.parametrize("code, outcome", [(0, "passed"), (1, "failed"), (2, "failed"), (127, "error"),
                                           (126, "error"), (125, "error"), (None, "timeout")])
def test_outcome_comes_from_exit_code(code, outcome):
    assert summarize("pytest", code, b"", "s", 1.234)["outcome"] == outcome


def test_printed_summary_cannot_flip_the_outcome():
    """Agent 写的测试可以打印任何东西：退出码 1 时印一行 "10 passed"，结论仍是 failed，计数照实显示它印的。"""
    r = summarize("pytest", 1, b"10 passed in 0.1s\n", "exited with code 1", 0.5)
    assert (r["outcome"], r["counts"], r["exit_code"], r["duration_s"]) == ("failed", {"passed": 10}, 1, 0.5)
