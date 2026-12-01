"""多工具调用的串行执行：顺序、ID 对应、非法参数不抛异常。"""

import json
from types import SimpleNamespace

import pytest
from pydantic import BaseModel, Field

from app.core.tool_registry import ToolRegistry
from app.core.tool_runner import run_tool_calls


class EchoArgs(BaseModel):
    text: str = Field(description="要回显的文本")


def echo(text: str) -> dict:
    return {"echo": text}


def make_call(call_id: str, name: str, arguments: str):
    """模拟 SDK 返回的 ChatCompletionMessageFunctionToolCall 结构。"""
    return SimpleNamespace(
        id=call_id,
        function=SimpleNamespace(name=name, arguments=arguments),
    )


@pytest.fixture
def registry():
    r = ToolRegistry()
    r.register("echo", "回显文本", EchoArgs, echo)
    return r


def test_multiple_calls_executed_in_order(registry):
    calls = [
        make_call("call_1", "echo", '{"text": "first"}'),
        make_call("call_2", "echo", '{"text": "second"}'),
    ]

    messages = run_tool_calls(registry, calls)

    assert len(messages) == 2
    # 顺序与 tool_call_id 必须和模型发出的完全对应，否则模型对不上号
    assert [m["tool_call_id"] for m in messages] == ["call_1", "call_2"]
    assert all(m["role"] == "tool" for m in messages)

    payloads = [json.loads(m["content"]) for m in messages]
    assert payloads[0]["result"] == {"echo": "first"}
    assert payloads[1]["result"] == {"echo": "second"}
    assert all(p["ok"] is True for p in payloads)


def test_content_is_json_string(registry):
    messages = run_tool_calls(registry, [make_call("c1", "echo", '{"text": "x"}')])

    # 消息协议要求 content 是字符串，不是 dict
    assert isinstance(messages[0]["content"], str)
    assert json.loads(messages[0]["content"])["ok"] is True


def test_invalid_json_arguments_becomes_failure_message(registry):
    calls = [make_call("c1", "echo", "{not json")]

    messages = run_tool_calls(registry, calls)

    # 不抛异常，而是一条失败结果
    payload = json.loads(messages[0]["content"])
    assert payload["ok"] is False
    assert payload["error"] == "ToolArgumentsError"


def test_unknown_tool_becomes_failure_message(registry):
    calls = [make_call("c1", "delete_everything", "{}")]

    messages = run_tool_calls(registry, calls)

    payload = json.loads(messages[0]["content"])
    assert payload["ok"] is False
    assert payload["error"] == "ToolNotFoundError"


def test_empty_tool_calls_return_empty_list(registry):
    assert run_tool_calls(registry, []) == []
