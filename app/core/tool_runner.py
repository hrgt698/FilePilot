"""把模型返回的 tool_calls 逐个执行，并组织成 role="tool" 消息。

为什么单独放一个模块，而不是塞进 ToolRegistry：
Registry 是协议无关的（它只认"名字 + 参数"），
"role": "tool" / "tool_call_id" 这套结构是 OpenAI / DeepSeek 的消息协议。
把协议格式留在 Registry 里，以后换协议就得改核心类。
"""

from __future__ import annotations

import json
from typing import Any, Iterable

from app.core.tool_registry import ToolRegistry


def run_tool_calls(registry: ToolRegistry, tool_calls: Iterable[Any]) -> list[dict[str, Any]]:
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
    """
    messages: list[dict[str, Any]] = []

    for call in tool_calls:
        envelope = registry.execute(call.function.name, call.function.arguments)
        messages.append(
            {
                "role": "tool",
                "tool_call_id": call.id,
                "content": json.dumps(envelope, ensure_ascii=False),
            }
        )

    return messages
