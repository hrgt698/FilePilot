"""RunBudget 的单元测试。

全部用假时钟，不 sleep、不看真实时间——超时是最容易出现"偶尔失败"的地方，
把它变成纯算术才不会在 CI 上随机红。
"""

import pytest

from app.runtime.budget import RunBudget, RunLimits


class FakeClock:
    """可手动推进的单调时钟。"""

    def __init__(self, start: float = 0.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


# ---------- RunLimits 校验 ----------


def test_defaults_are_sane():
    limits = RunLimits()

    assert limits.max_steps >= 1
    assert limits.max_tool_calls >= 0
    assert limits.timeout_seconds is None


@pytest.mark.parametrize("bad_steps", [0, -1])
def test_max_steps_must_be_positive(bad_steps):
    with pytest.raises(ValueError, match="max_steps"):
        RunLimits(max_steps=bad_steps)


def test_max_tool_calls_zero_is_allowed():
    # 0 是合法值：表示"一个工具都不许调"，不是配置错误
    assert RunLimits(max_tool_calls=0).max_tool_calls == 0


def test_negative_tool_calls_rejected():
    with pytest.raises(ValueError, match="max_tool_calls"):
        RunLimits(max_tool_calls=-1)


def test_bool_is_not_an_int_here():
    with pytest.raises(TypeError):
        RunLimits(max_steps=True)


@pytest.mark.parametrize("bad_timeout", [0, -5])
def test_timeout_must_be_positive(bad_timeout):
    with pytest.raises(ValueError, match="timeout_seconds"):
        RunLimits(timeout_seconds=bad_timeout)


def test_timeout_rejects_non_number():
    with pytest.raises(TypeError, match="timeout_seconds"):
        RunLimits(timeout_seconds="60")


# ---------- 计数 ----------


def test_initial_state():
    budget = RunBudget(RunLimits(max_steps=3, max_tool_calls=5))

    assert budget.steps_used == 0
    assert budget.tool_calls_used == 0
    assert budget.remaining_steps == 3
    assert budget.remaining_tool_calls == 5


def test_steps_reserve_up_to_limit_then_refuse():
    budget = RunBudget(RunLimits(max_steps=2))

    assert budget.try_reserve_step() is True
    assert budget.try_reserve_step() is True
    # 第三次不再扣，也不越界
    assert budget.try_reserve_step() is False
    assert budget.steps_used == 2
    assert budget.remaining_steps == 0
    assert budget.steps_exhausted() is True


def test_tool_batch_all_or_nothing():
    budget = RunBudget(RunLimits(max_steps=1, max_tool_calls=5))

    assert budget.reserve_tool_batch(3) is True
    assert budget.tool_calls_used == 3
    # 只剩 2 个额度，要 3 个 → 整批拒绝，且计数不动
    assert budget.reserve_tool_batch(3) is False
    assert budget.tool_calls_used == 3


def test_tool_batch_exact_fit_is_admitted():
    budget = RunBudget(RunLimits(max_steps=1, max_tool_calls=3))

    assert budget.reserve_tool_batch(3) is True
    assert budget.remaining_tool_calls == 0
    assert budget.tool_calls_exhausted() is True


def test_empty_batch_is_always_admitted():
    budget = RunBudget(RunLimits(max_steps=1, max_tool_calls=0))

    assert budget.can_admit_tool_batch(0) is True
    assert budget.reserve_tool_batch(0) is True
    assert budget.tool_calls_used == 0


def test_single_tool_reservation():
    budget = RunBudget(RunLimits(max_steps=1, max_tool_calls=2))

    assert budget.try_reserve_tool_call() is True
    assert budget.try_reserve_tool_call() is True
    assert budget.try_reserve_tool_call() is False
    assert budget.tool_calls_used == 2


def test_negative_batch_rejected():
    budget = RunBudget()

    with pytest.raises(ValueError):
        budget.reserve_tool_batch(-1)


# ---------- 时钟 ----------


def test_no_timeout_never_expires():
    clock = FakeClock()
    budget = RunBudget(RunLimits(timeout_seconds=None), clock=clock)

    clock.advance(10_000)

    assert budget.timed_out() is False
    assert budget.remaining_seconds() is None
    assert budget.deadline is None


def test_timeout_boundary_is_inclusive():
    clock = FakeClock(start=100.0)
    budget = RunBudget(RunLimits(timeout_seconds=10), clock=clock)

    clock.advance(9.999)
    assert budget.timed_out() is False

    clock.advance(0.001)  # 正好到 10 秒
    assert budget.timed_out() is True


def test_remaining_seconds_clamps_at_zero():
    clock = FakeClock()
    budget = RunBudget(RunLimits(timeout_seconds=5), clock=clock)

    assert budget.remaining_seconds() == pytest.approx(5.0)
    clock.advance(3)
    assert budget.remaining_seconds() == pytest.approx(2.0)
    clock.advance(100)
    assert budget.remaining_seconds() == 0.0


def test_elapsed_uses_injected_clock():
    clock = FakeClock(start=50.0)
    budget = RunBudget(RunLimits(timeout_seconds=30), clock=clock)

    clock.advance(12.5)

    assert budget.elapsed_seconds() == pytest.approx(12.5)


def test_deadline_is_computed_once():
    clock = FakeClock(start=0.0)
    budget = RunBudget(RunLimits(timeout_seconds=10), clock=clock)

    deadline = budget.deadline
    clock.advance(4)

    # 推进时钟不会挪动截止点，否则永远也超不了时
    assert budget.deadline == deadline
