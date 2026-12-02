"""最小可用的 Agent Loop：模型 → 工具 → 模型，直到拿到最终回答。

这一层只做调度，不碰业务：
- 攒 messages（system / user / assistant / tool）
- 把 registry 导出的 Schema 发给模型
- 把模型给的 tool_calls 交给 tool_runner 逐个执行
- 把 role="tool" 的结果回填，再次请求模型
- 用 max_steps 兜住无限调用

为什么不把循环写进 main.py 或 llm_client：
main.py 是命令行外壳，llm_client 只负责"怎么连上模型"。
循环掺进去之后，加流式、加多轮、加中断都没有地方放。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from app.core.tool_registry import ToolRegistry
from app.core.tool_runner import run_tool_calls

# 步数上限。每步 = 一次模型请求 + 一轮工具执行。
# 正常任务 2~3 步就结束；给到 6 是留足"扫错目录再重扫"的余量。
MAX_STEPS = 6

DEFAULT_SYSTEM_PROMPT = (
    "你是 FilePilot，一个个人资料管理助手。"
    "当前工具已经绑定一个工作区根目录。"
    "所有工具的 directory 参数都是相对于该根目录的路径，"
    "其中 '.' 表示工作区根目录本身。"
    "当用户询问文件信息时，优先使用工具获取真实数据，不要编造扫描结果。"
    "用户要求整体统计、分类统计、文件类型分布、总大小或最大文件排序时，"
    "优先调用 analyze_directory：这些计算由 Python 完成，比你自己数更准确。"
    "用户要看具体文件清单时，用 scan_directory；"
    "需要逐页获取详细文件信息时，用 scan_directory 的 offset 与 next_offset。"
    "scan_directory 会递归扫描指定目录及其所有子目录，"
    "返回结果中的 relative_path 已经包含文件的相对位置，"
    "不要对已经包含在扫描结果中的子目录重复扫描。"
    "list_directories 用于探索目录结构，"
    "当用户询问有哪些子目录或需要选择特定目录时再使用。"
    "只要工具返回 truncated=true，就说明数据不完整，"
    "不得把结果描述成完整统计或全集。"
    "工具返回 ok=false 时，可以根据错误信息调整后续行动，"
    "但不能将失败的操作描述为成功。"
)


class AgentLoopError(RuntimeError):
    """循环层面的结构性失败：输入为空、步数耗尽、模型没有给出任何内容。"""


@dataclass
class ToolTrace:
    """一次工具调用的记录，给日志、CLI 输出和测试断言用。"""

    step: int
    name: str
    arguments: str  # 模型给出的原始字符串，不是解析后的 dict
    envelope: dict[str, Any]  # registry 返回的结果信封


@dataclass
class AgentResult:
    """一次任务的完整产出。messages 保留全量对话，方便后续接多轮。"""

    answer: str
    steps: int
    messages: list[dict[str, Any]] = field(default_factory=list)
    trace: list[ToolTrace] = field(default_factory=list)


def build_assistant_message(message: Any) -> dict[str, Any]:
    """把 SDK 返回的 assistant 消息转成可以回填给 API 的 dict。

    只保留协议要求的三个字段：
    - role
    - content（工具调用轮次里可能是 null，模型只返回"我先扫描一下"这类话）
    - tool_calls（id 必须原样保留，后面 role="tool" 的消息靠它配对）

    刻意不用 message.model_dump()：SDK 会把 reasoning_content 之类的额外字段一起带上，
    回填时可能触发接口对未知字段的校验；这里只造协议必需的最小结构。
    """
    return {
        "role": "assistant",
        "content": message.content,
        "tool_calls": [
            {
                "id": call.id,
                "type": "function",
                "function": {
                    "name": call.function.name,
                    "arguments": call.function.arguments,
                },
            }
            for call in message.tool_calls
        ],
    }


def _build_trace(
    step: int,
    tool_calls: Any,
    tool_messages: list[dict[str, Any]],
) -> list[ToolTrace]:
    """把同一轮的"请求"和"回执"配成记录。

    run_tool_calls 保证顺序与 tool_call_id 一一对应，所以这里可以按位置配对。
    """
    entries: list[ToolTrace] = []
    for call, message in zip(tool_calls, tool_messages):
        entries.append(
            ToolTrace(
                step=step,
                name=call.function.name,
                arguments=call.function.arguments,
                envelope=json.loads(message["content"]),
            )
        )
    return entries


class Agent:
    """执行一次任务：给一句话，返回最终回答和完整的消息轨迹。"""

    def __init__(
        self,
        client: Any,
        model_name: str,
        registry: ToolRegistry,
        *,
        system_prompt: str = DEFAULT_SYSTEM_PROMPT,
        max_steps: int = MAX_STEPS,
    ) -> None:
        if max_steps < 1:
            raise ValueError("max_steps 至少为 1")
        self.client = client
        self.model_name = model_name
        self.registry = registry
        self.system_prompt = system_prompt
        self.max_steps = max_steps

    def run(self, user_input: str) -> AgentResult:
        if not user_input or not user_input.strip():
            raise AgentLoopError("用户输入为空")

        messages: list[dict[str, Any]] = [
            {"role": "system", "content": self.system_prompt},
            {"role": "user", "content": user_input},
        ]
        trace: list[ToolTrace] = []

        for step in range(1, self.max_steps + 1):
            message = self._request(messages)
            tool_calls = getattr(message, "tool_calls", None)

            if not tool_calls:
                answer = message.content or ""
                if not answer:
                    raise AgentLoopError(
                        f"第 {step} 步模型既没有调用工具，也没有给出回答"
                    )
                messages.append({"role": "assistant", "content": answer})
                return AgentResult(
                    answer=answer, steps=step, messages=messages, trace=trace
                )

            # 顺序不能乱：先追加 assistant 的 tool_calls 消息，
            # 紧跟其后才是对应的 role="tool" 消息。
            # 中间插入任何别的东西，接口会直接报 tool_calls 没有对应的 tool 结果。
            messages.append(build_assistant_message(message))
            tool_messages = run_tool_calls(self.registry, tool_calls)
            messages.extend(tool_messages)
            trace.extend(_build_trace(step, tool_calls, tool_messages))

        raise AgentLoopError(
            f"超过最大步数 {self.max_steps}，模型仍在请求工具，已终止"
        )

    def _request(self, messages: list[dict[str, Any]]) -> Any:
        """发一次请求，只把 message 拿出来。"""
        response = self.client.chat.completions.create(
            model=self.model_name,
            messages=messages,
            tools=self.registry.to_openai_tools(),
            tool_choice="auto",
        )
        return response.choices[0].message
