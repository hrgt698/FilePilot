"""Agent Runtime Harness Phase 4：RunController 接入 Agent Loop 的离线验收。

这里不重复 Phase 3 对 controller 的单元测试（tests/test_controller.py 已经覆盖
预算本身），只验证"接上以后行为对不对"：
1. 三种运行状态（completed / failed / stopped）是不是分的清；
2. 预算耗尽时，到底执行了几个工具——used 和 completed 必须和真实发生过的事情对得上；
3. 事件流还能不能成对、连续、按顺序还原（悬空的 tool_started 是不可接受的）。

全部使用 FakeClient + 假时钟，不调用真实 API。
"""

import importlib.util
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.agent.agent import Agent, AgentResult
from app.core.tool_runner import run_tool_calls
from app.runtime.events import AgentEvent, EventType
from app.runtime.exceptions import AgentLoopError, AgentStopError, StopReason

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
    """按脚本回放响应；脚本项是异常实例就抛出来。

    clock/cost 用来模拟"一次慢请求把时间花光"：
    在真正发请求的位置推进假时钟，再决定是返回还是抛错。
    """

    def __init__(
        self,
        script,
        response_id="chatcmpl-fake-1",
        *,
        clock=None,
        cost=0.0,
        delay=0.0,
    ) -> None:
        self._script = list(script)
        self._response_id = response_id
        self.clock = clock
        self.cost = cost
        self.delay = delay
        self.requests = 0
        self.requests_kwargs: list[dict] = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.requests += 1
        self.requests_kwargs.append(dict(kwargs))
        if self.delay:
            # 真的睡一下：用来验证默认（真实）时钟下的超时，不依赖机器快慢
            time.sleep(self.delay)
        if self.clock is not None and self.cost:
            self.clock.now += self.cost
        if not self._script:
            raise AssertionError("脚本用完了，请求次数超出预期")
        item = self._script.pop(0)
        if isinstance(item, BaseException):
            raise item
        response = SimpleNamespace(choices=[SimpleNamespace(message=item)])
        if self._response_id is not None:
            response.id = self._response_id
        return response


class FakeRegistry:
    """可配置 ok / 抛异常 / 每次执行推进时钟的工具替身。"""

    def __init__(self, *, ok=True, raises=None, tool_count=1, clock=None, cost=0.0) -> None:
        self.ok = ok
        self.raises = raises
        self.tool_count = tool_count
        self.clock = clock
        self.cost = cost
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
        # 时钟推进放在真正"执行"的位置：模拟一次慢工具
        if self.clock is not None and self.cost:
            self.clock.now += self.cost
        if self.raises is not None:
            raise self.raises
        if not self.ok:
            return {
                "ok": False,
                "tool_name": name,
                "error": "FileNotFoundError",
                "message": "目录不存在",
            }
        return {"ok": True, "tool_name": name, "result": {"echo": arguments}}


def _tool_round(*calls, content="我先看一下。"):
    return _Message(content=content, tool_calls=[_ToolCall(*c) for c in calls])


class Collector:
    def __init__(self) -> None:
        self.events: list[AgentEvent] = []

    def __call__(self, event: AgentEvent) -> None:
        self.events.append(event)

    @property
    def types(self) -> list[str]:
        return [event.event_type.value for event in self.events]

    def of(self, event_type):
        return [e for e in self.events if e.event_type == event_type]


class Clock:
    """可控的单调时钟：测试里想让它跳到哪就跳到哪。"""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class JumpClock:
    """第一次调用返回 first（预算起点），之后一直返回 after。

    用来模拟"请求还没发出去，时间就已经到点"：controller 建预算时读一次钟，
    之后每个检查点都读到一个远超 deadline 的值。
    """

    def __init__(self, first: float = 0.0, after: float = 1e6) -> None:
        self.first = first
        self.after = after
        self.calls = 0

    def __call__(self) -> float:
        self.calls += 1
        return self.first if self.calls == 1 else self.after


def _agent(
    script,
    *,
    registry=None,
    max_steps=6,
    max_tool_calls=20,
    timeout_seconds=None,
    on_event=None,
    clock=None,
    request_cost=0.0,
    request_delay=0.0,
):
    client = FakeLLM(script, clock=clock, cost=request_cost, delay=request_delay)
    agent = Agent(
        client,
        "fake-model",
        registry if registry is not None else FakeRegistry(),
        max_steps=max_steps,
        max_tool_calls=max_tool_calls,
        timeout_seconds=timeout_seconds,
        on_event=on_event,
        # 直接注入，不再替换 agent 模块里的 RunController
        clock=clock,
    )
    return agent, client


# ---------- 三种运行状态 ----------


def test_completed_run_emits_run_completed_and_summary():
    collector = Collector()
    agent, _ = _agent(
        [_tool_round(("call_1", "tool_0", '{"directory": "."}')), _Message(content="共 6 个文件。")],
        on_event=collector,
    )

    result = agent.run("有多少文件")

    assert result.answer == "共 6 个文件。"
    assert collector.types[-1] == "run_completed"

    summary = agent.last_summary
    assert summary.status == "completed"
    assert summary.stop_reason is None
    assert summary.stopped is False
    assert summary.steps_used == 2
    assert summary.max_steps == 6
    assert summary.tool_calls_used == 1
    assert summary.max_tool_calls == 20
    assert summary.tool_calls_completed == 1
    # run_id 必须和事件流、JSONL 是同一个
    assert summary.run_id == agent.last_run_id


def test_step_budget_exhaustion_emits_run_stopped():
    collector = Collector()
    agent, client = _agent(
        [_tool_round((f"call_{i}", "tool_0", "{}")) for i in range(3)],
        max_steps=2,
        on_event=collector,
    )

    with pytest.raises(AgentStopError) as excinfo:
        agent.run("一直扫")

    stop = excinfo.value
    assert stop.reason is StopReason.STEP_BUDGET_EXHAUSTED
    assert isinstance(stop, AgentLoopError)  # 老捕获逻辑仍然成立
    assert "超过最大步数 2" in str(stop)

    assert collector.types[-1] == "run_stopped"
    stopped = collector.events[-1]
    assert stopped.status == "stopped"
    assert stopped.stop_reason == "step_budget_exhausted"
    assert stopped.steps_used == 2
    assert stopped.max_steps == 2
    assert "run_failed" not in collector.types
    assert agent.last_summary.status == "stopped"
    assert stop.summary is agent.last_summary


def test_tool_budget_exhaustion_emits_run_stopped():
    collector = Collector()
    registry = FakeRegistry()
    agent, _ = _agent(
        [
            _tool_round(("call_1", "tool_0", "{}"), ("call_2", "tool_0", "{}")),
            _tool_round(("call_3", "tool_0", "{}")),
            _Message(content="不该走到这里"),
        ],
        registry=registry,
        max_tool_calls=2,
        on_event=collector,
    )

    with pytest.raises(AgentStopError) as excinfo:
        agent.run("扫两轮")

    assert excinfo.value.reason is StopReason.TOOL_BUDGET_EXHAUSTED
    summary = agent.last_summary
    assert summary.status == "stopped"
    assert summary.stop_reason == "tool_budget_exhausted"
    assert summary.tool_calls_used == 2
    assert summary.tool_calls_completed == 2
    assert summary.steps_used == 2
    # 第 3 个工具没有额度，连 started 都不该有
    assert [e.tool_call_id for e in collector.of(EventType.TOOL_STARTED)] == ["call_1", "call_2"]
    assert len(registry.calls) == 2
    assert collector.types[-1] == "run_stopped"


def test_timeout_at_model_request_emits_run_stopped():
    clock = Clock()

    collector = Collector()
    registry = FakeRegistry(clock=clock, cost=2.0)
    agent, client = _agent(
        [_tool_round(("call_1", "tool_0", "{}")), _Message(content="结论")],
        registry=registry,
        timeout_seconds=1.0,
        on_event=collector,
        # 假时钟直接交给 Agent，由它往下传给 RunController
        clock=clock,
    )

    with pytest.raises(AgentStopError) as excinfo:
        agent.run("慢慢来")

    assert excinfo.value.reason is StopReason.TIMEOUT
    # 第一个工具把时间花掉了，第二次模型请求根本没发出去
    assert client.requests == 1
    summary = agent.last_summary
    assert summary.stop_reason == "timeout"
    assert summary.steps_used == 1
    assert summary.tool_calls_used == 1
    assert summary.tool_calls_completed == 1
    assert summary.elapsed_seconds >= 1.0


# ---------- 请求返回后的截止复查 ----------


def test_over_deadline_text_answer_stops_instead_of_completing():
    """最后一次请求超时、但返回的是正常文本：必须 stopped，不能 completed。"""
    clock = Clock()
    collector = Collector()
    agent, _ = _agent(
        [_Message(content="这份报告其实已经写完了")],
        timeout_seconds=1.0,
        clock=clock,
        request_cost=2.0,  # 请求本身花掉 2 秒，越过 1 秒预算
        on_event=collector,
    )

    with pytest.raises(AgentStopError) as excinfo:
        agent.run("慢慢分析")

    assert excinfo.value.reason is StopReason.TIMEOUT
    summary = agent.last_summary
    assert summary.status == "stopped"
    assert summary.stop_reason == "timeout"
    # 请求确实发出并拿到了结果，账要如实记
    assert summary.steps_used == 1
    assert summary.tool_calls_used == 0


def test_within_deadline_text_answer_completes():
    """预算内返回文本：行为与修复前完全一致。"""
    clock = Clock()
    collector = Collector()
    agent, _ = _agent(
        [_Message(content="结论")],
        timeout_seconds=5.0,
        clock=clock,
        request_cost=2.0,  # 2 秒 < 5 秒，没超
        on_event=collector,
    )

    result = agent.run("问一句")

    assert result.answer == "结论"
    assert collector.types[-1] == "run_completed"
    assert agent.last_summary.status == "completed"
    assert agent.last_summary.stop_reason is None


def test_over_deadline_keeps_completed_event_but_no_run_completed():
    """B. 请求正常返回但超过 deadline：completed → stopped，不能记 failed。"""
    clock = Clock()
    collector = Collector()
    agent, _ = _agent(
        [_Message(content="太晚了")],
        timeout_seconds=1.0,
        clock=clock,
        request_cost=2.0,
        on_event=collector,
    )

    with pytest.raises(AgentStopError):
        agent.run("慢慢来")

    assert "run_completed" not in collector.types
    assert "model_request_failed" not in collector.types
    # 两条事件必须相邻，中间不能插别的
    assert collector.types[-2:] == ["model_request_completed", "run_stopped"]
    assert collector.of(EventType.MODEL_REQUEST_COMPLETED)[0].status == "ok"
    # 这次请求的耗时是真实记录下来的，不因为停止而被抹掉
    assert collector.of(EventType.MODEL_REQUEST_COMPLETED)[0].duration_ms >= 0


def test_no_timeout_still_completes_after_slow_request():
    """timeout=None 时没有任何截止检查，慢请求照常完成。"""
    clock = Clock()
    collector = Collector()
    agent, _ = _agent(
        [_Message(content="再慢也算完成")],
        clock=clock,
        request_cost=10_000.0,  # 假时钟跳很远
        on_event=collector,
    )

    result = agent.run("问一句")

    assert result.answer == "再慢也算完成"
    assert collector.types[-1] == "run_completed"
    assert agent.last_summary.status == "completed"


# ---------- 最后一轮模型请求 ----------


def test_last_step_text_answer_completes_normally():
    """最后一轮给出文本：没有任何后续请求，也应该正常完成。"""
    collector = Collector()
    agent, _ = _agent([_Message(content="就一句话")], max_steps=1, on_event=collector)

    result = agent.run("问一句")

    assert result.answer == "就一句话"
    assert result.steps == 1
    assert collector.types[-1] == "run_completed"
    assert agent.last_summary.status == "completed"


def test_last_step_tool_calls_stop_without_executing():
    collector = Collector()
    registry = FakeRegistry()
    agent, _ = _agent(
        [_tool_round(("call_1", "tool_0", "{}"))],
        registry=registry,
        max_steps=1,
        on_event=collector,
    )

    with pytest.raises(AgentStopError) as excinfo:
        agent.run("最后一轮还要调工具")

    assert excinfo.value.reason is StopReason.STEP_BUDGET_EXHAUSTED
    # 关键：工具一个都没跑，也没有悬空的 started
    assert registry.calls == []
    assert collector.of(EventType.TOOL_STARTED) == []
    assert agent.last_summary.tool_calls_used == 0
    assert collector.types[-1] == "run_stopped"


# ---------- 多工具调用的边界 ----------


def test_tool_budget_short_of_batch_produces_no_tool_started():
    """整批不够就整批拒绝：宁可一个不做，也不做半个。"""
    collector = Collector()
    registry = FakeRegistry()
    agent, _ = _agent(
        [
            _tool_round(
                ("call_1", "tool_0", "{}"),
                ("call_2", "tool_0", "{}"),
                ("call_3", "tool_0", "{}"),
            )
        ],
        registry=registry,
        max_tool_calls=2,
        on_event=collector,
    )

    with pytest.raises(AgentStopError) as excinfo:
        agent.run("一次三个")

    assert excinfo.value.reason is StopReason.TOOL_BUDGET_EXHAUSTED
    assert registry.calls == []
    assert collector.of(EventType.TOOL_STARTED) == []
    assert agent.last_summary.tool_calls_used == 0
    assert agent.last_summary.tool_calls_completed == 0


def test_timeout_mid_batch_keeps_events_paired():
    """批次执行中途超时：只算真正开始的工具，事件成对。"""
    clock = Clock()

    collector = Collector()
    registry = FakeRegistry(clock=clock, cost=3.0)
    agent, _ = _agent(
        [
            _tool_round(
                ("call_1", "tool_0", "{}"),
                ("call_2", "tool_0", "{}"),
                ("call_3", "tool_0", "{}"),
            )
        ],
        registry=registry,
        timeout_seconds=5.0,
        on_event=collector,
        clock=clock,
    )

    with pytest.raises(AgentStopError) as excinfo:
        agent.run("跑到超时")

    assert excinfo.value.reason is StopReason.TIMEOUT
    assert len(registry.calls) == 2

    summary = agent.last_summary
    assert summary.tool_calls_used == 2
    assert summary.tool_calls_completed == 2

    started = [e.tool_call_id for e in collector.of(EventType.TOOL_STARTED)]
    completed = [e.tool_call_id for e in collector.of(EventType.TOOL_COMPLETED)]
    assert started == ["call_1", "call_2"]
    assert completed == started  # 成对，没有悬空
    assert "call_3" not in started


def test_used_and_completed_counts_match_real_executions():
    collector = Collector()
    registry = FakeRegistry()
    agent, _ = _agent(
        [
            _tool_round(("call_1", "tool_0", "{}"), ("call_2", "tool_0", '{"a": 1}')),
            _tool_round(("call_3", "tool_0", '{"b": 2}')),
            _Message(content="扫完了"),
        ],
        registry=registry,
        max_tool_calls=10,
        on_event=collector,
    )

    agent.run("扫三轮")

    summary = agent.last_summary
    assert summary.steps_used == 3
    assert summary.tool_calls_used == 3
    assert summary.tool_calls_completed == 3
    assert len(registry.calls) == 3
    assert len(collector.of(EventType.TOOL_STARTED)) == 3


def test_failed_tool_still_counts_as_completed():
    """ok=false 也算生命周期结束：模型拿到的是一条失败结果，不是没有结果。"""
    collector = Collector()
    registry = FakeRegistry(ok=False)
    agent, _ = _agent(
        [_tool_round(("call_1", "tool_0", "{}")), _Message(content="目录不存在")],
        registry=registry,
        on_event=collector,
    )

    agent.run("扫一个不存在的目录")

    summary = agent.last_summary
    assert summary.tool_calls_used == 1
    assert summary.tool_calls_completed == 1
    assert collector.types.count("tool_failed") == 1
    assert summary.status == "completed"


def test_tool_exception_still_counts_as_completed():
    """工具抛异常时也要走 note_tool_done，否则 used 会永远大于 completed。"""
    collector = Collector()
    registry = FakeRegistry(raises=RuntimeError("磁盘炸了"))
    agent, _ = _agent([_tool_round(("call_1", "tool_0", "{}"))], registry=registry, on_event=collector)

    with pytest.raises(RuntimeError, match="磁盘炸了"):
        agent.run("扫一下")

    summary = agent.last_summary
    assert summary.status == "failed"
    assert summary.tool_calls_used == 1
    assert summary.tool_calls_completed == 1
    assert collector.types[-1] == "run_failed"
    assert collector.types.count("tool_failed") == 1


# ---------- 重复调用 ----------


def test_repeated_call_warns_but_still_executes():
    collector = Collector()
    registry = FakeRegistry()
    agent, _ = _agent(
        [
            _tool_round(
                ("call_1", "tool_0", '{"directory": "."}'),
                # key 顺序不同、空格不同，归一化后仍是同一次调用
                ("call_2", "tool_0", '{ "directory" : "." }'),
            ),
            _Message(content="扫了两次同一处"),
        ],
        registry=registry,
        on_event=collector,
    )

    result = agent.run("重复扫")

    # 只告警不拦截：两次都真的执行了
    assert len(registry.calls) == 2
    assert result.answer == "扫了两次同一处"

    started = collector.of(EventType.TOOL_STARTED)
    assert [e.repeat_count for e in started] == [None, 2]

    summary = agent.last_summary
    assert summary.repeat_count == 1
    assert any("重复调用" in w for w in summary.warnings)


# ---------- 事件流完整性 ----------


def test_multiple_tool_calls_keep_order_and_ids():
    collector = Collector()
    agent, _ = _agent(
        [
            _tool_round(
                ("call_b", "tool_0", '{"i": 1}'),
                ("call_a", "tool_0", '{"i": 2}'),
                ("call_c", "tool_0", '{"i": 3}'),
            ),
            _Message(content="好了"),
        ],
        on_event=collector,
    )

    result = agent.run("顺序执行")

    started = [e.tool_call_id for e in collector.of(EventType.TOOL_STARTED)]
    completed = [e.tool_call_id for e in collector.of(EventType.TOOL_COMPLETED)]
    assert started == ["call_b", "call_a", "call_c"]
    assert completed == started

    tool_messages = [m for m in result.messages if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in tool_messages] == started


def test_event_sequence_is_continuous():
    collector = Collector()
    agent, _ = _agent(
        [_tool_round(("call_1", "tool_0", "{}"), ("call_2", "tool_0", "{}")), _Message(content="完")],
        on_event=collector,
    )

    agent.run("看看")

    assert [e.sequence for e in collector.events] == list(
        range(1, len(collector.events) + 1)
    )
    assert len({e.run_id for e in collector.events}) == 1


def test_each_run_gets_its_own_run_id():
    agent, _ = _agent([_Message(content="一"), _Message(content="二")])

    first = agent.run("第一次")
    first_run_id = agent.last_run_id
    second = agent.run("第二次")
    second_run_id = agent.last_run_id

    assert first.answer == "一" and second.answer == "二"
    assert first_run_id != second_run_id
    assert agent.last_summary.run_id == second_run_id


# ---------- 回归：不该被包装的东西 ----------


@pytest.mark.parametrize("signal", [KeyboardInterrupt, SystemExit])
def test_process_signals_are_not_wrapped_as_failures(signal):
    collector = Collector()
    agent, _ = _agent([signal()], on_event=collector)

    with pytest.raises(signal):
        agent.run("打断")

    # Phase 2 的既有行为：先记一条 run_failed，再原样向上抛
    assert collector.types[-1] == "run_failed"
    assert collector.events[-1].error_type == signal.__name__
    assert agent.last_summary.status == "failed"


def test_agent_result_keeps_its_four_fields():
    from dataclasses import fields

    agent, _ = _agent([_Message(content="答案")])
    result = agent.run("问")

    assert isinstance(result, AgentResult)
    assert [f.name for f in fields(AgentResult)] == ["answer", "steps", "messages", "trace"]


def test_tool_runner_without_controller_still_works():
    """controller 是可选参数：Phase 2 的调用方式（不传）必须照旧可用。"""
    registry = FakeRegistry()
    calls = [_ToolCall("call_1", "tool_0", "{}")]

    messages = run_tool_calls(registry, calls)

    assert len(messages) == 1
    assert messages[0]["tool_call_id"] == "call_1"
    assert json.loads(messages[0]["content"])["ok"] is True


# ---------- 时间预算：协作式检查 + SDK 单次超时 ----------


def test_default_clock_is_used_when_not_injected():
    """不传 clock：Agent 不留自己的默认值，交给 RunController 的 time.monotonic。"""
    agent, client = _agent([_Message(content="答案")])

    result = agent.run("问一句")

    assert agent.clock is None
    assert result.answer == "答案"
    # 真实时钟下耗时只能是一个合理的非负数，不能是假时钟那种精确值
    assert 0.0 <= agent.last_summary.elapsed_seconds < 60.0


def test_default_clock_still_enforces_timeout():
    """默认时钟下超时照常生效：慢请求跑过 deadline 后，下一个检查点立刻停。

    注意这里刻意让第一轮返回 tool_calls：超时只在检查点判定，
    最后一次请求如果直接给了文本，就没有"下一个检查点"去发现它已经超时了
    ——这是协作式超时的定义，不是漏判。
    """
    collector = Collector()
    agent, _ = _agent(
        [_tool_round(("call_1", "tool_0", "{}")), _Message(content="来不及了")],
        timeout_seconds=0.01,
        on_event=collector,
        request_delay=0.05,  # 第一次请求就超过 10ms 预算
    )

    with pytest.raises(AgentStopError) as excinfo:
        agent.run("慢一点")

    assert excinfo.value.reason is StopReason.TIMEOUT
    assert agent.last_summary.stop_reason == "timeout"
    # 只断言"确实超过了预算"，不去卡 sleep 的精确时长（Windows 定时器有毫秒级抖动）
    assert agent.last_summary.elapsed_seconds > 0.01
    # 工具批次在入口就被拒，一个 tool_started 都没有
    assert collector.of(EventType.TOOL_STARTED) == []


def test_custom_clock_drives_elapsed_and_deadline():
    """传入 clock 后，超时判定和 elapsed 都按这口钟走，与真实时间无关。"""
    clock = Clock()
    agent, client = _agent(
        [_tool_round(("call_1", "tool_0", "{}")), _Message(content="好了")],
        clock=clock,
        request_cost=2.0,  # 每次请求推进 2 秒
    )

    agent.run("两步")

    assert agent.clock is clock
    assert client.requests == 2
    # 两次请求各推进 2 秒，摘要里的耗时就是 4 秒——真实时间显然不是
    assert agent.last_summary.elapsed_seconds == pytest.approx(4.0)
    assert agent.last_summary.status == "completed"


def test_no_timeout_keeps_sdk_default():
    """timeout=None 时不能给 SDK 塞 timeout，保持它自己的默认行为。"""
    clock = Clock()

    agent, client = _agent([_Message(content="答案")], clock=clock)

    agent.run("问一句")

    assert "timeout" not in client.requests_kwargs[0]


def test_remaining_seconds_is_passed_to_sdk():
    """设了时间预算，就把"还剩多久"当成单次请求超时。"""
    clock = Clock()

    agent, client = _agent([_Message(content="答案")], timeout_seconds=10.0, clock=clock)

    agent.run("问一句")

    assert client.requests_kwargs[0]["timeout"] == pytest.approx(10.0)


def test_sdk_timeout_emits_failed_then_stopped():
    """A. SDK 请求超时：started → failed → stopped，请求生命周期必须闭合。"""
    clock = Clock()

    collector = Collector()
    agent, _ = _agent(
        [TimeoutError("request timed out")],
        timeout_seconds=1.0,
        on_event=collector,
        clock=clock,
        request_cost=2.0,
    )

    with pytest.raises(AgentStopError) as excinfo:
        agent.run("卡住的请求")

    assert excinfo.value.reason is StopReason.TIMEOUT
    # 一条 started 排一条 failed，中间不能断
    assert collector.types[:3] == [
        "run_started",
        "model_request_started",
        "model_request_failed",
    ]
    assert collector.types[-1] == "run_stopped"

    failed = collector.of(EventType.MODEL_REQUEST_FAILED)[0]
    assert failed.failure_stage == "provider_request"
    # 原始异常类型和请求耗时都要留下，不能被"超时"这个结论盖掉
    assert failed.error_type == "TimeoutError"
    assert failed.duration_ms >= 0
    assert failed.status == "error"
    # 失败没有被记成完成
    assert collector.of(EventType.MODEL_REQUEST_COMPLETED) == []
    assert agent.last_summary.stop_reason == "timeout"


def test_slow_request_within_deadline_is_still_failed():
    """没到 deadline 的接口错误：failed 之后是 run_failed，不是 stopped。"""
    clock = Clock()
    collector = Collector()
    agent, _ = _agent(
        [TimeoutError("网络抖动")],
        timeout_seconds=10.0,
        on_event=collector,
        clock=clock,
        request_cost=2.0,  # 2 秒 < 10 秒，没到点
    )

    with pytest.raises(TimeoutError, match="网络抖动"):
        agent.run("问一句")

    assert collector.types[-1] == "run_failed"
    assert collector.types[-2] == "model_request_failed"
    assert agent.last_summary.status == "failed"


def test_request_error_without_timeout_is_still_failed():
    """D. 普通 API 异常：started → failed → run_failed，不能被误判成超时。"""
    collector = Collector()
    agent, _ = _agent([TimeoutError("网络抖动")], on_event=collector)

    with pytest.raises(TimeoutError, match="网络抖动"):
        agent.run("问一句")

    assert collector.types == [
        "run_started",
        "model_request_started",
        "model_request_failed",
        "run_failed",
    ]
    failed = collector.of(EventType.MODEL_REQUEST_FAILED)[0]
    assert failed.failure_stage == "provider_request"
    assert failed.error_type == "TimeoutError"
    assert agent.last_summary.status == "failed"


def test_timeout_before_request_starts_emits_neither_started_nor_failed():
    """C. 请求开始前就超时：不发 model_request_started，也不发 model_request_failed。"""
    collector = Collector()
    agent, client = _agent(
        [_Message(content="不该被请求")],
        timeout_seconds=1.0,
        on_event=collector,
        clock=JumpClock(first=0.0, after=100.0),
    )

    with pytest.raises(AgentStopError) as excinfo:
        agent.run("太晚了")

    assert excinfo.value.reason is StopReason.TIMEOUT
    assert collector.types == ["run_started", "run_stopped"]
    # 请求根本没发出去
    assert client.requests == 0


# ---------- CLI 报告 ----------


def _load_cli():
    path = Path(__file__).resolve().parents[1] / "scripts" / "ask_agent.py"
    spec = importlib.util.spec_from_file_location("filepilot_ask_agent_runtime", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_cli_reports_stopped_run(capsys):
    cli = _load_cli()
    agent, _ = _agent(
        [
            _tool_round(("call_1", "tool_0", "{}"), ("call_2", "tool_0", "{}")),
            _tool_round(("call_3", "tool_0", "{}")),
        ],
        max_tool_calls=2,
    )

    with pytest.raises(AgentStopError) as excinfo:
        agent.run("帮我分析整个资料库")

    cli.report_run(agent, None, excinfo.value)

    output = capsys.readouterr().out
    assert "--- Agent Runtime ---" in output
    assert "Status: stopped" in output
    assert "Stop Reason: tool_budget_exhausted" in output
    assert "Steps: 2 / 6" in output
    assert "Tool Calls: 2 / 2" in output
    assert "Tool Calls Completed: 2" in output
    assert "Elapsed: " in output
    assert "Trace: disabled" in output
    # 停止必须带警告，不能让人以为这是完整结果
    assert "工具调用预算耗尽" in output
    assert "当前结果不保证完整" in output


def test_cli_reports_completed_run_without_warnings(capsys):
    cli = _load_cli()
    agent, _ = _agent([_Message(content="六个文件")])

    agent.run("有多少文件")
    cli.report_run(agent, None, None)

    output = capsys.readouterr().out
    assert "Status: completed" in output
    assert "Stop Reason: -" in output
    assert "Steps: 1 / 6" in output
    assert "Tool Calls: 0 / 20" in output
    assert "Warnings:\n  (无)" in output


def test_cli_exit_codes():
    """0 完成 / 1 失败 / 3 主动停止；2 留给 argparse。"""
    cli = _load_cli()

    assert cli.exit_code_for(None) == 0
    assert cli.exit_code_for(AgentStopError(StopReason.TIMEOUT)) == 3
    assert cli.exit_code_for(RuntimeError("炸了")) == 1
    # 三个码互不相同，CI 才能区分
    assert len({cli.EXIT_COMPLETED, cli.EXIT_FAILED, cli.EXIT_USAGE, cli.EXIT_STOPPED}) == 4


def test_cli_argparse_error_keeps_exit_code_2(capsys):
    cli = _load_cli()

    with pytest.raises(SystemExit) as excinfo:
        cli.build_parser().parse_args(["--max-steps", "abc"])

    assert excinfo.value.code == 2
    assert "invalid int value" in capsys.readouterr().err


def test_cli_main_exits_3_on_stop(monkeypatch, capsys):
    """真实走一遍 main：停止时进程退出码必须是 3，报告不能丢。"""
    cli = _load_cli()
    agent, _ = _agent(
        [_tool_round(("call_1", "tool_0", "{}"), ("call_2", "tool_0", "{}"))],
        max_tool_calls=1,
    )
    monkeypatch.setattr(cli, "load_llm", lambda: ("fake-model", object()))
    monkeypatch.setattr(cli, "build_registry", lambda workspace: FakeRegistry())
    monkeypatch.setattr(cli, "Agent", lambda *a, **kw: agent)
    monkeypatch.setattr(
        "sys.argv",
        [
            "ask_agent.py",
            "--workspace",
            "demo",
            "--max-tool-calls",
            "1",
            "--no-trace",
            "扫一下",
        ],
    )

    with pytest.raises(SystemExit) as excinfo:
        cli.main()

    assert excinfo.value.code == 3
    assert "Status: stopped" in capsys.readouterr().out
