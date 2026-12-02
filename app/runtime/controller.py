"""运行控制器：把预算、重复检测和停止决策绑在一处。

它不做 IO、不碰文件、不认识 JSONL——需要停机时就抛 AgentStopError，
由调用方（Phase 4 的 Agent.run）决定发哪个事件、怎么告诉用户。

三个检查点的职责划分：
- before_model_request：这一步还发不发得出去？
- before_tool_batch：这一批工具整体有没有资源？
- before_tool_call：逐个工具真正开始执行前的准入 + 重复检测

预算记账口径：批次入口只"查"不"扣"，每个工具在真正开始执行前才占一个额度。
于是 tool_calls_used 恒等于"已经获得执行许可的工具数"——
中途超时或异常停下时，不会把还没启动的工具算进去。

三个检查点的判定顺序统一为 timeout → step budget → tool budget：
同一时刻有多条预算同时到线时，停止原因必须是确定的，
否则同一份代码在不同机器上会报出不同的 reason，日志就没法比较了。
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any, Callable

from app.runtime.budget import RunBudget, RunLimits
from app.runtime.exceptions import AgentStopError, StopReason

# 三种运行状态，和 run_completed / run_failed / run_stopped 三个事件一一对应
STATUS_RUNNING = "running"
STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"
STATUS_STOPPED = "stopped"

# 告警最多留这么多条。重复调用可能刷屏，而报告只需要"有这回事"
MAX_WARNINGS = 10


def canonical_arguments(arguments: Any) -> str:
    """把工具参数归一化成可比较的字符串，用于判断"是不是同一个调用"。

    - dict / 合法 JSON 字符串：解析后按 key 排序重新序列化，
      于是 {"a":1,"b":2} 和 {"b":2,"a":1} 被视为同一次调用；
    - 非法 JSON：原样返回。模型给出坏 JSON 很常见，这时候也不能让检测崩掉；
    - None / 空串：统一成空串。
    """
    if arguments is None:
        return ""

    if isinstance(arguments, dict):
        return json.dumps(
            arguments, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )

    text = arguments.strip() if isinstance(arguments, str) else str(arguments)
    if not text:
        return ""

    try:
        parsed = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return text

    return json.dumps(parsed, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def call_key(tool_name: str, arguments: Any) -> str:
    """重复调用的判定键：工具名 + 归一化参数。

    用 \\x00 分隔，避免 "a" + "bc" 和 "ab" + "c" 拼出同一个键。
    """
    return f"{tool_name}\x00{canonical_arguments(arguments)}"


@dataclass(frozen=True)
class RunSummary:
    """停止或结束时的一份对账快照。

    故意不放进 AgentResult：AgentResult 是"任务的产物"，
    这里是"运行的账本"，混在一起会让产物结构随管控需求反复变动。
    """

    run_id: str | None
    status: str
    stop_reason: str | None
    steps_used: int
    max_steps: int
    tool_calls_used: int
    max_tool_calls: int
    elapsed_seconds: float
    timeout_seconds: float | None = None
    tool_calls_completed: int = 0
    repeat_count: int = 0
    warnings: tuple[str, ...] = ()

    @property
    def stopped(self) -> bool:
        return self.status == STATUS_STOPPED

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "status": self.status,
            "stop_reason": self.stop_reason,
            "steps_used": self.steps_used,
            "max_steps": self.max_steps,
            "tool_calls_used": self.tool_calls_used,
            "max_tool_calls": self.max_tool_calls,
            "elapsed_seconds": round(self.elapsed_seconds, 3),
            "timeout_seconds": self.timeout_seconds,
            "tool_calls_completed": self.tool_calls_completed,
            "repeat_count": self.repeat_count,
            "warnings": list(self.warnings),
        }


class RunController:
    """一次运行的检查点。每次 run 建一个，不要跨 run 复用。"""

    def __init__(
        self,
        limits: RunLimits | None = None,
        *,
        run_id: str | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._limits = limits or RunLimits()
        self._run_id = run_id
        self._budget = RunBudget(self._limits, clock=clock)

        self._call_counts: dict[str, int] = {}
        self._warnings: list[str] = []
        self._repeat_count = 0
        self._tool_calls_completed = 0
        self._last_step = 0
        self._summary: RunSummary | None = None

    # ---------- 只读视图 ----------

    @property
    def budget(self) -> RunBudget:
        return self._budget

    @property
    def limits(self) -> RunLimits:
        return self._limits

    @property
    def run_id(self) -> str | None:
        return self._run_id

    @property
    def warnings(self) -> tuple[str, ...]:
        return tuple(self._warnings)

    @property
    def repeat_count(self) -> int:
        return self._repeat_count

    @property
    def summary(self) -> RunSummary:
        """已结束则返回结束快照，否则给一份"运行中"的实时快照。"""
        if self._summary is not None:
            return self._summary
        return self._build_summary(STATUS_RUNNING, None)

    # ---------- 检查点 ----------

    def before_model_request(self, step: int) -> None:
        """发请求前的准入。先看时间，再看步数。

        顺序有讲究：如果同时超时又用完步数，报"超时"更接近事实——
        时间是外部约束，步数是内部配额，先说外部的那条。
        """
        if self._budget.timed_out():
            raise self._stop(StopReason.TIMEOUT)
        if not self._budget.try_reserve_step():
            raise self._stop(
                StopReason.STEP_BUDGET_EXHAUSTED,
                # 沿用既有文案，Phase 4 接入后老测试的匹配串不用改
                message=(
                    f"超过最大步数 {self._limits.max_steps}，"
                    "模型仍在请求工具，已终止"
                ),
            )
        self._last_step = step

    def before_tool_batch(self, count: int) -> int:
        """一整批 tool_calls 的准入，返回放行数量。

        只做检查，不动账：额度留给 before_tool_call 逐个扣。
        如果这里先扣满，中途超时或异常停下时，
        没启动的工具也会被算成"已使用"，CLI 上的 10/10 就是假的。

        不足整批仍然整批拒绝：此时一个工具都还没执行，
        日志里不会出现"已开始但没结束"的悬空记录。
        """
        if isinstance(count, bool) or not isinstance(count, int):
            raise TypeError("count 必须是整数")
        if count < 0:
            raise ValueError("count 不能为负数")

        if count == 0:
            return 0

        if self._budget.timed_out():
            raise self._stop(StopReason.TIMEOUT)

        # 最后一轮模型请求：这批工具的结果永远没有下一次请求来消费
        self._require_followup_request()

        if not self._budget.can_admit_tool_batch(count):
            raise self._stop(
                StopReason.TOOL_BUDGET_EXHAUSTED,
                message=(
                    f"工具调用预算耗尽（剩余 {self._budget.remaining_tool_calls} 次），"
                    f"本批次需要 {count} 次，整批未执行，已停止"
                ),
            )

        return count

    def check_deadline(self) -> None:
        """请求刚返回时的截止复查。

        为什么需要额外一个检查点：超时原本只在"开始下一件事"之前判断，
        于是最后一次请求即便跑了 90 秒（预算 60），只要它返回的是文本，
        流程就直接收尾成 completed——时间预算对最后一步形同虚设。

        这个方法只回答"现在已经到点了吗"，不碰计数、不看步数：
        请求确实发出去了、结果也确实拿到了，账已经记完，只是不该再往前走。
        """
        if self._budget.timed_out():
            raise self._stop(StopReason.TIMEOUT)

    def before_tool_call(self, tool_name: str, arguments: Any = None) -> int:
        """单个工具开始执行前的准入，返回这是第几次相同调用。

        顺序固定为 timeout → step budget → tool budget，理由见模块 docstring。

        预算在这里才真正扣：执行失败也算消耗（时间已经花掉，重试仍要占额度），
        但工具根本没启动就抛错时不扣——这正是上面"只查不扣"要保住的性质。

        返回值 >= 2 说明重复。第一版只告警，不拦截：
        重复调用有时是模型在自我纠正，直接拒绝会让它彻底失去纠错机会。
        """
        if self._budget.timed_out():
            raise self._stop(StopReason.TIMEOUT)

        # 兜底：万一调用方跳过了批次预检，也不能让工具白跑一趟
        self._require_followup_request()

        if not self._budget.try_reserve_tool_call():
            raise self._stop(
                StopReason.TOOL_BUDGET_EXHAUSTED,
                message=(
                    f"工具调用预算耗尽（{self._budget.tool_calls_used}/"
                    f"{self._limits.max_tool_calls}），已停止"
                ),
            )

        key = call_key(tool_name, arguments)
        count = self._call_counts.get(key, 0) + 1
        self._call_counts[key] = count

        if count >= 2:
            self._repeat_count += 1
            self._warn(f"工具 {tool_name} 以相同参数被重复调用（第 {count} 次）")

        return count

    def note_tool_done(self) -> int:
        """一次工具执行结束（无论成功失败）。返回已完成次数。

        只做统计，不做判断：预算在预留时就已经扣掉了，
        执行失败也一样花掉了时间，不该退额度。
        """
        self._tool_calls_completed += 1
        return self._tool_calls_completed

    def finish(
        self,
        status: str = STATUS_COMPLETED,
        stop_reason: StopReason | str | None = None,
    ) -> RunSummary:
        """收尾并冻结快照。可重复调用，后一次不会覆盖已冻结的结果。"""
        if self._summary is not None:
            return self._summary

        if status not in (STATUS_COMPLETED, STATUS_FAILED, STATUS_STOPPED):
            raise ValueError(f"未知的运行状态: {status}")

        reason_value = (
            StopReason(stop_reason).value if stop_reason is not None else None
        )
        self._summary = self._build_summary(status, reason_value)
        return self._summary

    # ---------- 内部 ----------

    def _require_followup_request(self) -> None:
        """本批工具的结果必须还有一次模型请求来消费。

        这是最容易被漏掉的一条：`for step in range(1, max_steps + 1)` 跑完最后
        一轮后，只要那一轮返回了 tool_calls，工具照样会被执行——可结果永远不会
        回到模型（没有下一次请求了）。
        读操作只是白跑；等接入 move_file / delete_file 这类写操作，
        就是"产生了副作用、却没人看结果"，必须在这里拦死。

        消息里保留既有的"超过最大步数 N"文案，同时说清真正的原因，
        免得用户以为是模型在死循环。
        """
        if self._budget.remaining_steps > 0:
            return
        raise self._stop(
            StopReason.STEP_BUDGET_EXHAUSTED,
            message=(
                f"超过最大步数 {self._limits.max_steps}，"
                "本次工具调用的结果没有后续模型请求可以消费，已终止"
            ),
        )

    def _stop(
        self,
        reason: StopReason,
        *,
        message: str | None = None,
    ) -> AgentStopError:
        """构造停止异常，并顺手冻结一份 stopped 快照。"""
        summary = self._build_summary(STATUS_STOPPED, reason.value)
        self._summary = summary
        return AgentStopError(reason, summary, message)

    def _warn(self, message: str) -> None:
        # repeat_count 记全量，warnings 只留前几条，避免刷屏
        if len(self._warnings) < MAX_WARNINGS:
            self._warnings.append(message)

    def _build_summary(self, status: str, stop_reason: str | None) -> RunSummary:
        return RunSummary(
            run_id=self._run_id,
            status=status,
            stop_reason=stop_reason,
            steps_used=self._budget.steps_used,
            max_steps=self._limits.max_steps,
            tool_calls_used=self._budget.tool_calls_used,
            max_tool_calls=self._limits.max_tool_calls,
            elapsed_seconds=self._budget.elapsed_seconds(),
            timeout_seconds=self._limits.timeout_seconds,
            tool_calls_completed=self._tool_calls_completed,
            repeat_count=self._repeat_count,
            warnings=tuple(self._warnings),
        )
