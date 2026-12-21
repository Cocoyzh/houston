"""产物的磁盘布局（S2-D4），API 与 worker 共用。

    workspace_root/<task_id>/
      <attempt>/              工作区：唯一挂进容器的目录，Agent 可以随便改（包括它自己的 .git）
      <attempt>.stderr.log    Rove 的 stderr（S2-D2）
      <attempt>.git/          worker 私有的基线仓库（bare），Rove 启动前拍下
      <attempt>.artifacts/    worker 生成的产物

      turn-<n>.git/           第 n 轮开始时的基线（P0.5）：这一轮的 turn_patch 相对它算

除工作区外都在挂载范围外：Agent 看不到，也就无法伪造或替换成符号链接。

工作区里的 .houston-env/（P0.5）：Agent 装的依赖（venv），跟着工作区跨轮保留；不算 Agent 的改动，不进 patch。
"""

import uuid
from enum import Enum
from pathlib import Path


ENV_DIR = ".houston-env"  # 相对工作区根
VENV_DIR = f"{ENV_DIR}/venv"


class ArtifactName(str, Enum):
    PATCH = "patch"            # 相对原始仓库代码：到这一轮为止的全部改动
    TURN_PATCH = "turn_patch"  # 相对这一轮开始时：只有这一轮的改动
    TEST_OUTPUT = "test_output"
    TEST_RESULT = "test_result"  # 测试结果的结构化摘要（P0.5），见 app.worker.test_results


# 白名单：用户输入只用来选 key，真实文件名由服务端决定，从不参与路径拼接
ARTIFACT_FILES = {
    ArtifactName.PATCH: "patch.diff",
    ArtifactName.TURN_PATCH: "turn_patch.diff",
    ArtifactName.TEST_OUTPUT: "test_output.txt",
    ArtifactName.TEST_RESULT: "test_result.json",
}


def workspace_dir(workspace_root: Path, task_id: uuid.UUID, attempt: int) -> Path:
    task_id = uuid.UUID(str(task_id))  # 只接受真正的 UUID：它是路径的一段
    if not isinstance(attempt, int) or attempt < 0:
        raise ValueError(f"非法的 attempt：{attempt!r}")
    return Path(workspace_root).resolve() / str(task_id) / str(attempt)


def baseline_dir(workspace: Path) -> Path:
    return workspace.with_name(f"{workspace.name}.git")


def artifacts_dir(workspace: Path) -> Path:
    return workspace.with_name(f"{workspace.name}.artifacts")


def artifact_path(workspace_root: Path, task_id: uuid.UUID, attempt: int, name: ArtifactName) -> Path:
    return artifacts_dir(workspace_dir(workspace_root, task_id, attempt)) / ARTIFACT_FILES[name]


def turn_baseline_dir(workspace: Path, turn: int) -> Path:
    """workspace 是任意一个 attempt 的工作区，结果在它的任务目录下（和 attempt 无关：一轮可能跨好几个 attempt）。"""
    if not isinstance(turn, int) or turn < 1:
        raise ValueError(f"非法的 turn：{turn!r}")
    return workspace.parent / f"turn-{turn}.git"
