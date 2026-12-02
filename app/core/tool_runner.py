"""把模型返回的 tool_calls 逐个执行，并组织成 role="tool" 消息。

为什么单独放一个模块，而不是塞进 ToolRegistry：
Registry 是协议无关的（它只认"名字 + 参数"），
"role": "tool" / "tool_call_id" 这套结构是 OpenAI / DeepSeek 的消息协议。
把协议格式留在 Registry 里，以后换协议就得改核心类。

执行顺序（每一轮 tool_calls）：
    批次准入 → 逐个：单次准入 → TOOL_STARTED → execute → TOOL_COMPLETED/FAILED → note_tool_done
两条硬约束：
1. 准入必须发生在 TOOL_STARTED 之前。放在之后，一旦被拒就会留下
   "有 started 没 ended" 的悬空记录，日志自己都圆不上。
2. 预算是逐条扣的，批次准入只查不扣。这样 tool_calls_used 才等于
   "真正获得执行许可的数量"，中途超时不会把没启动的工具算进去。
"""

from __future__ import annotations

import json
import time
from typing import Any, Iterable, Protocol

from app.core.tool_registry import ToolRegistry
from app.runtime.events import EventType, elapsed_ms


class EventSink(Protocol):
    """事件出口的最小协议：能 emit 就行。

    这里刻意只要求一个方法，而不是要求 EventDispatcher 类型：
    Tool Runner 不该认识"事件从哪来"，测试里塞个列表收集器也应当能用。
    run_id / sequence 由传入的实现持有——Runner 自己绝不造 EventFactory。
    """

    def emit(self, event_type: EventType | str, **fields: Any) -> Any: ...


class ToolGuard(Protocol):
    """执行前的准入协议（由 RunController 实现）。

    同样只要求结构匹配：Runner 不认识预算细节，只负责"问一句、照办"。
    """

    def before_tool_batch(self, count: int) -> int: ...

    def before_tool_call(self, tool_name: str, arguments: Any = None) -> int: ...

    def note_tool_done(self) -> int: ...


def _is_success(envelope: Any) -> bool:
    """工具成功的唯一判据：信封里 ok 明确为 True。

    registry.execute() 承诺不抛异常，失败会变成 {"ok": False, ...}。
    所以"有没有抛异常"根本不足以判断成败，必须看 ok。
    """
    return isinstance(envelope, dict) and envelope.get("ok") is True


def run_tool_calls(
    registry: ToolRegistry,
    tool_calls: Iterable[Any],
    *,
    events: EventSink | None = None,
    step: int | None = None,
    controller: ToolGuard | None = None,
) -> list[dict[str, Any]]:
    """按模型给出的顺序逐个执行工具，返回可直接追加到 messages 的 tool 消息。

    同一轮响应里的多个 tool_calls 是"模型同时提出的请求"，
    不代表 Python 侧已经并行执行。这里一律串行：
    - 顺序确定，模型看到的 tool_call_id 与它发出的顺序一致
    - 目前只有只读的 scan_directory，串行的代价可以忽略
    - 以后接入 move_file / delete_file 这类写操作时，串行 + 明确顺序是安全前提，
      并行执行会带来同目录冲突、覆盖、删除顺序等竞态问题

    arguments 原样交给 registry.execute：
    它已经能处理 JSON 字符串，也把非法 JSON 转成失败信封，
    所以这里不需要再包一层 try/except。

    events / controller 都是可选的：都不传时行为与 Phase 2 完全一致。
    传了 controller 就等于接受预算管控——批次或单次准入不过时，
    它抛出的 AgentStopError 会原样冒出去，交给 Agent.run 收尾。
    """
    # 先物化成 list：批次准入要数个数，而 Iterable 不保证有 __len__
    calls = list(tool_calls)

    if controller is not None and calls:
        # 整批只查不扣；不够就整批拒绝，此时一个 TOOL_STARTED 都还没发
        controller.before_tool_batch(len(calls))

    messages: list[dict[str, Any]] = []

    for call in calls:
        name = call.function.name
        call_id = call.id

        repeat_count: int | None = None
        if controller is not None:
            # 必须在 TOOL_STARTED 之前：拒绝时不能留下悬空的 started
            repeat_count = controller.before_tool_call(name, call.function.arguments)

        if events is not None:
            # 只记名字和 id。参数可能含路径、文件名，整套回显进日志没有必要
            events.emit(
                EventType.TOOL_STARTED,
                step=step,
                tool_name=name,
                tool_call_id=call_id,
                # 第一次调用不写这个字段；重复时带上第几次，便于回放
                repeat_count=repeat_count if repeat_count and repeat_count >= 2 else None,
            )

        started_at = time.perf_counter()
        try:
            envelope = registry.execute(name, call.function.arguments)
        except BaseException as exc:
            # registry.execute 理论上不会抛，但换上别的实现就说不准了。
            # 记一笔再原样抛出，不改变原有"异常向上冒"的行为。
            if events is not None:
                events.emit(
                    EventType.TOOL_FAILED,
                    step=step,
                    tool_name=name,
                    tool_call_id=call_id,
                    status="error",
                    duration_ms=elapsed_ms(started_at),
                    error_type=type(exc).__name__,
                )
            raise
        finally:
            # 执行生命周期结束就记一次，成功失败都算。
            # 放在 finally：异常路径也不会漏记，否则 used 会永远大于 completed。
            if controller is not None:
                controller.note_tool_done()

        if events is not None:
            ok = _is_success(envelope)
            events.emit(
                EventType.TOOL_COMPLETED if ok else EventType.TOOL_FAILED,
                step=step,
                tool_name=name,
                tool_call_id=call_id,
                status="ok" if ok else "error",
                duration_ms=elapsed_ms(started_at),
                # 失败时带上信封里的异常类名（如 FileNotFoundError），便于按类型统计
                error_type=None if ok else str(envelope.get("error") or "ToolError"),
            )

        messages.append(
            {
                "role": "tool",
                "tool_call_id": call_id,
                "content": json.dumps(envelope, ensure_ascii=False),
            }
        )

    return messages
