"""RunController 的单元测试。

重点在三件容易出错的事：
1. 批次准入必须是"整批"，不能变成"能做几个做几个"；
2. 批次占了额度后，逐条调用不能再扣一次（双重扣费）；
3. 重复调用只告警，不能真的把执行拦住。
"""

import json

import pytest

from app.agent.agent import AgentLoopError
from app.runtime.budget import RunLimits
from app.runtime.controller import (
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_RUNNING,
    STATUS_STOPPED,
    RunController,
    call_key,
    canonical_arguments,
)
from app.runtime.exceptions import AgentStopError, StopReason


class FakeClock:
    def __init__(self, start: float = 0.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _controller(**limits) -> RunController:
    clock = FakeClock()
    return RunController(RunLimits(**limits), run_id="run_test-1", clock=clock)


# ---------- 模型请求 ----------


def test_model_requests_consume_steps():
    controller = _controller(max_steps=3, max_tool_calls=5)

    for step in (1, 2, 3):
        controller.before_model_request(step)

    assert controller.budget.steps_used == 3
    assert controller.budget.remaining_steps == 0


def test_step_budget_exhaustion_raises_stop():
    controller = _controller(max_steps=2, max_tool_calls=5)
    controller.before_model_request(1)
    controller.before_model_request(2)

    with pytest.raises(AgentStopError) as info:
        controller.before_model_request(3)

    assert info.value.reason is StopReason.STEP_BUDGET_EXHAUSTED
    # 沿用既有文案，Phase 4 接入时老测试的匹配串不用改
    assert "超过最大步数 2" in str(info.value)
    assert info.value.summary.status == STATUS_STOPPED
    assert info.value.summary.steps_used == 2


def test_timeout_takes_precedence_over_step_budget():
    clock = FakeClock()
    controller = RunController(
        RunLimits(max_steps=1, max_tool_calls=5, timeout_seconds=10), clock=clock
    )
    controller.before_model_request(1)

    clock.advance(11)

    # 步数和时间都到线了，报"超时"更接近事实
    with pytest.raises(AgentStopError) as info:
        controller.before_model_request(2)
    assert info.value.reason is StopReason.TIMEOUT


# ---------- 工具批次 ----------


def test_batch_is_admitted_when_budget_is_enough():
    controller = _controller(max_steps=2, max_tool_calls=5)

    assert controller.before_tool_batch(3) == 3
    # 准入只查不扣：此刻一个工具都还没开始，额度必须还是 0
    assert controller.budget.tool_calls_used == 0

    for _ in range(3):
        controller.before_tool_call("scan_directory", {"directory": "."})

    # 逐个真正开始执行后才记账
    assert controller.budget.tool_calls_used == 3


def test_batch_is_rejected_whole_when_budget_is_short():
    controller = _controller(max_steps=2, max_tool_calls=2)

    with pytest.raises(AgentStopError) as info:
        controller.before_tool_batch(3)

    assert info.value.reason is StopReason.TOOL_BUDGET_EXHAUSTED
    # 关键：整批拒绝时一个额度都不能扣
    assert controller.budget.tool_calls_used == 0
    assert "整批未执行" in str(info.value)


def test_batch_check_and_per_call_reservation_do_not_double_count():
    """批次只做准入检查，逐条执行时每条扣一个，总共正好 3 个。"""
    controller = _controller(max_steps=2, max_tool_calls=5)
    controller.before_tool_batch(3)

    for _ in range(3):
        controller.before_tool_call("scan_directory", {"directory": "."})

    assert controller.budget.tool_calls_used == 3


def test_calls_beyond_admitted_batch_are_still_guarded():
    controller = _controller(max_steps=2, max_tool_calls=3)
    controller.before_tool_batch(2)

    controller.before_tool_call("a", {})
    controller.before_tool_call("b", {})
    # 第 3 次走单次预留，刚好用掉最后一个额度
    controller.before_tool_call("c", {})

    with pytest.raises(AgentStopError) as info:
        controller.before_tool_call("d", {})
    assert info.value.reason is StopReason.TOOL_BUDGET_EXHAUSTED
    assert controller.budget.tool_calls_used == 3


def test_failed_tool_still_consumes_budget():
    """执行失败也花掉了时间，额度不退；但它不计入 completed。"""
    controller = _controller(max_steps=2, max_tool_calls=2)
    controller.before_tool_batch(1)
    controller.before_tool_call("scan_directory", {"directory": "."})
    # 这里模拟 execute 抛错：不调用 note_tool_done()

    assert controller.budget.tool_calls_used == 1
    assert controller.summary.tool_calls_completed == 0


def test_single_reservation_without_batch():
    controller = _controller(max_steps=1, max_tool_calls=1)

    controller.before_tool_call("scan_directory", {"directory": "."})

    with pytest.raises(AgentStopError) as info:
        controller.before_tool_call("scan_directory", {"directory": "."})
    assert info.value.reason is StopReason.TOOL_BUDGET_EXHAUSTED


def test_zero_budget_blocks_every_tool():
    controller = _controller(max_steps=1, max_tool_calls=0)

    with pytest.raises(AgentStopError) as info:
        controller.before_tool_batch(1)
    assert info.value.reason is StopReason.TOOL_BUDGET_EXHAUSTED


def test_empty_batch_is_fine():
    controller = _controller(max_steps=1, max_tool_calls=0)

    assert controller.before_tool_batch(0) == 0
    assert controller.budget.tool_calls_used == 0


def test_timeout_blocks_tool_batch():
    clock = FakeClock()
    controller = RunController(
        RunLimits(max_steps=2, max_tool_calls=5, timeout_seconds=5), clock=clock
    )
    clock.advance(6)

    with pytest.raises(AgentStopError) as info:
        controller.before_tool_batch(1)
    assert info.value.reason is StopReason.TIMEOUT


def test_note_tool_done_counts_completions():
    controller = _controller(max_steps=1, max_tool_calls=2)

    assert controller.note_tool_done() == 1
    assert controller.note_tool_done() == 2
    # 完成计数不影响已用额度
    assert controller.budget.tool_calls_used == 0


# ---------- 最后一轮模型请求不允许再跑工具 ----------


def test_last_model_request_cannot_execute_tools():
    """两次请求都用完（max_steps=2）后，工具结果没有消费者，整批不执行。"""
    controller = _controller(max_steps=2, max_tool_calls=5)
    controller.before_model_request(1)
    controller.before_model_request(2)

    with pytest.raises(AgentStopError) as info:
        controller.before_tool_batch(2)

    assert info.value.reason is StopReason.STEP_BUDGET_EXHAUSTED
    # 既有文案要保留，同时说清真正的原因
    assert "超过最大步数 2" in str(info.value)
    assert "没有后续模型请求可以消费" in str(info.value)
    # 一个工具都没启动，额度不能动
    assert controller.budget.tool_calls_used == 0
    assert info.value.summary.tool_calls_used == 0


def test_last_model_request_blocks_single_call_too():
    """跳过批次预检直接调单个工具，也要被拦住。"""
    controller = _controller(max_steps=2, max_tool_calls=5)
    controller.before_model_request(1)
    controller.before_model_request(2)

    with pytest.raises(AgentStopError) as info:
        controller.before_tool_call("scan_directory", {"directory": "."})

    assert info.value.reason is StopReason.STEP_BUDGET_EXHAUSTED
    assert controller.budget.tool_calls_used == 0


def test_tools_are_allowed_while_a_followup_request_remains():
    controller = _controller(max_steps=2, max_tool_calls=5)
    controller.before_model_request(1)  # 还剩 1 次请求可以消费结果

    controller.before_tool_batch(2)
    controller.before_tool_call("a", {})
    controller.before_tool_call("b", {})

    assert controller.budget.tool_calls_used == 2


def test_step_budget_takes_precedence_over_tool_budget():
    """两条都到线时，报步数：结果是没人消费，比"没额度"更接近事实。"""
    controller = _controller(max_steps=1, max_tool_calls=0)
    controller.before_model_request(1)

    with pytest.raises(AgentStopError) as info:
        controller.before_tool_batch(1)

    assert info.value.reason is StopReason.STEP_BUDGET_EXHAUSTED


# ---------- 批次中途超时 ----------


def test_timeout_mid_batch_counts_only_started_tools():
    """3 个工具的批次跑到第 3 个前超时：只算 2 个已启动、2 个已完成。"""
    clock = FakeClock()
    controller = RunController(
        RunLimits(max_steps=3, max_tool_calls=5, timeout_seconds=10),
        run_id="run_timeout",
        clock=clock,
    )
    controller.before_tool_batch(3)

    started: list[str] = []
    for name in ("t1", "t2"):
        controller.before_tool_call(name, {"n": name})
        # 这一行相当于 Tool Runner 在检查通过之后才发 TOOL_STARTED
        started.append(name)
        controller.note_tool_done()

    clock.advance(11)  # 越过 deadline

    with pytest.raises(AgentStopError) as info:
        controller.before_tool_call("t3", {"n": "t3"})
    # 检查发生在 emit 之前，所以 t3 根本没有 tool_started

    assert started == ["t1", "t2"]
    assert "t3" not in started

    summary = info.value.summary
    assert info.value.reason is StopReason.TIMEOUT
    assert summary.status == STATUS_STOPPED
    assert summary.stop_reason == "timeout"
    assert summary.tool_calls_used == 2
    assert summary.tool_calls_completed == 2
    # 4 个额度没用完，不能因为批次预检就记成 3
    assert summary.max_tool_calls == 5
    assert summary.elapsed_seconds >= 11


# ---------- 重复调用检测 ----------


def test_first_call_is_not_a_repeat():
    controller = _controller()

    assert controller.before_tool_call("scan_directory", {"directory": "."}) == 1
    assert controller.repeat_count == 0
    assert controller.warnings == ()


def test_identical_call_is_detected_but_not_blocked():
    controller = _controller(max_steps=1, max_tool_calls=5)

    controller.before_tool_call("scan_directory", '{"directory": "."}')
    second = controller.before_tool_call("scan_directory", '{"directory": "."}')

    assert second == 2
    assert controller.repeat_count == 1
    assert len(controller.warnings) == 1
    assert "scan_directory" in controller.warnings[0]
    # 只告警：额度照扣，调用继续
    assert controller.budget.tool_calls_used == 2


def test_argument_key_order_does_not_matter():
    controller = _controller(max_steps=1, max_tool_calls=5)

    controller.before_tool_call("t", '{"a": 1, "b": 2}')
    second = controller.before_tool_call("t", '{"b":2,"a":1}')

    assert second == 2


def test_different_arguments_are_different_calls():
    controller = _controller(max_steps=1, max_tool_calls=5)

    controller.before_tool_call("t", '{"directory": "images"}')
    second = controller.before_tool_call("t", '{"directory": "papers"}')

    assert second == 1
    assert controller.repeat_count == 0


def test_same_arguments_different_tool_is_not_a_repeat():
    controller = _controller(max_steps=1, max_tool_calls=5)

    controller.before_tool_call("scan_directory", '{"directory": "."}')
    second = controller.before_tool_call("list_directories", '{"directory": "."}')

    assert second == 1


def test_invalid_json_does_not_crash_and_still_compares():
    controller = _controller(max_steps=1, max_tool_calls=5)

    controller.before_tool_call("t", '{"directory": ')
    second = controller.before_tool_call("t", '{"directory": ')

    assert second == 2
    assert controller.repeat_count == 1


def test_none_arguments_are_comparable():
    controller = _controller(max_steps=1, max_tool_calls=5)

    controller.before_tool_call("t", None)
    assert controller.before_tool_call("t", None) == 2
    assert controller.before_tool_call("t", "") == 3


def test_warnings_are_capped_but_count_is_complete():
    controller = _controller(max_steps=1, max_tool_calls=100)

    for _ in range(20):
        controller.before_tool_call("t", {"same": True})

    assert controller.repeat_count == 19
    assert len(controller.warnings) == 10  # MAX_WARNINGS


# ---------- 归一化函数 ----------


def test_canonical_arguments_normalizes_dict_and_json():
    assert canonical_arguments({"b": 2, "a": 1}) == canonical_arguments('{"a":1,"b":2}')


def test_canonical_arguments_keeps_broken_json_verbatim():
    assert canonical_arguments("{oops") == "{oops"


def test_call_key_distinguishes_name_and_arguments():
    assert call_key("a", "{}") != call_key("ab", "{}")


# ---------- 收尾 ----------


def test_finish_builds_summary_with_counts():
    clock = FakeClock()
    controller = RunController(
        RunLimits(max_steps=4, max_tool_calls=6), run_id="run_x", clock=clock
    )
    controller.before_model_request(1)
    controller.before_tool_batch(2)
    controller.before_tool_call("t", {})
    controller.before_tool_call("t2", {})
    # 只完成一个：已用额度 2、已完成 1，两个口径各自独立
    controller.note_tool_done()
    clock.advance(3.5)

    summary = controller.finish(STATUS_COMPLETED)

    assert summary.status == STATUS_COMPLETED
    assert summary.stop_reason is None
    assert summary.steps_used == 1
    assert summary.tool_calls_used == 2
    assert summary.tool_calls_completed == 1
    assert summary.elapsed_seconds == pytest.approx(3.5)
    assert summary.run_id == "run_x"


def test_finish_is_idempotent():
    controller = _controller(max_steps=2)

    first = controller.finish(STATUS_FAILED)
    second = controller.finish(STATUS_COMPLETED)

    assert first is second
    assert second.status == STATUS_FAILED


def test_finish_rejects_unknown_status():
    controller = _controller(max_steps=2)

    with pytest.raises(ValueError, match="未知的运行状态"):
        controller.finish("exploded")


def test_finish_accepts_stop_reason_literal():
    controller = _controller(max_steps=2)

    summary = controller.finish(STATUS_STOPPED, "timeout")

    assert summary.stop_reason == "timeout"
    assert summary.stopped is True


def test_summary_before_finish_is_a_live_snapshot():
    controller = _controller(max_steps=3, max_tool_calls=5)
    controller.before_model_request(1)

    snapshot = controller.summary

    assert snapshot.status == STATUS_RUNNING
    assert snapshot.steps_used == 1


def test_summary_to_dict_is_plain_data():
    controller = _controller(max_steps=2)
    controller.before_model_request(1)

    payload = controller.finish(STATUS_COMPLETED).to_dict()

    # 必须能直接序列化，CLI 会用它拼输出
    assert json.loads(json.dumps(payload))["steps_used"] == 1
    assert payload["warnings"] == []


# ---------- 异常语义 ----------


def test_stop_error_is_an_agent_loop_error():
    controller = _controller(max_steps=1)
    controller.before_model_request(1)

    with pytest.raises(AgentLoopError):
        controller.before_model_request(2)


def test_stop_error_carries_reason_and_summary():
    controller = _controller(max_steps=1)
    controller.before_model_request(1)

    with pytest.raises(AgentStopError) as info:
        controller.before_model_request(2)

    assert isinstance(info.value, AgentLoopError)
    assert isinstance(info.value, RuntimeError)
    assert info.value.reason is StopReason.STEP_BUDGET_EXHAUSTED
    assert info.value.reason_value == "step_budget_exhausted"
    assert info.value.summary.status == STATUS_STOPPED
    assert info.value.to_dict()["reason"] == "step_budget_exhausted"


def test_stop_reason_accepts_literal_and_rejects_unknown():
    assert AgentStopError("timeout").reason is StopReason.TIMEOUT

    with pytest.raises(ValueError):
        AgentStopError("network")


def test_stop_reason_enum_values_are_stable():
    # 这些字面量会进 JSONL，改动等于改日志格式
    assert {reason.value for reason in StopReason} == {
        "step_budget_exhausted",
        "tool_budget_exhausted",
        "timeout",
    }
