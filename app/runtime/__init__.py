"""FilePilot 运行时层：事件模型、轨迹持久化与运行控制。

Phase 1 事件模型与 JSONL 记录器、Phase 2 接入 Agent、
Phase 3 运行控制（预算 / 停止语义），目前 Agent 尚未接入 controller。

依赖方向是单向的：本包不 import `app.agent`。
`AgentLoopError` 之所以放在这里，正是为了让 `app.agent` 能反过来引用它
而不会形成循环导入（详见 exceptions.py 的模块说明）。
"""

from app.runtime.budget import RunBudget, RunLimits
from app.runtime.controller import (
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_RUNNING,
    STATUS_STOPPED,
    RunController,
    RunSummary,
)
from app.runtime.events import (
    MAX_RECORDED_ERRORS,
    MAX_TEXT_LENGTH,
    OPTIONAL_FIELDS,
    REQUIRED_FIELDS,
    RUN_ID_PREFIX,
    SCHEMA_VERSION,
    AgentEvent,
    EventDispatcher,
    EventFactory,
    EventType,
    EventValidationError,
    FailureStage,
    elapsed_ms,
    new_run_id,
    utc_now_iso,
)
from app.runtime.exceptions import AgentLoopError, AgentStopError, StopReason
from app.runtime.trace import (
    DEFAULT_RUNS_DIR,
    TraceRecorder,
    TraceRecorderClosedError,
    TraceRecorderError,
    TraceWriteError,
    validate_run_id,
)

__all__ = [
    "DEFAULT_RUNS_DIR",
    "MAX_RECORDED_ERRORS",
    "MAX_TEXT_LENGTH",
    "OPTIONAL_FIELDS",
    "REQUIRED_FIELDS",
    "RUN_ID_PREFIX",
    "SCHEMA_VERSION",
    "STATUS_COMPLETED",
    "STATUS_FAILED",
    "STATUS_RUNNING",
    "STATUS_STOPPED",
    "AgentEvent",
    "AgentLoopError",
    "AgentStopError",
    "EventDispatcher",
    "EventFactory",
    "EventType",
    "EventValidationError",
    "FailureStage",
    "RunBudget",
    "RunController",
    "RunLimits",
    "RunSummary",
    "StopReason",
    "TraceRecorder",
    "TraceRecorderClosedError",
    "TraceRecorderError",
    "TraceWriteError",
    "elapsed_ms",
    "new_run_id",
    "utc_now_iso",
    "validate_run_id",
]
