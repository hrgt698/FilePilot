"""FilePilot 运行时层：事件模型与轨迹持久化。

Phase 1 只提供"记录"能力，不改变 Agent 与 Tool Runner 的行为。
后续通过统一的 on_event 回调把事件接进来。
"""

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
    "AgentEvent",
    "EventDispatcher",
    "EventFactory",
    "EventType",
    "EventValidationError",
    "FailureStage",
    "TraceRecorder",
    "TraceRecorderClosedError",
    "TraceRecorderError",
    "TraceWriteError",
    "elapsed_ms",
    "new_run_id",
    "utc_now_iso",
    "validate_run_id",
]
