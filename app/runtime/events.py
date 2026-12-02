"""运行事件模型（Runtime Harness · Phase 1）。

这一层只回答两个问题：
1. 一次运行里"发生了什么"——用 AgentEvent 表示；
2. 事件里的 ID、时间戳、序号由谁生成——由 EventFactory 生成。

为什么字段是白名单而不是自由字典：
Agent 的运行上下文里混着用户原始输入、完整 messages、本机绝对路径这些东西。
如果事件允许"想塞什么就塞什么"，这些内容迟早会被顺手写进日志。
这里把可选字段写死成一张白名单，未知字段直接报错——
**结构上杜绝**，而不是靠调用方自觉。

Phase 1 只记录摘要（messages_count / tools_count / tool_calls_count 这类计数），
不记录消息正文。正文一旦进日志，一次 1000 文件的任务就能写出几 MB，
而且里面可能带着不该外泄的内容。
"""

from __future__ import annotations

import json
import re
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Callable

from app.runtime.exceptions import StopReason

# 事件结构版本。字段增删或语义变化时递增，便于后续回放工具区分。
SCHEMA_VERSION = "1.0"

# run_id 的形状：run_<UTC 时间>-<8 位随机>
RUN_ID_PREFIX = "run_"

# 单个文本字段的长度上限。
# 不是排版偏好，是防止有人把整段用户输入或整份 messages 塞进 status。
MAX_TEXT_LENGTH = 200


class EventType(str, Enum):
    """允许的事件类型。写死的枚举，避免出现拼错的类型名混进日志。"""

    RUN_STARTED = "run_started"
    MODEL_REQUEST_STARTED = "model_request_started"
    MODEL_REQUEST_COMPLETED = "model_request_completed"
    MODEL_REQUEST_FAILED = "model_request_failed"
    TOOL_STARTED = "tool_started"
    TOOL_COMPLETED = "tool_completed"
    TOOL_FAILED = "tool_failed"
    RUN_COMPLETED = "run_completed"
    RUN_FAILED = "run_failed"
    RUN_STOPPED = "run_stopped"


class FailureStage(str, Enum):
    """model_request_failed 的失败位置。

    为什么必须分开：这三段的故障含义完全不同——
    - request_preparation：本地就炸了（如工具 Schema 序列化失败），请求根本没发出去；
    - provider_request：请求发出去了，对面报错（超时、限流、鉴权）；
    - response_handling：拿到了响应，但结构不对（choices 为空、字段缺失）。

    混成一个笼统的"模型请求失败"，排障时会误判成服务端问题，
    看到 request_id 都没有还去催服务商。
    """

    REQUEST_PREPARATION = "request_preparation"
    PROVIDER_REQUEST = "provider_request"
    RESPONSE_HANDLING = "response_handling"


# 必需字段：每个事件都有
REQUIRED_FIELDS = (
    "schema_version",
    "event_id",
    "run_id",
    "sequence",
    "event_type",
    "timestamp",
)

# 可选字段：白名单。不在表里的键一律拒绝
TEXT_FIELDS = (
    "model",
    "request_id",
    "tool_name",
    "tool_call_id",
    "status",
    "error_type",
    "failure_stage",
    "stop_reason",
)
INT_FIELDS = (
    "step",
    "duration_ms",
    "messages_count",
    "tools_count",
    "tool_calls_count",
    "steps_used",
    "tool_calls_used",
    "repeat_count",
    "max_steps",
    "max_tool_calls",
)
OPTIONAL_FIELDS = TEXT_FIELDS + INT_FIELDS

_HEX32 = re.compile(r"^[0-9a-f]{32}$")


class EventValidationError(ValueError):
    """事件字段不合法（未知字段、类型不符、超长、序号非法等）。"""


def utc_now_iso(timespec: str = "milliseconds") -> str:
    """UTC ISO 8601，带 +00:00 偏移，例如 2026-12-02T11:20:33.123+00:00。"""
    return datetime.now(timezone.utc).isoformat(timespec=timespec)


def new_run_id(now: datetime | None = None) -> str:
    """生成 run_id：run_20261202T112033-a1b2c3d4。

    只含字母数字和连字符，可以安全地当文件名用。
    """
    moment = now or datetime.now(timezone.utc)
    stamp = moment.strftime("%Y%m%dT%H%M%S")
    return f"{RUN_ID_PREFIX}{stamp}-{uuid.uuid4().hex[:8]}"


@dataclass(frozen=True)
class AgentEvent:
    """一条运行事件。不可变：事件一旦产生就不该被就地修改。

    可选字段全部为 None 时不写进 JSON——空字段既占体积又让日志难读。
    """

    schema_version: str
    event_id: str
    run_id: str
    sequence: int
    event_type: EventType
    timestamp: str
    step: int | None = None
    model: str | None = None
    request_id: str | None = None
    tool_name: str | None = None
    tool_call_id: str | None = None
    status: str | None = None
    duration_ms: int | None = None
    messages_count: int | None = None
    tools_count: int | None = None
    tool_calls_count: int | None = None
    error_type: str | None = None
    failure_stage: str | None = None
    stop_reason: str | None = None
    steps_used: int | None = None
    tool_calls_used: int | None = None
    repeat_count: int | None = None
    max_steps: int | None = None
    max_tool_calls: int | None = None

    def to_dict(self) -> dict[str, Any]:
        """转成可以直接 json.dumps 的 dict，省略值为 None 的字段。"""
        payload: dict[str, Any] = {
            "schema_version": self.schema_version,
            "event_id": self.event_id,
            "run_id": self.run_id,
            "sequence": self.sequence,
            # Enum 继承 str，但直接序列化会得到 "EventType.X"，
            # 必须取 .value 才是 "run_started" 这样的字面量
            "event_type": self.event_type.value,
            "timestamp": self.timestamp,
        }
        for name in OPTIONAL_FIELDS:
            value = getattr(self, name)
            if value is not None:
                payload[name] = value
        return payload

    def to_json(self) -> str:
        """单行 JSON，UTF-8 内容不转义（中文保持可读）。"""
        return json.dumps(self.to_dict(), ensure_ascii=False)

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "AgentEvent":
        """从 dict 还原事件，供后续回放与测试使用。"""
        missing = [name for name in REQUIRED_FIELDS if name not in payload]
        if missing:
            raise EventValidationError(f"事件缺少必需字段: {', '.join(missing)}")

        unknown = [key for key in payload if key not in REQUIRED_FIELDS + OPTIONAL_FIELDS]
        if unknown:
            raise EventValidationError(f"事件包含未知字段: {', '.join(unknown)}")

        try:
            event_type = EventType(payload["event_type"])
        except ValueError as exc:
            raise EventValidationError(
                f"未知事件类型: {payload['event_type']}"
            ) from exc

        return cls(
            schema_version=payload["schema_version"],
            event_id=payload["event_id"],
            run_id=payload["run_id"],
            sequence=payload["sequence"],
            event_type=event_type,
            timestamp=payload["timestamp"],
            **{
                name: payload[name]
                for name in OPTIONAL_FIELDS
                if name in payload
            },
        )


class EventFactory:
    """为一次运行产生事件：负责 event_id、timestamp、sequence。

    TraceRecorder 只负责落盘，不修改事件内容——所以"事件长什么样"的规则
    全部集中在这里，日志格式不会因为换个写入端就变样。

    sequence 从 1 开始递增，加锁保证多线程下不重复。
    """

    def __init__(
        self,
        run_id: str | None = None,
        *,
        clock: Callable[[], str] | None = None,
        event_id_factory: Callable[[], str] | None = None,
    ) -> None:
        self._run_id = run_id or new_run_id()
        self._clock = clock or utc_now_iso
        self._event_id_factory = event_id_factory or (lambda: uuid.uuid4().hex)
        self._sequence = 0
        self._lock = threading.Lock()

    @property
    def run_id(self) -> str:
        return self._run_id

    @property
    def emitted_count(self) -> int:
        """已经生成过多少条事件。"""
        with self._lock:
            return self._sequence

    def make(self, event_type: EventType | str, **fields: Any) -> AgentEvent:
        """生成一条事件。未知字段、类型不符、超长文本都会抛 EventValidationError。"""
        try:
            resolved_type = EventType(event_type)
        except ValueError as exc:
            raise EventValidationError(f"未知事件类型: {event_type}") from exc

        unknown = [key for key in fields if key not in OPTIONAL_FIELDS]
        if unknown:
            raise EventValidationError(
                "不允许的事件字段: " + ", ".join(sorted(unknown))
            )

        validated: dict[str, Any] = {}
        for name, value in fields.items():
            validated[name] = self._validate_field(name, value)

        with self._lock:
            self._sequence += 1
            sequence = self._sequence
            event_id = self._event_id_factory()
            timestamp = self._clock()

        if not _HEX32.match(event_id):
            # event_id 混进奇怪字符会让日志难对齐，提前拦住
            raise EventValidationError(
                "event_id 必须是 32 位十六进制字符串"
            )

        return AgentEvent(
            schema_version=SCHEMA_VERSION,
            event_id=event_id,
            run_id=self._run_id,
            sequence=sequence,
            event_type=resolved_type,
            timestamp=timestamp,
            **validated,
        )

    @staticmethod
    def _validate_field(name: str, value: Any) -> Any:
        if name == "failure_stage":
            # 取值是封闭集合，不接受的写法在这里就拦住，不让脏值进日志
            try:
                return FailureStage(value).value
            except ValueError as exc:
                raise EventValidationError(
                    f"未知 failure_stage: {value}"
                ) from exc

        if name == "stop_reason":
            # 同上：停止原因是日志里要按值分组的字段，只认 StopReason 里的三个值
            try:
                return StopReason(value).value
            except ValueError as exc:
                raise EventValidationError(f"未知 stop_reason: {value}") from exc

        if name in TEXT_FIELDS:
            if not isinstance(value, str):
                raise EventValidationError(f"{name} 必须是字符串")
            if not value:
                raise EventValidationError(f"{name} 不能是空字符串")
            if len(value) > MAX_TEXT_LENGTH:
                # 超长通常意味着有人想把正文塞进摘要字段
                raise EventValidationError(
                    f"{name} 超过 {MAX_TEXT_LENGTH} 字符上限"
                )
            return value

        # bool 是 int 的子类，必须单独排除，否则 True 会被当成 1 存进计数
        if isinstance(value, bool) or not isinstance(value, int):
            raise EventValidationError(f"{name} 必须是整数")
        if value < 0:
            raise EventValidationError(f"{name} 不能为负数")
        return value


def elapsed_ms(started_at: float) -> int:
    """从 perf_counter() 的起点算到现在的毫秒数。

    perf_counter 是单调时钟，不受系统时间被改的影响；负数只可能来自调用方传错起点，
    这里夹到 0，避免把 -3ms 这种脏值写进日志。
    """
    return max(0, int(round((time.perf_counter() - started_at) * 1000)))


# 最多保留多少条故障信息。日志坏掉时每个事件都会失败，
# 不设上限会把内存和终端输出一起刷爆。
MAX_RECORDED_ERRORS = 5


class EventDispatcher:
    """把「事件怎么造」和「事件给谁」绑在一起，并兜住回调的异常。

    为什么需要这一层：
    Agent 不该知道事件是写到 JSONL、打到控制台还是塞进内存列表——它只管发事件。
    更重要的是 fail-open：日志是旁路，写日志失败绝不能把用户的任务搞崩。
    所以回调抛任何异常都在这里被吃掉，只记账，然后继续。

    errors 是一个"活的"列表，外部可以随时读；Agent 通过它把"日志不完整"
    如实报给 CLI，而不是假装记录成功。
    """

    def __init__(
        self,
        factory: EventFactory,
        callback: Callable[[AgentEvent], None] | None = None,
    ) -> None:
        self._factory = factory
        self._callback = callback
        self._errors: list[str] = []
        self._failure_count = 0

    @property
    def run_id(self) -> str:
        return self._factory.run_id

    @property
    def enabled(self) -> bool:
        """没有回调时不产生任何事件——没开日志的运行连序列号都不该被消耗。"""
        return self._callback is not None

    @property
    def emitted_count(self) -> int:
        return self._factory.emitted_count

    @property
    def errors(self) -> list[str]:
        return self._errors

    @property
    def failure_count(self) -> int:
        """失败事件总数，包含因为上限没被记下来的那些。"""
        return self._failure_count

    def emit(self, event_type: EventType | str, **fields: Any) -> AgentEvent | None:
        """构造并投递一条事件。回调失败时返回 None，不抛异常。

        fields 里值为 None 的键会被丢掉：可选字段没值就不该出现在日志里，
        这比让 EventFactory 逐个拒绝 None 更省事。
        """
        if self._callback is None:
            return None

        payload = {name: value for name, value in fields.items() if value is not None}
        # 直接 f-string 一个 str 枚举会打出 "EventType.RUN_STARTED"，日志里要看得懂的字面量
        label = getattr(event_type, "value", event_type)

        try:
            event = self._factory.make(event_type, **payload)
        except EventValidationError as exc:
            # 事件字段写错是代码缺陷，但不该让业务停在半路
            self._note(f"事件构造失败({label}): {exc}")
            return None

        try:
            self._callback(event)
        except Exception as exc:  # noqa: BLE001 - fail-open：任何写入故障都不能上抛
            self._note(f"事件写入失败({label}): {type(exc).__name__}")
            return None

        return event

    def _note(self, message: str) -> None:
        self._failure_count += 1
        if len(self._errors) < MAX_RECORDED_ERRORS:
            self._errors.append(message)
