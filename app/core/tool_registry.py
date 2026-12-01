"""通用工具注册中心。

这个模块故意不认识任何具体业务：它只知道"有一个工具，它叫什么、能做什么、
需要什么参数、该怎么执行"。

因此以后 FilePilot 从文件管理 Agent 变成代码审计 Agent，
只需要换掉 tool_setup.py，注册中心本身不用推倒重写。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Callable

from pydantic import BaseModel, ValidationError


class ToolRegistryError(Exception):
    """注册中心自身的错误基类。"""


class ToolNotFoundError(ToolRegistryError, KeyError):
    """调用了未注册的工具。"""

    # KeyError.__str__ 会给内容加一层 repr 引号，这个字符串要进给模型看的 message，
    # 所以要还原成普通文本
    def __str__(self) -> str:
        return str(self.args[0]) if self.args else ""


class ToolArgumentsError(ToolRegistryError, ValueError):
    """工具参数不合法：JSON 解析失败，或未通过 Pydantic 校验。"""


def _summarize_validation(exc: ValidationError) -> str:
    """把 Pydantic 的多行报错压成一行，适合塞进给模型的 message 字段。"""
    parts = []
    for err in exc.errors():
        loc = ".".join(str(item) for item in err.get("loc", ())) or "<root>"
        parts.append(f"{loc}: {err.get('msg', '')}")
    return "参数校验失败: " + "; ".join(parts)


@dataclass(frozen=True)
class Tool:
    """一个工具的定义。

    args_model 用 Pydantic 模型描述参数，既能做运行时校验，
    又能通过 model_json_schema() 直接生成给大模型看的说明书。
    """

    name: str
    description: str
    args_model: type[BaseModel]
    handler: Callable[..., Any]


class ToolRegistry:
    """Agent 工具注册中心。"""

    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}

    # ---------- 注册 ----------

    def register(
        self,
        name: str,
        description: str,
        args_model: type[BaseModel],
        handler: Callable,
    ) -> None:
        """注册一个工具。

        重复注册、名称非法、参数模型不是 Pydantic 模型、handler 不可调用，
        都会在这里立刻报错——问题暴露在启动阶段，而不是等模型调用时才发现。
        """
        if not name or not name.strip():
            raise ValueError("工具名称不能为空")
        if name in self._tools:
            raise ValueError(f"工具已注册: {name}")
        if not (isinstance(args_model, type) and issubclass(args_model, BaseModel)):
            raise TypeError(f"{name}.args_model 必须是 pydantic.BaseModel 的子类")
        if not callable(handler):
            raise TypeError(f"{name}.handler 必须可调用")

        self._tools[name] = Tool(
            name=name,
            description=description,
            args_model=args_model,
            handler=handler,
        )

    # ---------- 查询 ----------

    def get(self, name: str) -> Tool:
        try:
            return self._tools[name]
        except KeyError:
            raise ToolNotFoundError(f"未注册的工具: {name}") from None

    def names(self) -> list[str]:
        return list(self._tools)

    def __len__(self) -> int:
        return len(self._tools)

    def __contains__(self, name: object) -> bool:
        return name in self._tools

    # ---------- 导出给模型 ----------

    def to_openai_tools(self) -> list[dict[str, Any]]:
        """导出 OpenAI / DeepSeek 兼容的工具声明列表。

        每个工具都是一份 JSON Schema 说明书：叫什么、能做什么、要什么参数。
        模型只能看到这份说明书，看不到 handler 的实现。
        """
        return [
            {
                "type": "function",
                "function": {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.args_model.model_json_schema(),
                },
            }
            for tool in self._tools.values()
        ]

    # ---------- 执行 ----------

    def execute(
        self,
        name: str,
        arguments: str | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """按名称执行工具，永远返回统一的结果信封，不向调用方抛异常。

        返回结构：
        - 成功：{"ok": True,  "tool_name": ..., "result": ...}
        - 失败：{"ok": False, "tool_name": ..., "error": 异常类名, "message": 说明}

        为什么吞掉异常：Agent 循环里，工具失败是**正常业务事件**，
        应该把结果回灌给模型让它决定下一步（解释原因、换个路径、换个工具），
        而不是一个 ValueError 把整个进程打崩。

        参数可能来自模型的原始输出：
        - dict：直接使用
        - str：按 JSON 解析（模型经常把 arguments 序列化成字符串）
        - None：视为空对象

        任何参数在进入 handler 之前，都必须先过 Pydantic 校验。
        模型给出的东西不能当作可信输入。
        """
        try:
            tool = self.get(name)
        except ToolNotFoundError as exc:
            return self._failure(name, exc)

        try:
            payload = self._parse_arguments(name, arguments)
            validated = tool.args_model.model_validate(payload)
        except ValidationError as exc:
            return self._failure(name, ToolArgumentsError(_summarize_validation(exc)))
        except ToolArgumentsError as exc:
            return self._failure(name, exc)

        try:
            result = tool.handler(**validated.model_dump())
        except Exception as exc:
            return self._failure(name, exc)

        return {"ok": True, "tool_name": name, "result": result}

    @staticmethod
    def _failure(name: str, exc: BaseException) -> dict[str, Any]:
        return {
            "ok": False,
            "tool_name": name,
            "error": type(exc).__name__,
            "message": str(exc),
        }

    @staticmethod
    def _parse_arguments(
        name: str,
        arguments: str | dict[str, Any] | None,
    ) -> dict[str, Any]:
        if arguments is None:
            return {}
        if isinstance(arguments, dict):
            return arguments
        if isinstance(arguments, (str, bytes, bytearray)):
            text = arguments.decode() if isinstance(arguments, (bytes, bytearray)) else arguments
            if not text.strip():
                return {}
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError as exc:
                raise ToolArgumentsError(
                    f"工具 {name} 的 arguments 不是合法 JSON: {text[:80]!r}"
                ) from exc
            if not isinstance(parsed, dict):
                raise ToolArgumentsError(
                    f"工具 {name} 的 arguments 必须是 JSON 对象，收到 {type(parsed).__name__}"
                )
            return parsed
        raise ToolArgumentsError(
            f"工具 {name} 的 arguments 类型不支持: {type(arguments).__name__}"
        )
