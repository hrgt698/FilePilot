"""Agent Loop 的离线测试。

用一个假的 client 顶替 DeepSeek：脚本里预先写好"模型会返回什么"，
这样循环的每一步都能断言，也不消耗 API 额度、不需要 key。
"""

import copy
import json
from types import SimpleNamespace

import pytest

from app.agent.agent import Agent, AgentLoopError, build_assistant_message
from app.core.tool_setup import build_registry

# ---------- 假的 SDK 结构 ----------


class _Function:
    def __init__(self, name: str, arguments: str) -> None:
        self.name = name
        self.arguments = arguments


class _ToolCall:
    def __init__(self, call_id: str, name: str, arguments: str) -> None:
        self.id = call_id
        self.type = "function"
        self.function = _Function(name, arguments)


class _Message:
    def __init__(self, content=None, tool_calls=None) -> None:
        self.content = content
        self.tool_calls = tool_calls or []


def _response(message: _Message):
    return SimpleNamespace(choices=[SimpleNamespace(message=message)])


class FakeClient:
    """按脚本顺序返回响应，并记录每次请求的入参。"""

    def __init__(self, script) -> None:
        self._script = list(script)
        self.requests = []
        self.chat = SimpleNamespace(
            completions=SimpleNamespace(create=self._create)
        )

    def _create(self, **kwargs):
        # 必须深拷贝快照：agent 拿到列表后还会继续 append，
        # 直接存引用会让"第二次请求的入参"被后来的消息污染。
        # 真实 SDK 是立刻序列化成 JSON 发出的，不存在这个问题。
        self.requests.append(copy.deepcopy(kwargs))
        if not self._script:
            raise AssertionError("脚本里的响应已经用完了，循环请求次数超出预期")
        return _response(self._script.pop(0))


class FakeRegistry:
    """最小可用的注册中心替身：只回显参数，便于断言顺序与 ID。"""

    def __init__(self, fail: bool = False) -> None:
        self.calls = []
        self.fail = fail

    def to_openai_tools(self):
        return [
            {
                "type": "function",
                "function": {
                    "name": "echo",
                    "description": "回显参数",
                    "parameters": {"type": "object", "properties": {}},
                },
            }
        ]

    def execute(self, name, arguments):
        self.calls.append((name, arguments))
        if self.fail:
            return {
                "ok": False,
                "tool_name": name,
                "error": "ValueError",
                "message": "参数不合法",
            }
        return {"ok": True, "tool_name": name, "result": {"echo": arguments}}


def _tool_round(*calls):
    return _Message(
        content="我先看一下。",
        tool_calls=[_ToolCall(*c) for c in calls],
    )


# ---------- 正常路径 ----------


def test_no_tool_call_returns_answer_in_one_step():
    client = FakeClient([_Message(content="你好，我是 FilePilot。")])
    agent = Agent(client, "fake-model", FakeRegistry())

    result = agent.run("你好")

    assert result.answer == "你好，我是 FilePilot。"
    assert result.steps == 1
    assert result.trace == []
    # 入参顺序：system 在前，user 在后
    assert [m["role"] for m in client.requests[0]["messages"]] == ["system", "user"]


def test_request_always_carries_tool_schema():
    client = FakeClient([_Message(content="好的")])
    agent = Agent(client, "fake-model", FakeRegistry())

    agent.run("随便问一句")

    assert client.requests[0]["tools"] == FakeRegistry().to_openai_tools()
    assert client.requests[0]["tool_choice"] == "auto"
    assert client.requests[0]["model"] == "fake-model"


def test_tool_call_is_executed_and_answer_comes_from_second_request():
    registry = FakeRegistry()
    client = FakeClient(
        [
            _tool_round(("call_1", "echo", '{"directory": "."}')),
            _Message(content="这个目录里有 6 个文件。"),
        ]
    )
    agent = Agent(client, "fake-model", registry)

    result = agent.run("帮我看看目录")

    assert result.steps == 2
    assert result.answer == "这个目录里有 6 个文件。"
    assert registry.calls == [("echo", '{"directory": "."}')]
    assert len(result.trace) == 1
    assert result.trace[0].step == 1
    assert result.trace[0].envelope["ok"] is True


def test_assistant_tool_call_message_is_preserved_verbatim():
    registry = FakeRegistry()
    raw_args = '{"directory": "资料", "max_files": 200}'
    client = FakeClient(
        [
            _tool_round(("call_9", "echo", raw_args)),
            _Message(content="完成。"),
        ]
    )
    agent = Agent(client, "fake-model", registry)

    result = agent.run("看看资料目录")

    assistant = result.messages[2]
    # 只保留协议要求的字段，不能夹带 reasoning_content 之类
    assert set(assistant) == {"role", "content", "tool_calls"}
    assert assistant["role"] == "assistant"
    assert assistant["tool_calls"] == [
        {
            "id": "call_9",
            "type": "function",
            "function": {"name": "echo", "arguments": raw_args},
        }
    ]
    # arguments 必须是原样字符串，不能被解析成 dict 再回填
    assert isinstance(assistant["tool_calls"][0]["function"]["arguments"], str)


def test_tool_message_matches_call_id_and_immediately_follows_assistant():
    registry = FakeRegistry()
    client = FakeClient(
        [
            _tool_round(("call_1", "echo", '{"directory": "."}')),
            _Message(content="完成。"),
        ]
    )
    agent = Agent(client, "fake-model", registry)

    result = agent.run("看看")

    assert result.messages[3]["role"] == "tool"
    assert result.messages[3]["tool_call_id"] == "call_1"
    assert json.loads(result.messages[3]["content"]) == {
        "ok": True,
        "tool_name": "echo",
        "result": {"echo": '{"directory": "."}'},
    }


def test_multiple_tool_calls_in_one_round_keep_order():
    registry = FakeRegistry()
    client = FakeClient(
        [
            _tool_round(
                ("call_a", "echo", '{"directory": "."}'),
                ("call_b", "echo", '{"directory": "资料"}'),
            ),
            _Message(content="完成。"),
        ]
    )
    agent = Agent(client, "fake-model", registry)

    result = agent.run("看看")

    tool_messages = [m for m in result.messages if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in tool_messages] == ["call_a", "call_b"]
    # 执行顺序与模型给出的顺序一致
    assert registry.calls == [
        ("echo", '{"directory": "."}'),
        ("echo", '{"directory": "资料"}'),
    ]


def test_second_request_contains_assistant_and_tool_messages():
    registry = FakeRegistry()
    client = FakeClient(
        [
            _tool_round(("call_1", "echo", "{}")),
            _Message(content="完成。"),
        ]
    )
    agent = Agent(client, "fake-model", registry)

    agent.run("看看")

    second = client.requests[1]["messages"]
    assert [m["role"] for m in second] == ["system", "user", "assistant", "tool"]


# ---------- 失败路径 ----------


def test_tool_failure_envelope_is_fed_back_and_loop_continues(tmp_path):
    """工具报错不能让程序崩掉，模型要能读到错误并继续。"""
    (tmp_path / "a.txt").write_text("x", encoding="utf-8")
    registry = build_registry(tmp_path)

    client = FakeClient(
        [
            _tool_round(("call_1", "scan_directory", '{"directory": "资料"}')),
            _Message(content="没有找到「资料」这个目录。"),
        ]
    )
    agent = Agent(client, "fake-model", registry)

    result = agent.run("看看资料目录")

    assert result.steps == 2
    assert result.answer == "没有找到「资料」这个目录。"
    envelope = result.trace[0].envelope
    assert envelope["ok"] is False
    assert envelope["error"] == "FileNotFoundError"
    # 脱敏后只带相对路径，不含本机目录
    assert envelope["message"] == "目录不存在: 资料"


def test_model_can_explore_directories_then_scan(tmp_path):
    """先探查目录结构、再扫具体目录——这正是 list_directories 存在的理由。"""
    (tmp_path / "images").mkdir()
    (tmp_path / "images" / "a.png").write_text("x", encoding="utf-8")
    (tmp_path / "readme.md").write_text("x", encoding="utf-8")
    registry = build_registry(tmp_path)

    client = FakeClient(
        [
            _tool_round(("call_1", "list_directories", '{"directory": "."}')),
            _tool_round(("call_2", "scan_directory", '{"directory": "images"}')),
            _Message(content="images 下只有 1 个文件。"),
        ]
    )
    agent = Agent(client, "fake-model", registry)

    result = agent.run("资料目录下面分了几类？")

    assert result.steps == 3
    assert [t.name for t in result.trace] == ["list_directories", "scan_directory"]
    assert result.trace[0].envelope["result"]["directories"] == ["images"]
    # 回显的是相对路径，模型上下文里不该出现本机目录
    assert result.trace[0].envelope["result"]["directory"] == "."
    assert str(tmp_path) not in json.dumps(result.messages, ensure_ascii=False)
    assert result.trace[1].envelope["result"]["file_count"] == 1
    assert result.answer == "images 下只有 1 个文件。"


def test_max_steps_is_enforced():
    registry = FakeRegistry()
    script = [_tool_round((f"call_{i}", "echo", "{}")) for i in range(3)]
    client = FakeClient(script)
    agent = Agent(client, "fake-model", registry, max_steps=3)

    with pytest.raises(AgentLoopError, match="超过最大步数 3"):
        agent.run("一直扫下去")

    assert len(client.requests) == 3


def test_empty_input_is_rejected():
    client = FakeClient([])
    agent = Agent(client, "fake-model", FakeRegistry())

    with pytest.raises(AgentLoopError, match="用户输入为空"):
        agent.run("   ")

    assert client.requests == []


def test_message_with_neither_content_nor_tool_call_is_an_error():
    client = FakeClient([_Message(content=None)])
    agent = Agent(client, "fake-model", FakeRegistry())

    with pytest.raises(AgentLoopError, match="既没有调用工具，也没有给出回答"):
        agent.run("你好")


def test_build_assistant_message_does_not_leak_extra_fields():
    message = _Message(content="", tool_calls=[_ToolCall("call_1", "echo", "{}")])
    message.reasoning_content = "内部思考，不该回填"

    payload = build_assistant_message(message)

    assert "reasoning_content" not in payload
