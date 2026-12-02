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
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from app.core.tool_registry import ToolRegistry
from app.core.tool_runner import run_tool_calls
from app.runtime.events import (
    EventDispatcher,
    EventFactory,
    EventType,
    FailureStage,
    elapsed_ms,
)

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


# 事件回调：Agent 只管把事件交出去，不知道对方是写 JSONL、打控制台还是收进列表。
EventCallback = Callable[[Any], None]


class _RequestStageError(Exception):
    """内部信号：这次请求在哪一段失败了，原始异常原样带着。

    为什么不用它替换原异常：调用方和既有测试看到的异常类型必须保持不变。
    它只负责把 stage 带回 run()，那里补一条带 failure_stage 的事件，
    然后把 original 重新抛出去。
    """

    def __init__(self, stage: FailureStage, original: BaseException) -> None:
        super().__init__(stage.value)
        self.stage = stage
        self.original = original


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
        on_event: EventCallback | None = None,
    ) -> None:
        if max_steps < 1:
            raise ValueError("max_steps 至少为 1")
        self.client = client
        self.model_name = model_name
        self.registry = registry
        self.system_prompt = system_prompt
        self.max_steps = max_steps
        # 不传就等于关掉轨迹：循环逻辑完全不变，一个事件也不会产生
        self.on_event = on_event
        # 每次 run 覆盖。CLI 需要它来告诉用户"这次日志写在哪"，所以不塞进 AgentResult
        self.last_run_id: str | None = None
        self._dispatcher: EventDispatcher | None = None

    @property
    def event_errors(self) -> list[str]:
        """本次运行里事件写入/构造失败的说明。空列表表示轨迹完整。"""
        if self._dispatcher is None:
            return []
        return self._dispatcher.errors

    @property
    def event_error_count(self) -> int:
        """失败的事件条数（含因去重上限没进 event_errors 的部分）。"""
        if self._dispatcher is None:
            return 0
        return self._dispatcher.failure_count

    def run(self, user_input: str) -> AgentResult:
        if not user_input or not user_input.strip():
            raise AgentLoopError("用户输入为空")

        # 一次 run 一个 run_id、一个 EventFactory。工具事件复用同一个 dispatcher，
        # 于是整条链路上的 sequence 天然连续，不需要事后合并编号。
        dispatcher = EventDispatcher(EventFactory(), self.on_event)
        self._dispatcher = dispatcher
        self.last_run_id = dispatcher.run_id

        started_at = time.perf_counter()
        # 只在确实要记事件时才去数工具；这里刻意不序列化 Schema，原因见 _tools_count
        tools_count = self._tools_count() if dispatcher.enabled else None

        messages: list[dict[str, Any]] = [
            {"role": "system", "content": self.system_prompt},
            {"role": "user", "content": user_input},
        ]
        trace: list[ToolTrace] = []

        dispatcher.emit(
            EventType.RUN_STARTED,
            messages_count=len(messages),
            tools_count=tools_count,
        )

        step = 0
        try:
            for step in range(1, self.max_steps + 1):
                request_started_at = time.perf_counter()
                dispatcher.emit(
                    EventType.MODEL_REQUEST_STARTED,
                    step=step,
                    model=self.model_name,
                    messages_count=len(messages),
                    tools_count=tools_count,
                )

                try:
                    message, request_id = self._request(messages)
                except _RequestStageError as failure:
                    # 一次失败只发一个事件，靠 failure_stage 区分三段：
                    # 本地准备就炸了的请求根本没发出去，不能让人以为是服务商的问题
                    dispatcher.emit(
                        EventType.MODEL_REQUEST_FAILED,
                        step=step,
                        model=self.model_name,
                        status="error",
                        duration_ms=elapsed_ms(request_started_at),
                        error_type=type(failure.original).__name__,
                        failure_stage=failure.stage,
                    )
                    # 原样抛出原始异常，调用方看到的类型与接入事件前完全一致
                    raise failure.original from None

                tool_calls = getattr(message, "tool_calls", None)
                dispatcher.emit(
                    EventType.MODEL_REQUEST_COMPLETED,
                    step=step,
                    model=self.model_name,
                    status="ok",
                    duration_ms=elapsed_ms(request_started_at),
                    # 只有计数，没有 body：messages / tools schema 一律不进日志
                    tool_calls_count=len(tool_calls or ()),
                    request_id=request_id,
                )

                if not tool_calls:
                    answer = message.content or ""
                    if not answer:
                        raise AgentLoopError(
                            f"第 {step} 步模型既没有调用工具，也没有给出回答"
                        )
                    messages.append({"role": "assistant", "content": answer})
                    dispatcher.emit(
                        EventType.RUN_COMPLETED,
                        step=step,
                        status="ok",
                        duration_ms=elapsed_ms(started_at),
                    )
                    return AgentResult(
                        answer=answer, steps=step, messages=messages, trace=trace
                    )

                # 顺序不能乱：先追加 assistant 的 tool_calls 消息，
                # 紧跟其后才是对应的 role="tool" 消息。
                # 中间插入任何别的东西，接口会直接报 tool_calls 没有对应的 tool 结果。
                messages.append(build_assistant_message(message))
                tool_messages = run_tool_calls(
                    self.registry,
                    tool_calls,
                    events=dispatcher,
                    step=step,
                )
                messages.extend(tool_messages)
                trace.extend(_build_trace(step, tool_calls, tool_messages))

            raise AgentLoopError(
                f"超过最大步数 {self.max_steps}，模型仍在请求工具，已终止"
            )
        except BaseException as exc:
            # 正常路径已经在上面 return 了，能走到这里就是失败：
            # 步数耗尽、模型空回答、API 异常、甚至 Ctrl+C。
            dispatcher.emit(
                EventType.RUN_FAILED,
                step=step or None,
                status="error",
                duration_ms=elapsed_ms(started_at),
                error_type=type(exc).__name__,
            )
            raise

    def _tools_count(self) -> int:
        """工具数量。优先用 len(registry)：它只数注册项，不序列化 Schema。

        如果这里也调 to_openai_tools()，某个工具的 Schema 写坏时，
        这个纯粹为了写日志的调用会在 run_started 之前把整次运行炸掉。
        统计是旁路，不该有这种权力——Schema 的问题应该留在请求准备阶段暴露，
        并以 failure_stage=request_preparation 记下来。
        """
        try:
            return len(self.registry)
        except TypeError:
            # 测试替身之类没有 __len__ 的实现，退回数 Schema 条数
            return len(self.registry.to_openai_tools())

    def _request(self, messages: list[dict[str, Any]]) -> tuple[Any, str | None]:
        """发一次请求，返回 (message, request_id)。

        三段分开 try，出事时能说清是本地准备、服务端调用还是响应解析：
        - request_preparation：Schema 没序列化出来，请求压根没发出去
        - provider_request：请求发出去了，对面报错（超时、限流、鉴权）
        - response_handling：响应拿到了，但结构不对（choices 为空之类）

        失败时抛 _RequestStageError 把 stage 带出去，原始异常原样挂在上面，
        外部看到的仍然是最初那个异常，类型不变。
        request_id 取响应对象上的 id（OpenAI 兼容接口都会给 uuid 形式的 id）；
        不是所有实现都带这个字段，拿不到就是 None，由事件层省略它。

        这里只捕 Exception，不捕 BaseException：KeyboardInterrupt / SystemExit
        不是"请求失败"，而是进程级信号，包装成 _RequestStageError 会把它变成
        一次普通的业务失败，还可能被上层当成可重试的错误吞掉。
        """
        try:
            tools_schema = self.registry.to_openai_tools()
        except Exception as exc:
            raise _RequestStageError(FailureStage.REQUEST_PREPARATION, exc) from exc

        try:
            response = self.client.chat.completions.create(
                model=self.model_name,
                messages=messages,
                tools=tools_schema,
                tool_choice="auto",
            )
        except Exception as exc:
            raise _RequestStageError(FailureStage.PROVIDER_REQUEST, exc) from exc

        try:
            message = response.choices[0].message
            request_id = getattr(response, "id", None)
        except Exception as exc:
            raise _RequestStageError(FailureStage.RESPONSE_HANDLING, exc) from exc

        return message, request_id
