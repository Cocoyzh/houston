"""S2-D5：TaskCreate 的 repo_url / ref 输入校验。

这两个值之后会原样作为参数传给 git，所以校验要以 git 的解析为准，而不是以 Python 的解析为准。
"""
import shutil
import subprocess

import pytest
from pydantic import ValidationError

from app.schemas.task import TaskCreate

BASE = {"title": "t", "prompt": "p"}
REPO = "https://github.com/octocat/hello-world.git"


def make(**kw) -> TaskCreate:
    return TaskCreate(**BASE, **kw)


@pytest.mark.parametrize(
    "url",
    [
        REPO,
        "https://github.com/octocat/hello-world",
        "https://git.example.com:8443/team/repo.git",
        "https://127.0.0.1/repo.git",
    ],
)
def test_repo_url_accepted(url):
    assert make(repo_url=url).repo_url == url


@pytest.mark.parametrize(
    "url",
    [
        # 协议
        "http://github.com/a/b",
        "ssh://git@github.com/a/b",
        "git://github.com/a/b",
        "file:///etc",
        "HTTPS://github.com/a/b",
        "git@github.com:a/b.git",
        # Python 与 git 解析不一致：urlsplit 删掉换行后是 https，git 当成 ssh
        "https:\n//example.com/r.git",
        "https://example.com/r.git\n",
        "https://exa\tmple.com/r.git",
        "https://example.com/r\x00.git",
        "https://exa mple.com/r.git",
        # 凭证
        "https://tok@github.com/a/b",
        "https://user:pass@github.com/a/b",
        "https://@github.com/a/b",
        # query / fragment，包括空的分隔符
        "https://example.com/r.git?x=1",
        "https://example.com/r.git?",
        "https://example.com/r.git#",
        "https://example.com/r.git#frag",
        # 主机和端口
        "https:///a/b",
        "https://example.com:abc/r.git",
        "https://example.com:65536/r.git",
        "https://-example.com/r.git",
        "https://[::1]/r.git",
    ],
)
def test_repo_url_rejected(url):
    with pytest.raises(ValidationError):
        make(repo_url=url)


VALID_REFS = ["main", "release/1.2", "feature/foo-bar_baz", "v1.0.0", "a.b"]
INVALID_REFS = [
    "-main",
    "--upload-pack=touch /tmp/pwned",
    "a..b",
    "/main",
    "main/",
    "foo//bar",
    "foo/.bar",
    ".hidden",
    "foo.lock",
    "foo/bar.lock",
    "main.",
    "ma in",
    "main~1",
    "main^",
    "a:b",
    "a@{1}",
]


@pytest.mark.parametrize("ref", VALID_REFS)
def test_ref_accepted(ref):
    assert make(repo_url=REPO, ref=ref).ref == ref


@pytest.mark.parametrize("ref", INVALID_REFS)
def test_ref_rejected(ref):
    with pytest.raises(ValidationError):
        make(repo_url=REPO, ref=ref)


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
@pytest.mark.parametrize("ref", VALID_REFS + INVALID_REFS)
def test_ref_accepted_only_if_git_accepts(ref):
    """我们放行的 ref，git 自己也必须认为合法（我们可以比 git 更严，不能更松）。"""
    try:
        make(repo_url=REPO, ref=ref)
    except ValidationError:
        return
    result = subprocess.run(
        ["git", "check-ref-format", f"refs/heads/{ref}"], capture_output=True
    )
    assert result.returncode == 0, f"schema accepted {ref!r} but git rejects it"


def test_ref_requires_repo_url():
    with pytest.raises(ValidationError):
        make(ref="main")


def test_no_repo_is_fine():
    t = make()
    assert t.repo_url is None and t.ref is None
