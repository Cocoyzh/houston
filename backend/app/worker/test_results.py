"""测试结果结构化（P0.5）：把一次测试运行整理成前端能直接显示的一小段 JSON。

结论只看退出码：输出是 Agent 写的代码打出来的，它想打什么就能打什么（比如退出码 1 却印一行 "10 passed"）。
计数是从输出里认出来的 pytest 汇总行，只用于显示，不参与判断成败；认不出来就是 null。
"""

import re
from typing import Any

# 125：docker 没把容器跑起来；126 / 127：sh 找不到或执行不了命令（比如环境里没装 pytest）。都是"没跑成"，不是"没通过"
NOT_RUN_CODES = frozenset({125, 126, 127})
# pytest 汇总行里会出现的词，复数和单数统一成一个键
_COUNT_KEYS = {
    "passed": "passed", "failed": "failed", "error": "errors", "errors": "errors", "skipped": "skipped",
    "xfailed": "xfailed", "xpassed": "xpassed", "deselected": "deselected", "warning": "warnings", "warnings": "warnings",
}  # fmt: skip
# "==== 1 failed, 2 passed, 1 warning in 0.12s ====" / -q 时的 "1 failed, 2 passed in 0.12s" / "in 62.1s (0:01:02)"
_SUMMARY = re.compile(r"(?P<parts>.+?) in \d+(?:\.\d+)?s(?: \(\d+:\d\d:\d\d\))?")
_PART = re.compile(r"(\d{1,9}) ([a-z]+)")
TAIL_LINES = 30  # 汇总行在最后几行；只看结尾，不在可能很长的输出里全文找


def parse_pytest_counts(output: str) -> dict[str, int] | None:
    for line in reversed(output.splitlines()[-TAIL_LINES:]):
        m = _SUMMARY.fullmatch(line.strip().strip("=").strip())
        if m is None:
            continue
        counts: dict[str, int] = {}
        for part in m["parts"].split(", "):
            pm = _PART.fullmatch(part)
            if pm is None or pm[2] not in _COUNT_KEYS:
                break  # 有一段不认识：不是 pytest 的汇总行，看上一行
            key = _COUNT_KEYS[pm[2]]
            counts[key] = counts.get(key, 0) + int(pm[1])
        else:
            return counts
    return None


def summarize(command: str, returncode: int | None, output: bytes, status: str, duration_s: float) -> dict[str, Any]:
    """returncode 为 None 表示超时被终止。"""
    if returncode is None:
        outcome = "timeout"
    elif returncode == 0:
        outcome = "passed"
    elif returncode in NOT_RUN_CODES:
        outcome = "error"
    else:
        outcome = "failed"
    return {
        "command": command,
        "outcome": outcome,
        "exit_code": returncode,
        "status": status,
        "duration_s": round(duration_s, 2),
        "counts": parse_pytest_counts(output.decode(errors="replace")),
    }
