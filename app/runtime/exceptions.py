"""运行控制层的异常与停止原因。

依赖方向：单向。本模块不 import `app.agent`，`app.agent` 反过来从本模块取
`AgentLoopError`——Phase 4 在 `Agent.run()` 里用 controller 时不会成环。

Phase 3 之前 `AgentLoopError` 定义在 `app/agent/agent.py`，
本模块为了继承它在顶层反向 import 了 agent，一旦 agent 再 import controller
就会变成"半初始化模块"的 ImportError。这里把它搬过来，环就断在源头。

`app/agent/agent.py` 里保留了同名 re-export，
所以 `from app.agent.agent import AgentLoopError` 和 `app.agent.AgentLoopError`
都照旧可用，既有测试一行都不用改。
"""

from __future__ import annotations

from enum import Enum
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # 只用于类型标注，避免 runtime.controller ↔ runtime.exceptions 相互 import
    from app.runtime.controller import RunSummary


class AgentLoopError(RuntimeError):
    """循环层面的结构性失败：输入为空、步数耗尽、模型没有给出任何内容。"""


class StopReason(str, Enum):
    """主动停止的三种原因。

    写死成封闭枚举，是因为这个值会被写进 JSONL、被 CLI 直接打印、
    以后还会被统计工具按值分组。一个手滑的 "tool_budget" 混进去，
    下游就得处理一个从没见过的分支。
    """

    STEP_BUDGET_EXHAUSTED = "step_budget_exhausted"
    TOOL_BUDGET_EXHAUSTED = "tool_budget_exhausted"
    TIMEOUT = "timeout"


_DEFAULT_MESSAGES = {
    StopReason.STEP_BUDGET_EXHAUSTED: "步数预算耗尽，已停止",
    StopReason.TOOL_BUDGET_EXHAUSTED: "工具调用预算耗尽，已停止",
    StopReason.TIMEOUT: "运行超时，已停止",
}


class AgentStopError(AgentLoopError):
    """预算或策略主动停止。

    为什么不叫 Error 之外的名字：它必须能被 `except AgentLoopError` 捕获，
    否则 Phase 4 一接入，既有测试里的 `pytest.raises(AgentLoopError)`
    和 CLI 的异常处理全部要跟着改。

    携带两样东西：
    - reason：封闭枚举，说明停在哪条边界上；
    - summary：停止瞬间的运行快照（步数、工具次数、耗时），给 CLI 和测试用。
      它不是"可续跑的检查点"，只是一份对账数据。
    """

    def __init__(
        self,
        reason: StopReason | str,
        summary: "RunSummary | None" = None,
        message: str | None = None,
    ) -> None:
        # 允许传字面量：调用方从别处拿到 "timeout" 这种字符串时不必自己转枚举
        self.reason = StopReason(reason)
        self.summary = summary
        super().__init__(message or _DEFAULT_MESSAGES[self.reason])

    @property
    def reason_value(self) -> str:
        """写事件、打日志时用的字面量。"""
        return self.reason.value

    def __str__(self) -> str:
        return str(self.args[0]) if self.args else ""

    def to_dict(self) -> dict[str, Any]:
        """给日志和测试断言用的扁平结构，不带 summary 明细。"""
        payload: dict[str, Any] = {"reason": self.reason.value, "message": str(self)}
        if self.summary is not None:
            payload["summary"] = self.summary.to_dict()
        return payload
