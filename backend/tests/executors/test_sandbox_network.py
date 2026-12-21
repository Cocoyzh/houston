"""P0-3：沙箱网络。需要调模型的运行只能连到 LLM 代理，别的地方一律不通；其余运行完全断网。

每个"不通"都配了对照：同一个目标从别处能连上，证明不通是网络隔离造成的，不是目标本来就没在听。

需要 docker（Colima），和 test_docker_sandbox.py 共用镜像和工作区夹具。
假代理是一个跑 http.server 的容器，接在默认网络上（和真代理一样能上外网）。
"""

import asyncio
import json
import subprocess
import uuid

import pytest

from app.worker.failures import FailureKind, classify_exception
from app.worker.sandbox import DockerSandbox, SandboxNetworkError, _parse_docker_time
from tests.executors.test_docker_sandbox import (  # noqa: F401 夹具要导入到本模块才能用
    PREFIX,
    _docker_ok,
    docker,
    test_image,
    ws_root,
)

pytestmark = pytest.mark.skipif(not _docker_ok(), reason="docker 不可用（先 colima start）")

HOST_PORT = 39187  # 宿主机（Colima 的 VM）上监听的端口
DOCKER0 = "172.17.0.1"  # 默认 bridge 网络里宿主机的地址

# 在沙箱里跑的探针：把能连上什么、看得到什么打印成一行 JSON
PROBE = r"""
import json, os, socket, sys, urllib.request
def tcp(host, port):
    try:
        socket.create_connection((host, port), timeout=3).close(); return True
    except OSError:
        return False
def dns(name):
    try:
        socket.getaddrinfo(name, 80); return True
    except OSError:
        return False
def http(url):
    try:
        return urllib.request.urlopen(url, timeout=3).status
    except Exception as e:
        return repr(e)
import ipaddress
from concurrent.futures import ThreadPoolExecutor
other = sys.argv[1]
# 本子网里除了自己和代理以外的每个地址：普通 internal 网络里宿主机就在网关地址上（实验见 P0-3）
subnet_hits = None  # 断网的沙箱没有子网可扫
if "eth0" in os.listdir("/sys/class/net"):
    me = socket.gethostbyname(socket.gethostname())
    proxy_ip = socket.gethostbyname("proxy")
    net = ipaddress.ip_interface(me + "/28").network
    peers = [str(a) for a in net.hosts() if str(a) not in (me, proxy_ip)]
    with ThreadPoolExecutor(len(peers)) as pool:
        subnet_hits = [a for a, ok in zip(peers, pool.map(lambda a: tcp(a, %d), peers)) if ok]
v6 = [l.split()[-1] for l in open("/proc/net/if_inet6")] if os.path.exists("/proc/net/if_inet6") else []
print(json.dumps({
    "ifaces": sorted(os.listdir("/sys/class/net")),
    "proxy": http("http://proxy:8000/"),
    "dns_example": dns("example.com"),
    "ext_ip": tcp("1.1.1.1", 80),
    "host": tcp("%s", %d),
    "subnet_hits": subnet_hits,
    "other_sandbox": tcp(other, 8000) if other else None,
    "ipv6_ifaces": [i for i in v6 if i != "lo"],
}))
""" % (HOST_PORT, DOCKER0, HOST_PORT)


def _run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, text=True)


@pytest.fixture(scope="module")
def fake_proxy(test_image):
    name = f"{PREFIX}-proxy-{uuid.uuid4().hex[:8]}"
    r = docker("run", "-d", "--name", name, "--entrypoint", "python", test_image,
               "-m", "http.server", "8000", "--bind", "0.0.0.0")
    assert r.returncode == 0, r.stderr
    yield name
    docker("rm", "-f", name)


@pytest.fixture(scope="module")
def host_listener():
    """在宿主机网络里监听一个端口：沙箱如果能借网关访问宿主机，就能连上它。"""
    name = f"{PREFIX}-hostlisten-{uuid.uuid4().hex[:8]}"
    r = docker("run", "-d", "--name", name, "--network", "host", "alpine:3.22",
               "sh", "-c", f"while true; do echo hi | nc -l -p {HOST_PORT}; done")
    assert r.returncode == 0, r.stderr
    yield name
    docker("rm", "-f", name)


def _box(ws_root, image, proxy):
    return DockerSandbox(image, workspace_root=ws_root, prefix=PREFIX, proxy_container=proxy)


def _prepare(box, ws_root, *, egress, attempt=1):
    task_id = uuid.uuid4()
    ws = ws_root / str(task_id) / str(attempt)
    ws.mkdir(parents=True)
    return task_id, box.prepare(task_id, attempt, ws, egress=egress)


async def _start(run, argv):
    proc = await run.start(argv, env={}, secret_keys=(), stderr=asyncio.subprocess.DEVNULL)
    assert proc.stdin is not None
    proc.stdin.close()
    return proc


async def _probe(run, other_ip: str = "") -> dict:
    proc = await _start(run, ["python", "-c", PROBE, other_ip])
    try:
        out = await asyncio.wait_for(proc.stdout.read(), 60)
        await proc.wait()
    finally:
        await run.stop(proc, 1)
    return json.loads(out)


def _networks(task_id) -> list[str]:
    return docker("network", "ls", "-q", "--filter", f"label={PREFIX}.task_id={task_id}").stdout.split()


async def _container_ip(name: str) -> str:
    """docker run 是异步起来的：start 返回时容器可能还没建好。"""
    for _ in range(50):
        ip = docker("container", "inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}",
                    name).stdout.strip()
        if ip:
            return ip
        await asyncio.sleep(0.2)
    raise AssertionError(f"没拿到 {name} 的 IP")


async def _wait_listening(ip: str, port: int, via: str) -> None:
    """等另一个沙箱里的 http.server 起来，从代理容器里探（代理和它在同一个网络里）。"""
    for _ in range(50):
        if docker("exec", via, "python", "-c",
                  f"import socket; socket.create_connection(('{ip}', {port}), timeout=1)").returncode == 0:
            return
        await asyncio.sleep(0.2)
    raise AssertionError(f"{ip}:{port} 没起来")


# ---------- 核心：只通代理 ----------


async def test_egress_run_reaches_only_the_proxy(ws_root, test_image, fake_proxy, host_listener):
    box = _box(ws_root, test_image, fake_proxy)

    # 另一个任务的沙箱，在里面开一个服务
    task_b, run_b = _prepare(box, ws_root, egress=True)
    proc_b = await _start(run_b, ["python", "-m", "http.server", "8000", "--bind", "0.0.0.0"])
    try:
        ip_b = await _container_ip(run_b.name)
        await _wait_listening(ip_b, 8000, fake_proxy)  # 对照：沙箱 B 的服务是活的

        task_a, run_a = _prepare(box, ws_root, egress=True)
        p = await _probe(run_a, ip_b)
    finally:
        await run_b.stop(proc_b, 1)

    assert p["proxy"] == 200, f"连不上代理：{p['proxy']}"
    assert p["ifaces"] == ["eth0", "lo"], p["ifaces"]
    assert not p["dns_example"], "沙箱里能解析外部域名"
    assert not p["ext_ip"], "沙箱能直接连外网 IP"
    assert not p["host"], "沙箱能连到宿主机上的服务"
    assert p["subnet_hits"] == [], f"沙箱能借本网络的网关连到宿主机：{p['subnet_hits']}"
    assert not p["other_sandbox"], "沙箱能连到另一个任务的沙箱"
    assert p["ipv6_ifaces"] == [], f"有 IPv6 地址：{p['ipv6_ifaces']}"

    # 对照：这些目标本身是能连上的
    assert _run("docker", "exec", fake_proxy, "python", "-c",
                "import socket; socket.create_connection(('1.1.1.1', 80), timeout=3)").returncode == 0, \
        "对照失败：代理容器也连不上外网（这台机器离线？）"
    r = _run("docker", "run", "--rm", "alpine:3.22", "nc", "-w", "3", DOCKER0, str(HOST_PORT))
    assert "hi" in r.stdout, f"对照失败：默认网络的容器也连不上宿主机监听的端口：{r.stderr}"

    # 用完就删
    assert _networks(task_a) == [] and _networks(task_b) == [], "运行结束后网络没删"
    members = docker("container", "inspect", "-f", "{{len .NetworkSettings.Networks}}", fake_proxy).stdout.strip()
    assert members == "1", f"代理还挂在已经删掉的网络上：{members} 个网络"


async def test_no_egress_means_loopback_only(ws_root, test_image, fake_proxy):
    """跑测试命令、没选 key 的 Rove：完全断网，连代理都看不到。"""
    task_id, run = _prepare(_box(ws_root, test_image, fake_proxy), ws_root, egress=False)
    p = await _probe(run)
    assert p["ifaces"] == ["lo"], p["ifaces"]
    assert p["proxy"] != 200
    assert _networks(task_id) == [], "不需要网络的运行也建了网络"


def test_egress_without_proxy_configured_stays_offline(ws_root):
    """没配代理时要了 egress 也不放行：fail closed。"""
    box = DockerSandbox("img", workspace_root=ws_root, prefix=PREFIX)
    task_id = uuid.uuid4()
    run = box.prepare(task_id, 1, ws_root / str(task_id) / "1", egress=True)
    args = run.docker_args(["rove"], {}, ())
    assert args[args.index("--network") + 1] == "none"


# ---------- 失败和清理 ----------


async def test_missing_proxy_container_fails_and_cleans_up(ws_root, test_image):
    box = _box(ws_root, test_image, f"{PREFIX}-no-such-proxy")
    task_id, run = _prepare(box, ws_root, egress=True)
    with pytest.raises(SandboxNetworkError):
        await _start(run, ["true"])
    assert _networks(task_id) == [], "建网络失败后留下了网络"
    assert classify_exception(SandboxNetworkError("x")).kind == FailureKind.SANDBOX


async def test_redispatch_removes_older_attempt_networks(ws_root, test_image, fake_proxy):
    box = _box(ws_root, test_image, fake_proxy)
    task_id = uuid.uuid4()
    for attempt in (1, 2):
        await box._create_network(f"{PREFIX}-{task_id}-{attempt}", task_id, attempt)
    try:
        assert await box.stop_previous_attempts(task_id, 2)
        left = docker("network", "ls", "--format", "{{.Name}}",
                      "--filter", f"label={PREFIX}.task_id={task_id}").stdout.split()
        assert left == [f"{PREFIX}-{task_id}-2"], f"只该删更早的 attempt：{left}"
    finally:
        await box._remove_network(f"{PREFIX}-{task_id}-2")


async def test_sweep_removes_only_old_empty_networks(ws_root, test_image, fake_proxy):
    box = _box(ws_root, test_image, fake_proxy)
    empty_task = uuid.uuid4()
    await box._create_network(f"{PREFIX}-{empty_task}-1", empty_task, 1)
    busy_task, busy_run = _prepare(box, ws_root, egress=True)
    proc = await _start(busy_run, ["sleep", "30"])
    try:
        # 刚建的不删：别的 worker 可能刚建好、容器还没起来
        await box.sweep_networks(min_age=3600)
        assert _networks(empty_task), "刚建的网络被删了"
        # 够老了：空的删掉，上面还有沙箱的留着
        await box.sweep_networks(min_age=0)
        assert _networks(empty_task) == [], "残留的空网络没删"
        assert _networks(busy_task), "正在用的网络被删了"
    finally:
        await busy_run.stop(proc, 1)
        await box._remove_network(f"{PREFIX}-{empty_task}-1")


async def test_networks_get_distinct_subnets_from_the_pool(ws_root, test_image, fake_proxy):
    box = _box(ws_root, test_image, fake_proxy)
    task_id = uuid.uuid4()
    names = [f"{PREFIX}-{task_id}-{a}" for a in (1, 2, 3)]
    try:
        for a, n in enumerate(names, 1):
            await box._create_network(n, task_id, a)
        subnets = [docker("network", "inspect", "-f", "{{range .IPAM.Config}}{{.Subnet}}{{end}}", n).stdout.strip()
                   for n in names]
        assert len(set(subnets)) == 3, subnets
        assert all(s.startswith("10.213.") and s.endswith("/28") for s in subnets), subnets
    finally:
        for n in names:
            await box._remove_network(n)


def test_parse_docker_time():
    t = _parse_docker_time("2026-12-21T08:30:01.123456789Z")
    assert t is not None and t.microsecond == 123456 and t.utcoffset().total_seconds() == 0
    assert _parse_docker_time("2026-12-21T16:30:01+08:00").hour == 16
    assert _parse_docker_time("garbage") is None
