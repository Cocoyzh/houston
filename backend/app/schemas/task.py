import re
import uuid
from datetime import datetime
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models.task import ExecutorType, TaskStatus
from app.schemas.llm import ModelName


class TaskCreate(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    prompt: str = Field(min_length=1)
    executor_type: ExecutorType = ExecutorType.MOCK
    test_command: str | None = Field(default=None, min_length=1, max_length=2000)
    # 仓库来源（S2-D5）。客户端只给 URL 和分支，不给 SHA：SHA 由服务端 ls-remote 解析后写入 commit_sha
    repo_url: str | None = Field(default=None, max_length=2000)
    # 分支或 tag；省略时取远端默认分支（HEAD）
    ref: str | None = Field(default=None, min_length=1, max_length=255)

    # LLM（P0）：用自己的哪把 key。llm_model 不填就用那把 key 的默认模型
    llm_key_id: uuid.UUID | None = None
    llm_model: ModelName | None = None

    @field_validator("repo_url")
    @classmethod
    def _check_repo_url(cls, v: str | None) -> str | None:
        if v is None:
            return v
        # 先按原始字符串检查，再交给 urlsplit：urlsplit 会悄悄删掉换行和制表符，
        # 而这个原始值之后要原样传给 git，两边解析结果不一致就会绕过校验
        # （"https:\n//host" 在 Python 看来是 https，git 却把它当成 ssh）
        if _URL_FORBIDDEN.search(v):
            raise ValueError("repo_url must not contain whitespace or control characters")
        # 只允许 https：file:// 能读宿主机任意仓库，ssh:// 和 git:// 会用到宿主机的密钥或明文协议
        if not v.startswith("https://"):
            raise ValueError("repo_url must be an https URL")
        # 空的 ? 和 # 解析出来是空字符串，按真值判断会漏掉，所以直接查分隔符
        if "?" in v or "#" in v:
            raise ValueError("repo_url must not contain query or fragment")
        parts = urlsplit(v)
        # 凭证不能放在 URL 里：会被写进 .git/config、出现在 git 的 argv（ps 可见）和日志里
        if "@" in parts.netloc:
            raise ValueError("repo_url must not contain credentials")
        if not parts.hostname or not _HOST_PATTERN.fullmatch(parts.hostname):
            raise ValueError("repo_url has an invalid host")
        try:
            parts.port  # 端口不是数字或超出 0–65535 时，访问这个属性会抛 ValueError
        except ValueError:
            raise ValueError("repo_url has an invalid port") from None
        return v

    @field_validator("ref")
    @classmethod
    def _check_ref(cls, v: str | None) -> str | None:
        if v is None:
            return v
        # 会作为参数传给 git：以 - 开头会被当成选项（如 --upload-pack=...），必须拒绝
        if v.startswith("-") or not _REF_PATTERN.fullmatch(v):
            raise ValueError("invalid ref")
        # 字符白名单之外，还要满足 git check-ref-format 的结构规则（只实现白名单字符下会碰到的那几条）：
        # 不能有空段（开头、结尾或连续的 /），段不能以 . 开头、不能以 .lock 结尾，整体不能以 . 结尾，不能含 ..
        segments = v.split("/")
        if (
            ".." in v
            or v.endswith(".")
            or any(not s or s.startswith(".") or s.endswith(".lock") for s in segments)
        ):
            raise ValueError("invalid ref")
        return v

    @model_validator(mode="after")
    def _ref_requires_repo(self) -> "TaskCreate":
        if self.ref is not None and self.repo_url is None:
            raise ValueError("ref requires repo_url")
        if self.llm_model is not None and self.llm_key_id is None:
            raise ValueError("llm_model requires llm_key_id")
        return self


_REF_PATTERN = re.compile(r"[A-Za-z0-9._/-]+")
# 空白和 ASCII 控制字符（含 NUL、换行、制表符、DEL）
_URL_FORBIDDEN = re.compile(r"[\x00-\x20\x7f]")
# 只接受 ASCII 主机名或 IPv4；IDN 和 IPv6 字面量暂不支持
_HOST_PATTERN = re.compile(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?")


class TaskUpdate(BaseModel):
    title: str = Field(min_length=1, max_length=200)

    @field_validator("title", mode="before")
    @classmethod
    def _strip_title(cls, v: object) -> object:
        return v.strip() if isinstance(v, str) else v


class TaskRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    title: str
    prompt: str
    executor_type: ExecutorType
    test_command: str | None = None
    repo_url: str | None = None
    ref: str | None = None
    commit_sha: str | None = None
    llm_key_id: uuid.UUID | None = None
    llm_model: str | None = None
    status: TaskStatus
    # status=running 且 cancel_requested=true：取消请求已收到，worker 还没停下来（对外相当于 cancelling）
    cancel_requested: bool = False
    attempt: int
    turn: int = 1  # 多轮对话（P0.5）：当前是第几轮
    archived_at: datetime | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    created_at: datetime
    updated_at: datetime
    trace_url: str | None = None  # 这个任务的 Jaeger 页面；没启用追踪时是 null

class TurnCreate(BaseModel):
    """追问（P0.5）：在已经结束的任务上接着说一句，开始新的一轮。

    仓库和 commit 不能换：工作区就是基于它们建的。模型和测试命令可以换，不传就沿用上一轮：
    - 传 llm_key_id：换一把 key，llm_model 不传就用那把 key 的默认模型
    - 只传 llm_model：同一把 key 换个模型
    - test_command 传 null 表示这一轮不跑测试；不传这个字段表示沿用
    """

    prompt: str = Field(min_length=1)
    llm_key_id: uuid.UUID | None = None
    llm_model: ModelName | None = None
    test_command: str | None = Field(default=None, min_length=1, max_length=2000)


class TurnRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    turn: int
    prompt: str
    test_command: str | None = None
    llm_key_id: uuid.UUID | None = None
    llm_model: str | None = None
    # 这一轮的 attempt 范围是 [first_attempt, 下一轮的 first_attempt)；事件按 attempt 归到某一轮
    first_attempt: int
    # 已经结束的轮才有；当前这一轮看任务本身的 status / finished_at
    status: TaskStatus | None = None
    finished_at: datetime | None = None
    created_at: datetime


class TaskPage(BaseModel):
    items: list[TaskRead]
    # None 表示已经到达最后一页，没有更多数据了
    next_cursor: str | None = None


class RepoSummary(BaseModel):
    """GET /repos 的一行：把 repo_url 当作项目。repo_url 为 None 表示"未关联仓库"的任务。"""

    repo_url: str | None
    task_count: int
    last_task_at: datetime
    # 这个仓库最近一个任务用的分支和测试命令（P0.5）：新建任务时默认填上
    last_ref: str | None = None
    last_test_command: str | None = None
