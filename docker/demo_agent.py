"""演示用的假 Rove：不调 LLM、不要 key、每次结果一样，但做的事是真的（S6-D1）。

真的写文件、真的在沙箱里跑测试、真的写检查点；只有"模型说的话"是写死的。
协议和真 Rove 一样：stdin 读 prompt，stdout 吐 JSONL，.rove/checkpoints/ 里放检查点，--resume 从检查点继续。
"""

import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

PAUSE = float(os.environ.get("DEMO_PAUSE", "1.5"))  # 每步停一下，日志才看得出是实时的

BUGGY = '''import re


def slugify(title: str) -> str:
    return re.sub(r"[^a-z0-9]", "-", title.lower())
'''
FIXED = BUGGY.replace('return re.sub(r"[^a-z0-9]", "-", title.lower())',
                      'return re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")')
TESTS = '''import unittest

from slugify import slugify


class SlugifyTest(unittest.TestCase):
    def test_words(self):
        self.assertEqual(slugify("Hello World"), "hello-world")

    def test_punctuation_is_collapsed(self):
        self.assertEqual(slugify("  Agents, in production!  "), "agents-in-production")


if __name__ == "__main__":
    unittest.main()
'''
RUN_TESTS = [sys.executable, "-m", "unittest", "-v"]

# 每步：(模型说的话, 工具名, 参数)
STEPS = [
    ("我先写一个 slugify 的初版。", "write_file", {"path": "slugify.py", "content": BUGGY}),
    ("再写测试，覆盖连续标点和首尾空格。", "write_file", {"path": "test_slugify.py", "content": TESTS}),
    ("跑一下测试。", "bash", {"command": "python -m unittest -v"}),
    ("有一个用例失败：连续的标点没有合并，首尾还多了横线。修正正则。", "write_file",
     {"path": "slugify.py", "content": FIXED}),
    ("重新跑测试。", "bash", {"command": "python -m unittest -v"}),
]


def emit(type_: str, **fields) -> None:
    print(json.dumps({"v": 1, "type": type_, "ts": time.time(), **fields}, ensure_ascii=False), flush=True)


def run_tool(name: str, args: dict) -> tuple[bool, str]:
    if name == "write_file":
        Path(args["path"]).write_text(args["content"])
        return False, f"wrote {args['path']} ({len(args['content'])} chars)"
    p = subprocess.run(RUN_TESTS, capture_output=True, text=True)
    return p.returncode != 0, p.stdout + p.stderr


def checkpoint(seq: int, step: int, messages: list) -> None:
    d = Path(".rove/checkpoints")
    d.mkdir(parents=True, exist_ok=True)
    data = json.dumps({"format": 1, "seq": seq, "step": step, "messages": messages}, ensure_ascii=False).encode()
    name = f"ckpt-{seq:06d}.json"
    (d / name).write_bytes(data)
    emit("checkpoint", seq=seq, step=step, file=f".rove/checkpoints/{name}",
         sha256=hashlib.sha256(data).hexdigest(), bytes=len(data))


def main() -> None:
    emit("run_started", model="demo")
    if "--resume" in sys.argv:
        resume = json.loads(Path(sys.argv[sys.argv.index("--resume") + 1]).read_text())
        cp = resume["checkpoint"]
        seq, messages = cp["seq"], cp["messages"]
        # 工作区没能沿用（换了机器）就从头做：前几步写的文件已经不在了
        first = 0 if resume["workspace_reset"] else cp["step"] + 1
        emit("resumed", seq=seq, step=cp["step"], messages=len(messages), workspace_reset=resume["workspace_reset"])
    else:
        seq, first, messages = 0, 0, [{"role": "user", "content": sys.stdin.read()}]

    for step in range(first, len(STEPS)):
        text, tool, args = STEPS[step]
        time.sleep(PAUSE)
        emit("assistant_text", text=text)
        emit("tool_call", call_id=f"c{step}", name=tool, args=args)
        is_error, output = run_tool(tool, args)
        time.sleep(PAUSE / 2)
        emit("tool_result", call_id=f"c{step}", name=tool, is_error=is_error,
             preview=output, truncated=False, original_bytes=len(output.encode()))
        messages = [*messages, {"role": "assistant", "content": text}, {"role": "user", "content": output}]
        seq += 1
        checkpoint(seq, step, messages)

    emit("assistant_text", text="两个测试都通过了。slugify 会合并连续的标点，并去掉首尾的横线。")
    emit("run_finished", reason="completed", exit_code=0, detail="")


main()
