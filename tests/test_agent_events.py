"""Agent Runtime Harness Phase 2：事件接入的离线测试。

全部用 FakeClient 驱动，不碰真实 API。断言的重点不是"有没有写文件"，
而是三件事：
1. 事件流能不能如实还原一次运行（顺序、run_id、sequence、tool_call_id）；
2. 成败判断是不是按信封的 ok 走的，而不是按有没有抛异常；
3. 日志坏了，业务还能不能跑完。
"""

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import app.agent.agent as agent_module
from app.agent.agent import Agent, AgentLoopError
from app.core.tool_setup import build_registry
from app.core.tool_runner import run_tool_calls
from app.runtime.events import (
    AgentEvent,
    EventDispatcher,
    EventFactory,
    EventType,
    EventValidationError,
    FailureStage,
)
from app.runtime.trace import TraceRecorder

# ---------- 假的 SDK 结构 ----------


class _Function:
    def __init__(self, name: str, arguments: str) -> None:
        self.name = name
        self.arguments = arguments


class _ToolCall:
    def __init__(self, call_id: str, name: str, arguments: str) -> None:
        self.id = call_id
        self.type = "function"
        self.function = _Function(name, arguments)


class _Message:
    def __init__(self, content=None, tool_calls=None) -> None:
        self.content = content
        self.tool_calls = tool_calls or []


class FakeLLM:
    """按脚本返回响应；脚本里放异常实例就抛出来，用来模拟接口故障。"""

    def __init__(self, script, response_id="chatcmpl-fake-1") -> None:
        self._script = list(script)
        self._response_id = response_id
        self.requests = 0
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.requests += 1
        if not self._script:
            raise AssertionError("脚本用完了，请求次数超出预期")
        item = self._script.pop(0)
        if isinstance(item, Exception):
            raise item
        response = SimpleNamespace(choices=[SimpleNamespace(message=item)])
        if self._response_id is not None:
            # 有些兼容实现不返回 id，用 None 模拟这种情形
            response.id = self._response_id
        return response


class FakeRegistry:
    """ok 可切换的替身：用来验证"ok=false 也算失败事件"。"""

    def __init__(self, *, ok=True, raises=None, tool_count=1) -> None:
        self.ok = ok
        self.raises = raises
        self.tool_count = tool_count
        self.calls = []

    def to_openai_tools(self):
        return [
            {
                "type": "function",
                "function": {
                    "name": f"tool_{i}",
                    "description": "替身工具",
                    "parameters": {"type": "object", "properties": {}},
                },
            }
            for i in range(self.tool_count)
        ]

    def execute(self, name, arguments):
        self.calls.append((name, arguments))
        if self.raises is not None:
            raise self.raises
        if not self.ok:
            return {
                "ok": False,
                "tool_name": name,
                "error": "FileNotFoundError",
                "message": "目录不存在: 资料",
            }
        return {"ok": True, "tool_name": name, "result": {"echo": arguments}}


def _tool_round(*calls, content="我先看一下。"):
    return _Message(content=content, tool_calls=[_ToolCall(*c) for c in calls])


class Collector:
    """把事件收进列表，顺便记录回调收到的顺序。"""

    def __init__(self) -> None:
        self.events: list[AgentEvent] = []

    def __call__(self, event: AgentEvent) -> None:
        self.events.append(event)

    @property
    def types(self) -> list[str]:
        return [event.event_type.value for event in self.events]


def _run(script, *, registry=None, max_steps=6, on_event=None, question="看看目录"):
    client = FakeLLM(script)
    agent = Agent(
        client,
        "fake-model",
        registry if registry is not None else FakeRegistry(),
        max_steps=max_steps,
        on_event=on_event,
    )
    return agent, client


# ---------- 完整事件流 ----------


def test_complete_run_produces_expected_event_order():
    collector = Collector()
    agent, _ = _run(
        [
            _tool_round(("call_1", "tool_0", '{"directory": "."}')),
            _Message(content="共有 6 个文件。"),
        ],
        on_event=collector,
    )

    result = agent.run("有多少文件")

    assert result.answer == "共有 6 个文件。"
    assert collector.types == [
        "run_started",
        "model_request_started",
        "model_request_completed",
        "tool_started",
        "tool_completed",
        "model_request_started",
        "model_request_completed",
        "run_completed",
    ]


def test_sequence_starts_at_one_and_increases_strictly():
    collector = Collector()
    agent, _ = _run(
        [
            _tool_round(("call_1", "tool_0", "{}")),
            _tool_round(("call_2", "tool_0", "{}")),
            _Message(content="完成。"),
        ],
        on_event=collector,
    )

    agent.run("扫两次")

    sequences = [event.sequence for event in collector.events]
    assert sequences == list(range(1, len(collector.events) + 1))


def test_multi_round_requests_are_ordered_by_step():
    collector = Collector()
    agent, _ = _run(
        [
            _tool_round(("call_1", "tool_0", "{}")),
            _tool_round(("call_2", "tool_0", "{}")),
            _Message(content="完成。"),
        ],
        on_event=collector,
    )

    agent.run("分两步")

    started = [
        event.step
        for event in collector.events
        if event.event_type is EventType.MODEL_REQUEST_STARTED
    ]
    completed = [
        event.step
        for event in collector.events
        if event.event_type is EventType.MODEL_REQUEST_COMPLETED
    ]
    assert started == [1, 2, 3]
    assert completed == [1, 2, 3]


def test_multiple_tool_calls_emit_separate_events():
    collector = Collector()
    agent, _ = _run(
        [
            _tool_round(
                ("call_a", "tool_0", '{"directory": "."}'),
                ("call_b", "tool_0", '{"directory": "images"}'),
            ),
            _Message(content="完成。"),
        ],
        on_event=collector,
    )

    agent.run("同时看两个目录")

    tool_events = [
        event for event in collector.events
        if event.event_type in (EventType.TOOL_STARTED, EventType.TOOL_COMPLETED)
    ]
    assert [e.event_type.value for e in tool_events] == [
        "tool_started", "tool_completed",
        "tool_started", "tool_completed",
    ]
    assert [e.tool_call_id for e in tool_events] == [
        "call_a", "call_a", "call_b", "call_b",
    ]


def test_tool_call_id_is_preserved_across_start_and_completion():
    collector = Collector()
    agent, _ = _run(
        [_tool_round(("call_xyz", "tool_0", "{}")), _Message(content="好。")],
        on_event=collector,
    )

    agent.run("跑一下")

    started = next(e for e in collector.events if e.event_type is EventType.TOOL_STARTED)
    completed = next(e for e in collector.events if e.event_type is EventType.TOOL_COMPLETED)
    assert started.tool_call_id == "call_xyz"
    assert completed.tool_call_id == "call_xyz"
    assert started.tool_name == "tool_0"


def test_tool_events_carry_duration():
    collector = Collector()
    agent, _ = _run(
        [_tool_round(("call_1", "tool_0", "{}")), _Message(content="好。")],
        on_event=collector,
    )

    agent.run("跑一下")

    completed = next(e for e in collector.events if e.event_type is EventType.TOOL_COMPLETED)
    assert isinstance(completed.duration_ms, int)
    assert completed.duration_ms >= 0


# ---------- run_id 与 EventFactory 的唯一性 ----------


def test_all_events_share_one_run_id():
    collector = Collector()
    agent, _ = _run(
        [
            _tool_round(("call_1", "tool_0", "{}")),
            _tool_round(("call_2", "tool_0", "{}")),
            _Message(content="完成。"),
        ],
        on_event=collector,
    )

    agent.run("跑两步")

    run_ids = {event.run_id for event in collector.events}
    assert len(run_ids) == 1
    assert agent.last_run_id in run_ids


def test_only_one_event_factory_is_created_per_run(monkeypatch):
    """工具事件必须复用 Agent 的 factory，绝不能自己再造一个。"""
    created: list[EventFactory] = []
    real_factory = agent_module.EventFactory

    def spy(*args, **kwargs):
        factory = real_factory(*args, **kwargs)
        created.append(factory)
        return factory

    monkeypatch.setattr(agent_module, "EventFactory", spy)

    collector = Collector()
    agent, _ = _run(
        [
            _tool_round(("call_1", "tool_0", "{}")),
            _Message(content="完成。"),
        ],
        on_event=collector,
    )

    agent.run("跑一步")

    assert len(created) == 1
    assert {event.run_id for event in collector.events} == {created[0].run_id}


def test_two_runs_on_same_agent_get_different_run_ids():
    first = Collector()
    agent, _ = _run(
        [_Message(content="答一"), _Message(content="答二")],
        on_event=first,
    )

    agent.run("第一问")
    second = Collector()
    agent.on_event = second
    agent.run("第二问")

    assert first.events[0].run_id != second.events[0].run_id
    assert agent.last_run_id == second.events[0].run_id


def test_run_started_carries_counts_not_bodies():
    collector = Collector()
    agent, _ = _run(
        [_Message(content="好。")],
        registry=FakeRegistry(tool_count=3),
        on_event=collector,
    )

    agent.run("随便问问")

    started = collector.events[0]
    assert started.event_type is EventType.RUN_STARTED
    assert started.tools_count == 3
    assert started.messages_count == 2
    assert "messages" not in started.to_dict()


# ---------- 模型请求事件 ----------


def test_model_request_events_carry_model_and_counts():
    collector = Collector()
    agent, _ = _run(
        [
            _tool_round(("call_1", "tool_0", "{}")),
            _Message(content="完成。"),
        ],
        registry=FakeRegistry(tool_count=2),
        on_event=collector,
    )

    agent.run("看看")

    started = [e for e in collector.events if e.event_type is EventType.MODEL_REQUEST_STARTED]
    completed = [e for e in collector.events if e.event_type is EventType.MODEL_REQUEST_COMPLETED]
    assert all(e.model == "fake-model" for e in started + completed)
    # 第二轮多了 assistant + tool 两条消息
    assert [e.messages_count for e in started] == [2, 4]
    assert all(e.tools_count == 2 for e in started)
    assert [e.tool_calls_count for e in completed] == [1, 0]
    assert all(isinstance(e.duration_ms, int) for e in completed)


def test_request_id_is_recorded_when_provided():
    collector = Collector()
    client = FakeLLM([_Message(content="好。")], response_id="chatcmpl-42")
    agent = Agent(client, "fake-model", FakeRegistry(), on_event=collector)

    agent.run("问一句")

    completed = next(e for e in collector.events if e.event_type is EventType.MODEL_REQUEST_COMPLETED)
    assert completed.request_id == "chatcmpl-42"


def test_request_id_is_omitted_when_absent():
    collector = Collector()
    client = FakeLLM([_Message(content="好。")], response_id=None)
    # response_id=None：模拟不返回 request id 的兼容实现
    agent = Agent(client, "fake-model", FakeRegistry(), on_event=collector)

    agent.run("问一句")

    completed = next(e for e in collector.events if e.event_type is EventType.MODEL_REQUEST_COMPLETED)
    assert completed.request_id is None
    assert "request_id" not in completed.to_dict()


def test_model_request_exception_emits_failed_and_run_failed():
    collector = Collector()
    agent, _ = _run([RuntimeError("连接超时")], on_event=collector)

    with pytest.raises(RuntimeError, match="连接超时"):
        agent.run("问一句")

    assert collector.types == [
        "run_started",
        "model_request_started",
        "model_request_failed",
        "run_failed",
    ]
    failed = collector.events[2]
    assert failed.error_type == "RuntimeError"
    assert failed.status == "error"
    assert failed.step == 1
    assert failed.failure_stage == "provider_request"
    assert "run_completed" not in collector.types


# ---------- failure_stage 三段区分 ----------


class _BrokenSchemaRegistry(FakeRegistry):
    """Schema 序列化就失败，但注册项本身是好的。

    有 __len__ 是关键：工具数量统计不该为了写日志去碰 Schema，
    否则这种错误会在 run_started 之前把运行炸掉。
    """

    def __len__(self) -> int:
        return 2

    def to_openai_tools(self):
        raise ValueError("Schema 序列化失败")


class _EmptyChoicesClient:
    """响应拿到了但结构不对：choices 是空的。"""

    def __init__(self) -> None:
        self.chat = SimpleNamespace(
            completions=SimpleNamespace(
                create=lambda **kwargs: SimpleNamespace(choices=[], id="resp-1")
            )
        )


def test_preparation_failure_is_staged_and_request_never_sent():
    collector = Collector()
    agent, client = _run(
        [_Message(content="不该跑到这里")],
        registry=_BrokenSchemaRegistry(tool_count=2),
        on_event=collector,
    )

    with pytest.raises(ValueError, match="Schema 序列化失败"):
        agent.run("问一句")

    assert client.requests == 0  # 请求确实没发出去
    failed = next(e for e in collector.events if e.event_type is EventType.MODEL_REQUEST_FAILED)
    assert failed.failure_stage == "request_preparation"
    assert failed.error_type == "ValueError"
    # 工具数量靠 len(registry) 拿到，没有因为 Schema 坏掉而提前崩溃
    assert collector.events[0].tools_count == 2


def test_provider_failure_is_staged():
    collector = Collector()
    agent, _ = _run([TimeoutError("网关超时")], on_event=collector)

    with pytest.raises(TimeoutError):
        agent.run("问一句")

    failed = next(e for e in collector.events if e.event_type is EventType.MODEL_REQUEST_FAILED)
    assert failed.failure_stage == "provider_request"
    assert failed.error_type == "TimeoutError"


def test_response_handling_failure_is_staged():
    collector = Collector()
    agent = Agent(_EmptyChoicesClient(), "fake-model", FakeRegistry(), on_event=collector)

    with pytest.raises(IndexError):
        agent.run("问一句")

    failed = next(e for e in collector.events if e.event_type is EventType.MODEL_REQUEST_FAILED)
    assert failed.failure_stage == "response_handling"
    assert failed.error_type == "IndexError"


def test_original_exception_type_is_preserved():
    """包装只用于记账，调用方拿到的仍是原始异常。"""
    collector = Collector()
    agent, _ = _run([RuntimeError("原始错误")], on_event=collector)

    with pytest.raises(RuntimeError) as info:
        agent.run("问一句")

    assert type(info.value) is RuntimeError
    assert str(info.value) == "原始错误"


@pytest.mark.parametrize(
    "stage",
    ["request_preparation", "provider_request", "response_handling"],
)
def test_failure_stage_roundtrips_through_event(stage):
    event = EventFactory(run_id="run_stage").make(
        EventType.MODEL_REQUEST_FAILED, failure_stage=stage
    )

    assert event.failure_stage == stage
    assert event.to_dict()["failure_stage"] == stage


def test_failure_stage_rejects_unknown_value():
    with pytest.raises(EventValidationError, match="未知 failure_stage"):
        EventFactory(run_id="run_stage").make(
            EventType.MODEL_REQUEST_FAILED, failure_stage="network"
        )


def test_failure_stage_normalizes_enum_to_literal():
    event = EventFactory(run_id="run_stage").make(
        EventType.MODEL_REQUEST_FAILED, failure_stage=FailureStage.PROVIDER_REQUEST
    )

    assert event.to_dict()["failure_stage"] == "provider_request"


# ---------- 进程级信号不被包装 ----------


class _RaisingClient:
    """create 直接抛指定异常。

    FakeLLM 只把 Exception 实例当成"要抛的脚本"，
    KeyboardInterrupt / SystemExit 不是 Exception 子类，得单独造一个客户端。
    """

    def __init__(self, exc: BaseException) -> None:
        self._exc = exc
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        raise self._exc


class _InterruptingSchemaRegistry(FakeRegistry):
    """准备阶段就抛指定异常；带 __len__ 以免统计工具数时提前触发。"""

    def __init__(self, exc: BaseException) -> None:
        super().__init__()
        self._exc = exc

    def __len__(self) -> int:
        return 1

    def to_openai_tools(self):
        raise self._exc


@pytest.mark.parametrize("signal", [KeyboardInterrupt, SystemExit])
def test_process_signals_are_not_wrapped(signal):
    """Ctrl+C / sys.exit 不是请求失败，不能被包装成 _RequestStageError。"""
    collector = Collector()
    agent = Agent(_RaisingClient(signal()), "fake-model", FakeRegistry(), on_event=collector)

    try:
        agent.run("问一句")
    except BaseException as exc:
        assert type(exc) is signal
        assert not isinstance(exc, agent_module._RequestStageError)
    else:  # pragma: no cover - 没抛出就是实现坏了
        pytest.fail("进程级信号必须原样抛出")

    # 不该出现"模型请求失败"的记账，但整次运行确实是中断了
    assert "model_request_failed" not in collector.types
    assert collector.types[-1] == "run_failed"
    assert collector.events[-1].error_type == signal.__name__


def test_keyboard_interrupt_in_preparation_is_not_wrapped():
    collector = Collector()
    agent = Agent(
        _RaisingClient(AssertionError("不该走到这里")),
        "fake-model",
        _InterruptingSchemaRegistry(KeyboardInterrupt()),
        on_event=collector,
    )

    try:
        agent.run("问一句")
    except BaseException as exc:
        assert type(exc) is KeyboardInterrupt
        assert not isinstance(exc, agent_module._RequestStageError)
    else:  # pragma: no cover
        pytest.fail("KeyboardInterrupt 必须原样抛出")

    assert "model_request_failed" not in collector.types


def test_preparation_exception_keeps_type_and_message():
    collector = Collector()
    agent = Agent(
        _RaisingClient(AssertionError("不该走到这里")),
        "fake-model",
        _InterruptingSchemaRegistry(ValueError("Schema 序列化失败")),
        on_event=collector,
    )

    try:
        agent.run("问一句")
    except BaseException as exc:
        assert type(exc) is ValueError
        assert str(exc) == "Schema 序列化失败"
        assert not isinstance(exc, agent_module._RequestStageError)
    else:  # pragma: no cover
        pytest.fail("ValueError 必须抛出")

    failed = next(e for e in collector.events if e.event_type is EventType.MODEL_REQUEST_FAILED)
    assert failed.failure_stage == "request_preparation"
    assert failed.error_type == "ValueError"


def test_response_handling_exception_keeps_type_and_message():
    collector = Collector()
    agent = Agent(_EmptyChoicesClient(), "fake-model", FakeRegistry(), on_event=collector)

    try:
        agent.run("问一句")
    except BaseException as exc:
        # 空 choices 取 [0] 就是 IndexError: list index out of range
        assert type(exc) is IndexError
        assert str(exc) == "list index out of range"
        assert not isinstance(exc, agent_module._RequestStageError)
    else:  # pragma: no cover
        pytest.fail("IndexError 必须抛出")

    failed = next(e for e in collector.events if e.event_type is EventType.MODEL_REQUEST_FAILED)
    assert failed.failure_stage == "response_handling"


# ---------- 工具失败 ----------


def test_ok_false_envelope_emits_tool_failed():
    collector = Collector()
    agent, _ = _run(
        [
            _tool_round(("call_1", "tool_0", '{"directory": "资料"}')),
            _Message(content="那个目录不存在。"),
        ],
        registry=FakeRegistry(ok=False),
        on_event=collector,
    )

    result = agent.run("看看资料目录")

    tool_events = [e for e in collector.events if e.tool_name == "tool_0"]
    assert [e.event_type.value for e in tool_events] == ["tool_started", "tool_failed"]
    assert tool_events[1].error_type == "FileNotFoundError"
    assert tool_events[1].status == "error"
    # 工具失败是业务事件，循环要能继续并正常收尾
    assert result.steps == 2
    assert collector.types[-1] == "run_completed"


def test_registry_exception_emits_tool_failed_then_reraises():
    collector = Collector()
    agent, _ = _run(
        [_tool_round(("call_1", "tool_0", "{}"))],
        registry=FakeRegistry(raises=OSError("磁盘炸了")),
        on_event=collector,
    )

    with pytest.raises(OSError, match="磁盘炸了"):
        agent.run("跑一下")

    assert collector.types == [
        "run_started",
        "model_request_started",
        "model_request_completed",
        "tool_started",
        "tool_failed",
        "run_failed",
    ]


# ---------- 失败收尾 ----------


def test_max_steps_exhaustion_emits_run_stopped():
    collector = Collector()
    script = [_tool_round((f"call_{i}", "tool_0", "{}")) for i in range(3)]
    agent, _ = _run(script, max_steps=2, on_event=collector)

    # 仍然是 AgentLoopError 的子类，既有捕获逻辑不用改
    with pytest.raises(AgentLoopError, match="超过最大步数 2"):
        agent.run("一直扫")

    # Phase 4：预算耗尽属于"主动停止"，不是"失败"
    assert collector.types[-1] == "run_stopped"
    stopped = collector.events[-1]
    assert stopped.error_type is None
    assert stopped.status == "stopped"
    assert stopped.stop_reason == "step_budget_exhausted"
    assert stopped.steps_used == 2
    assert stopped.max_steps == 2
    # 最后一轮的工具调用没有后续模型请求可以消费，一个都不能执行
    assert collector.types.count("tool_started") == 1
    assert "run_completed" not in collector.types
    assert "run_failed" not in collector.types


def test_empty_answer_emits_run_failed():
    collector = Collector()
    agent, _ = _run([_Message(content=None)], on_event=collector)

    with pytest.raises(AgentLoopError, match="既没有调用工具"):
        agent.run("问一句")

    assert collector.types[-1] == "run_failed"


def test_empty_input_produces_no_events():
    collector = Collector()
    agent, client = _run([_Message(content="不该到这里")], on_event=collector)

    with pytest.raises(AgentLoopError, match="用户输入为空"):
        agent.run("   ")

    assert collector.events == []
    assert client.requests == 0


# ---------- 不传 on_event 时行为不变 ----------


def test_without_on_event_nothing_is_recorded():
    collector = Collector()
    agent, _ = _run([_Message(content="好。")], on_event=None)

    result = agent.run("问一句")

    assert result.answer == "好。"
    assert result.steps == 1
    assert agent.event_errors == []
    assert agent.event_error_count == 0
    # run_id 仍然存在（fail-open 的日志路径信息），但没有产生任何事件
    assert agent.last_run_id is not None
    assert collector.events == []


def test_result_structure_is_unchanged_with_events_enabled():
    collector = Collector()
    agent, _ = _run(
        [_tool_round(("call_1", "tool_0", '{"directory": "."}')), _Message(content="完成。")],
        on_event=collector,
    )

    result = agent.run("看看")

    assert set(result.__dict__) == {"answer", "steps", "messages", "trace"}
    assert result.trace[0].step == 1
    assert result.trace[0].name == "tool_0"
    assert result.trace[0].envelope["ok"] is True
    tool_message = next(m for m in result.messages if m["role"] == "tool")
    assert set(tool_message) == {"role", "tool_call_id", "content"}


# ---------- fail-open ----------


def test_callback_failure_does_not_break_the_run():
    def broken(event):
        raise OSError("日志盘满了")

    agent, _ = _run(
        [_tool_round(("call_1", "tool_0", "{}")), _Message(content="完成。")],
        on_event=broken,
    )

    result = agent.run("看看")

    assert result.answer == "完成。"
    assert result.steps == 2
    # 一次两步运行的完整事件是 8 条，每条都投递失败、都被记账
    assert agent.event_error_count == 8
    assert len(agent.event_errors) == 5  # 上限 5 条，避免刷屏
    assert agent.event_errors[0] == "事件写入失败(run_started): OSError"


def test_recorder_write_failure_is_fail_open(tmp_path):
    """真实的 TraceRecorder 写不进去时，任务照跑，但错误要能被 CLI 看到。"""
    blocked = tmp_path / "runs"
    blocked.write_text("这个位置被文件占了", encoding="utf-8")
    recorder = TraceRecorder(blocked)

    agent, _ = _run(
        [_tool_round(("call_1", "tool_0", "{}")), _Message(content="完成。")],
        on_event=recorder.emit,
    )

    try:
        result = agent.run("看看")
    finally:
        recorder.close()

    assert result.answer == "完成。"
    assert agent.event_error_count > 0
    assert any("写入失败" in message for message in agent.event_errors)


def test_events_are_written_to_jsonl_end_to_end(tmp_path):
    recorder = TraceRecorder(tmp_path / "runs")
    collector = Collector()

    agent, _ = _run(
        [_tool_round(("call_1", "tool_0", "{}")), _Message(content="完成。")],
        on_event=lambda event: (collector(event), recorder.emit(event)),
    )

    try:
        agent.run("看看")
    finally:
        recorder.close()

    lines = recorder.path_for(agent.last_run_id).read_text(encoding="utf-8").splitlines()
    # 回调里的事件与磁盘上的事件一一对应
    assert len(lines) == len(collector.events)
    assert [json.loads(line)["event_type"] for line in lines] == collector.types
    assert all(json.loads(line)["run_id"] == agent.last_run_id for line in lines)


# ---------- 敏感内容 ----------


def test_user_input_is_not_recorded():
    marker = "用户原话标记-9f3c-不该进日志"
    collector = Collector()
    agent, _ = _run([_Message(content="好。")], on_event=collector)

    agent.run(marker)

    payload = json.dumps([e.to_dict() for e in collector.events], ensure_ascii=False)
    assert marker not in payload


def test_tool_arguments_are_not_recorded():
    marker = "秘密文件_7a1.txt"
    collector = Collector()
    agent, _ = _run(
        [
            _tool_round(("call_1", "tool_0", json.dumps({"directory": marker}))),
            _Message(content="完成。"),
        ],
        on_event=collector,
    )

    agent.run("看看")

    payload = json.dumps([e.to_dict() for e in collector.events], ensure_ascii=False)
    assert marker not in payload


def test_absolute_workspace_path_is_not_recorded(tmp_path):
    (tmp_path / "a.txt").write_text("x", encoding="utf-8")
    collector = Collector()
    agent, _ = _run(
        [
            _tool_round(("call_1", "scan_directory", '{"directory": "."}')),
            _Message(content="只有 1 个文件。"),
        ],
        registry=build_registry(tmp_path),
        on_event=collector,
    )

    agent.run("有几个文件")

    payload = json.dumps([e.to_dict() for e in collector.events], ensure_ascii=False)
    assert str(tmp_path) not in payload


def test_event_payloads_stay_within_whitelist():
    collector = Collector()
    agent, _ = _run(
        [_tool_round(("call_1", "tool_0", "{}")), _Message(content="完成。")],
        on_event=collector,
    )

    agent.run("看看")

    allowed = {
        "schema_version", "event_id", "run_id", "sequence", "event_type", "timestamp",
        "step", "model", "request_id", "tool_name", "tool_call_id", "status",
        "duration_ms", "messages_count", "tools_count", "tool_calls_count", "error_type",
        "max_steps", "max_tool_calls",
    }
    for event in collector.events:
        assert set(event.to_dict()) <= allowed


# ---------- Tool Runner 单独使用 ----------


class _ListSink:
    def __init__(self) -> None:
        self.events = []

    def emit(self, event_type, **fields):
        self.events.append((EventType(event_type).value, fields))


def test_tool_runner_without_events_keeps_old_behavior():
    registry = FakeRegistry()
    calls = [_ToolCall("c1", "tool_0", '{"text": "x"}')]

    messages = run_tool_calls(registry, calls)

    assert len(messages) == 1
    assert messages[0]["role"] == "tool"
    assert messages[0]["tool_call_id"] == "c1"
    assert json.loads(messages[0]["content"])["ok"] is True


def test_tool_runner_emits_with_step_and_omits_none_fields():
    sink = _ListSink()
    registry = FakeRegistry()

    run_tool_calls(registry, [_ToolCall("c1", "tool_0", "{}")], events=sink, step=2)

    assert [name for name, _ in sink.events] == ["tool_started", "tool_completed"]
    assert sink.events[0][1]["step"] == 2
    assert sink.events[0][1]["tool_call_id"] == "c1"
    # 不记录参数
    assert "arguments" not in sink.events[0][1]

    sink_no_step = _ListSink()
    run_tool_calls(registry, [_ToolCall("c2", "tool_0", "{}")], events=sink_no_step)
    assert sink_no_step.events[0][1]["step"] is None

    # 真正负责"没值就不写"的是 EventDispatcher：字段不能以 null 出现在日志里
    collected: list[AgentEvent] = []
    dispatcher = EventDispatcher(EventFactory(run_id="run_step"), collected.append)
    run_tool_calls(registry, [_ToolCall("c3", "tool_0", "{}")], events=dispatcher)
    assert collected
    assert "step" not in collected[0].to_dict()


# ---------- CLI 报告 ----------


def _load_cli():
    """按路径加载 scripts/ask_agent.py。

    scripts 不是包，直接 import 会污染 sys.path；这里用完就扔，
    也顺便验证这个脚本在 import 阶段不碰 openai（load_llm 是懒加载）。
    """
    path = Path(__file__).resolve().parents[1] / "scripts" / "ask_agent.py"
    spec = importlib.util.spec_from_file_location("filepilot_ask_agent_cli", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_report_run_without_trace_reports_unspecified_counts(capsys):
    """没有 summary 时（例如 Agent 还没跑）如实说"未统计"，不编 0。"""
    cli = _load_cli()
    stub_agent = SimpleNamespace(
        last_run_id="run_20261202T000000-abcdef12",
        last_summary=None,
        event_error_count=0,
        event_errors=[],
    )

    cli.report_run(stub_agent, None, None)

    output = capsys.readouterr().out
    assert "--- Agent Runtime ---" in output
    assert "Status: completed" in output
    assert "Stop Reason: -" in output
    assert "Trace: disabled" in output
    assert "Steps: 未统计" in output
    assert "Tool Calls: 未统计" in output
    assert "Warnings:" in output
    # 没有账目时不能编一个 0 出来冒充统计
    assert "Steps: 0 /" not in output
