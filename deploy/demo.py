"""演示脚本，由 demo.sh 放进 api 容器里执行。只用标准库。任何一步不符合预期就以非零退出，CI 也用它验收。"""

import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.request

BASE = "http://web/api"
PUBLIC_URL = os.environ["PUBLIC_URL"]
CRASH = bool(os.environ.get("CRASH"))
TIMEOUT = 180


def call(method: str, path: str, body: dict | None = None, token: str | None = None, cookie: str | None = None):
    req = urllib.request.Request(BASE + path, method=method, data=json.dumps(body).encode() if body else None)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    if cookie:
        req.add_header("Cookie", cookie)
    try:
        return urllib.request.urlopen(req, timeout=30)
    except urllib.error.HTTPError as e:
        return e


def check(ok: bool, what: str) -> None:
    print(f"   {'✅' if ok else '❌'} {what}")
    if not ok:
        sys.exit(1)


def signup(name: str) -> tuple[str, str, str]:
    """注册并登录，返回 (密码, JWT, Cookie)。"""
    password = secrets.token_urlsafe(12)
    check(call("POST", "/auth/register", {"username": name, "password": password}).status == 201, f"注册 {name}")
    r = call("POST", "/auth/login", {"username": name, "password": password})
    check(r.status == 200, f"登录 {name}")
    return password, json.load(r)["access_token"], r.headers["Set-Cookie"].split(";")[0]


def follow(task_id: str, cookie: str):
    """像浏览器一样只带 Cookie 读 SSE，读到服务端结束为止。每条事件附上收到的时刻。"""
    with call("GET", f"/tasks/{task_id}/events", cookie=cookie) as r:
        check(r.status == 200, "只带 Cookie 就能打开事件流（浏览器的 EventSource 不能带请求头）")
        for raw in r:
            line = raw.decode().rstrip("\n")
            if line.startswith("data: "):
                yield time.monotonic(), json.loads(line[6:])


suffix = secrets.token_hex(3)
print("== 1. 两个用户注册、登录")
alice, bob = f"alice-{suffix}", f"bob-{suffix}"
password, token, cookie = signup(alice)
_, bob_token, _ = signup(bob)
check(call("GET", "/tasks").status == 401, "不登录访问任务列表 → 401")

print("== 2. alice 提交任务")
r = call("POST", "/tasks", {
    "title": "实现 slugify",
    "prompt": "写一个 slugify 函数，把标题变成 URL 里能用的形式，并写测试。",
    "executor_type": "rove",
    "test_command": "python -m unittest -v",
}, token)
check(r.status == 201, "POST /tasks → 201")
task_id = json.load(r)["id"]
print(f"   浏览器打开：{PUBLIC_URL}/tasks/{task_id}")
print(f"   用户名 {alice}  密码 {password}")
for path in ("", "/events"):
    check(call("GET", f"/tasks/{task_id}{path}", token=bob_token).status == 404, f"bob 访问 alice 的任务{path} → 404")

print("== 3. 实时日志")
started, arrivals, checkpoints, killed, attempts = time.monotonic(), [], 0, False, set()
for at, e in follow(task_id, cookie):
    arrivals.append(at)
    attempts.add(e["attempt"])
    print(f"   {at - started:5.1f}s  [第 {e['attempt']} 次执行] {e['type']:<14} {(e['message'] or '').splitlines()[0][:70]}")
    checkpoints += e["type"] == "checkpoint"
    if CRASH and not killed and checkpoints == 2:
        killed = True
        print(f"CRASH_NOW {task_id}")
    if at - started > TIMEOUT:
        break
# 代理把响应攒成一批再发的话，事件会在最后一刻同时到达
check(arrivals[-1] - arrivals[0] > 3, "事件是陆续到达的，没有被代理攒成一批")

print("== 4. 结果")
task = json.load(call("GET", f"/tasks/{task_id}", token=token))
check(task["status"] == "succeeded", f"任务状态 {task['status']}，执行了 {task['attempt']} 次")
if CRASH:
    check(task["attempt"] == 2, "第 1 次执行被强杀，第 2 次完成")
patch = call("GET", f"/tasks/{task_id}/artifacts/patch", token=token).read().decode()
check("+def slugify" in patch and "test_slugify.py" in patch, f"产物 patch，{len(patch)} 字节")
output = call("GET", f"/tasks/{task_id}/artifacts/test_output", token=token).read().decode()
check("Ran 2 tests" in output and "OK" in output, "产物 test_output：平台在新沙箱里重跑测试，2 个通过")
check(call("GET", f"/tasks/{task_id}/artifacts/patch", token=bob_token).status == 404, "bob 下载 alice 的产物 → 404")
print("\n演示完成。")
