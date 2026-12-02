"""把模型返回的 tool_calls 逐个执行，并组织成 role="tool" 消息。

为什么单独放一个模块，而不是塞进 ToolRegistry：
Registry 是协议无关的（它只认"名字 + 参数"），
"role": "tool" / "tool_call_id" 这套结构是 OpenAI / DeepSeek 的消息协议。
把协议格式留在 Registry 里，以后换协议就得改核心类。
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

    events 是可选的：不传时行为与本阶段之前完全一致，一个事件都不产生。
    传了就用调用方给的 sink（Agent 的同一个 dispatcher），
    从而保证工具事件与模型事件共享同一 run_id 和同一套递增 sequence。
    """
    messages: list[dict[str, Any]] = []

    for call in tool_calls:
        name = call.function.name
        call_id = call.id

        if events is not None:
            # 只记名字和 id。参数可能含路径、文件名，整套回显进日志没有必要
            events.emit(
                EventType.TOOL_STARTED,
                step=step,
                tool_name=name,
                tool_call_id=call_id,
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
