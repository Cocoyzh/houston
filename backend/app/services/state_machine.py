"""任务状态机——所有状态流转的唯一裁判。

集中一张流转表的价值：合法路径一目了然，非法流转在业务层统一拒绝，
而不是散落在各个地方各写各的 if 判断。
"""
from typing import Any

from app.models.task import TaskStatus

# 集中流转表：{当前状态: 允许流转到的下一个状态集合}
TRANSITIONS: dict[TaskStatus, frozenset[TaskStatus]] = {
    TaskStatus.PENDING: frozenset({TaskStatus.RUNNING, TaskStatus.CANCELLED}),
    TaskStatus.RUNNING: frozenset({
        TaskStatus.SUCCEEDED,
        TaskStatus.FAILED,
        TaskStatus.CANCELLED,
        # 下面两条只有回收器（S4-D2）走：worker 失联、租约过期后，放回队列或熔断
        TaskStatus.PENDING,
        TaskStatus.DEAD,
    }),
    TaskStatus.SUCCEEDED: frozenset(),
    TaskStatus.FAILED: frozenset(),
    TaskStatus.CANCELLED: frozenset(),
    TaskStatus.DEAD: frozenset(),
}

# 终态集合：一旦进入，不可再变（防僵尸复活）
TERMINAL_STATUSES = frozenset({
    TaskStatus.SUCCEEDED,
    TaskStatus.FAILED,
    TaskStatus.CANCELLED,
    TaskStatus.DEAD,
})


class InvalidTransitionError(Exception):
    """非法状态流转异常"""

    def __init__(self, from_status: TaskStatus, to_status: TaskStatus) -> None:
        self.from_status = from_status
        self.to_status = to_status
        super().__init__(f"illegal transition: {from_status.value} -> {to_status.value}")


def can_transition(from_status: TaskStatus | Any, to_status: TaskStatus) -> bool:
    """检查是否允许从 from_status 变到 to_status"""
    allowed = TRANSITIONS.get(from_status, frozenset())
    return to_status in allowed


def assert_can_transition(from_status: TaskStatus, to_status: TaskStatus) -> None:
    """断言是否允许流转，若不允许则抛出 InvalidTransitionError"""
    if not can_transition(from_status, to_status):
        raise InvalidTransitionError(from_status, to_status)
