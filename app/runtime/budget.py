"""运行预算：只做计数和时钟，不做策略、不认识事件、不抛业务异常。

为什么把预算单独拆出来：
"还能跑几步""还能调几次工具""距离超时还有多久"是三个纯算术问题，
和"超了以后该发什么事件、该怎么收尾"是两件事。
混在一个类里，测试就得同时准备假时钟、假事件出口和假注册中心；
拆开之后，预算这一层可以完全用假时钟单测，不需要任何旁路依赖。

这一层刻意不抛 AgentStopError：它只回答"能不能"，由 controller 决定
"不能"时该说什么话、记什么事。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Callable

# 保守默认值。接入 Agent 时应由 Agent.max_steps 显式构造 RunLimits，
# 而不是依赖这里的数字，避免两处默认值各走各的。
DEFAULT_MAX_STEPS = 6
DEFAULT_MAX_TOOL_CALLS = 20


def _require_int(name: str, value: object, *, minimum: int) -> None:
    # bool 是 int 的子类，True 会被当成 1 混过去，必须挡掉
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} 必须是整数")
    if value < minimum:
        raise ValueError(f"{name} 不能小于 {minimum}")


@dataclass(frozen=True)
class RunLimits:
    """一次运行的三条硬边界。None 表示该项不限制。"""

    max_steps: int = DEFAULT_MAX_STEPS
    max_tool_calls: int = DEFAULT_MAX_TOOL_CALLS
    timeout_seconds: float | None = None

    def __post_init__(self) -> None:
        _require_int("max_steps", self.max_steps, minimum=1)
        _require_int("max_tool_calls", self.max_tool_calls, minimum=0)

        if self.timeout_seconds is None:
            return
        if isinstance(self.timeout_seconds, bool) or not isinstance(
            self.timeout_seconds, (int, float)
        ):
            raise TypeError("timeout_seconds 必须是数字或 None")
        if self.timeout_seconds <= 0:
            # 0 秒不是一个"很小的超时"，而是"立即失败"，几乎没有使用场景，
            # 想要不限制请传 None
            raise ValueError("timeout_seconds 必须大于 0，不限制请用 None")


class RunBudget:
    """一次运行的预算账本。

    clock 可注入：超时是唯一涉及真实时间的判断，注入假时钟才能把
    "跑到第 58 秒还没超时、第 61 秒超时"写成确定性测试。
    默认用 time.monotonic()——它只保证单调，不受系统改时间影响；
    需要高分辨率时长统计的地方才用 perf_counter。
    """

    def __init__(
        self,
        limits: RunLimits | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._limits = limits or RunLimits()
        self._clock = clock

        self._started_at = clock()
        # 截止时刻只算一次。每步做 "deadline -= elapsed" 会累积误差，
        # 而且漏减一次就永久漂移。
        self._deadline = (
            self._started_at + self._limits.timeout_seconds
            if self._limits.timeout_seconds is not None
            else None
        )

        self._steps_used = 0
        self._tool_calls_used = 0

    # ---------- 只读视图 ----------

    @property
    def limits(self) -> RunLimits:
        return self._limits

    @property
    def steps_used(self) -> int:
        return self._steps_used

    @property
    def tool_calls_used(self) -> int:
        return self._tool_calls_used

    @property
    def remaining_steps(self) -> int:
        return max(0, self._limits.max_steps - self._steps_used)

    @property
    def remaining_tool_calls(self) -> int:
        return max(0, self._limits.max_tool_calls - self._tool_calls_used)

    @property
    def started_at(self) -> float:
        return self._started_at

    @property
    def deadline(self) -> float | None:
        return self._deadline

    def elapsed_seconds(self) -> float:
        return max(0.0, self._clock() - self._started_at)

    def remaining_seconds(self) -> float | None:
        """距离超时还有多久；未设置超时返回 None。已越线夹到 0。"""
        if self._deadline is None:
            return None
        return max(0.0, self._deadline - self._clock())

    # ---------- 判定 ----------

    def steps_exhausted(self) -> bool:
        return self._steps_used >= self._limits.max_steps

    def tool_calls_exhausted(self) -> bool:
        return self._tool_calls_used >= self._limits.max_tool_calls

    def timed_out(self) -> bool:
        if self._deadline is None:
            return False
        return self._clock() >= self._deadline

    # ---------- 预留 ----------

    def try_reserve_step(self) -> bool:
        """为一次模型请求预占一步。已到上限返回 False，且不改变计数。"""
        if self.steps_exhausted():
            return False
        self._steps_used += 1
        return True

    def can_admit_tool_batch(self, count: int) -> bool:
        """整批能否准入。count 为 0 视为空批次，永远放行。"""
        if isinstance(count, bool) or not isinstance(count, int):
            raise TypeError("count 必须是整数")
        if count < 0:
            raise ValueError("count 不能为负数")
        return self.remaining_tool_calls >= count

    def reserve_tool_batch(self, count: int) -> bool:
        """整批预留：要么全拿到，要么一个都不占。

        注意：RunController 目前**不使用**它。批次入口只做 `can_admit_tool_batch`
        检查，额度由 `try_reserve_tool_call` 逐条扣——一次性预扣会把还没启动的
        工具算成"已使用"，中途超时或异常停下时统计就失真了。
        这个方法保留给将来的并行 Tool Runner（那时需要先整批锁额度），
        以及本阶段的单元测试。
        """
        if not self.can_admit_tool_batch(count):
            return False
        self._tool_calls_used += count
        return True

    def try_reserve_tool_call(self) -> bool:
        """单次预留：没有批次预检、逐个调用时使用。"""
        return self.reserve_tool_batch(1)
