import pytest
from pydantic import BaseModel, ConfigDict, Field

from app.core.tool_registry import ToolRegistry


class AddArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    a: int = Field(description="第一个数字")
    b: int = Field(description="第二个数字")


def add(a: int, b: int) -> int:
    return a + b


def boom(a: int, b: int) -> int:
    raise RuntimeError("数据库连接失败")


def create_registry() -> ToolRegistry:
    registry = ToolRegistry()
    registry.register(
        name="add",
        description="计算两个数字之和",
        args_model=AddArgs,
        handler=add,
    )
    return registry


def test_register_and_execute():
    registry = create_registry()

    assert registry.names() == ["add"]
    assert len(registry) == 1
    assert "add" in registry

    envelope = registry.execute("add", {"a": 1, "b": 2})
    assert envelope == {"ok": True, "tool_name": "add", "result": 3}


def test_execute_json_arguments():
    # 模型经常把 arguments 直接给成 JSON 字符串
    registry = create_registry()

    envelope = registry.execute("add", '{"a": 5, "b": 7}')
    assert envelope["ok"] is True
    assert envelope["result"] == 12


def test_invalid_arguments():
    registry = create_registry()

    # 类型不对
    envelope = registry.execute("add", {"a": "x", "b": 1})
    assert envelope["ok"] is False
    assert envelope["error"] == "ToolArgumentsError"

    # 少字段
    envelope = registry.execute("add", {"a": 1})
    assert envelope["ok"] is False
    assert "b" in envelope["message"]

    # 多字段：extra="forbid" 生效
    envelope = registry.execute("add", {"a": 1, "b": 2, "c": 3})
    assert envelope["ok"] is False
    assert "c" in envelope["message"]

    # 不是合法 JSON
    envelope = registry.execute("add", "{a: 1")
    assert envelope["ok"] is False
    assert envelope["error"] == "ToolArgumentsError"

    # arguments 类型不支持
    envelope = registry.execute("add", 123)
    assert envelope["ok"] is False
    assert envelope["error"] == "ToolArgumentsError"


def test_unknown_tool():
    registry = create_registry()

    envelope = registry.execute("minus", {"a": 1, "b": 2})
    assert envelope["ok"] is False
    assert envelope["tool_name"] == "minus"
    assert envelope["error"] == "ToolNotFoundError"
    # 不带 KeyError 那层 repr 引号
    assert envelope["message"] == "未注册的工具: minus"


def test_handler_error_is_returned_not_raised():
    # 工具内部炸了，也必须变成信封，而不是把异常抛给调用方
    registry = create_registry()
    registry.register(
        name="boom",
        description="故意失败的工具",
        args_model=AddArgs,
        handler=boom,
    )

    envelope = registry.execute("boom", {"a": 1, "b": 2})
    assert envelope["ok"] is False
    assert envelope["error"] == "RuntimeError"
    assert "数据库连接失败" in envelope["message"]


def test_duplicate_registration():
    registry = create_registry()

    with pytest.raises(ValueError):
        registry.register(
            name="add",
            description="重复注册",
            args_model=AddArgs,
            handler=add,
        )


def test_invalid_registration():
    registry = ToolRegistry()

    with pytest.raises(ValueError):
        registry.register("", "空名字", AddArgs, add)

    with pytest.raises(TypeError):
        registry.register("bad", "参数模型不是 Pydantic", dict, add)

    with pytest.raises(TypeError):
        registry.register("bad2", "handler 不可调用", AddArgs, "not-callable")


def test_json_schema_exported():
    registry = create_registry()

    tools = registry.to_openai_tools()
    assert len(tools) == 1

    fn = tools[0]["function"]
    assert fn["name"] == "add"
    assert fn["description"] == "计算两个数字之和"

    schema = fn["parameters"]
    assert schema["type"] == "object"
    assert set(schema["properties"]) == {"a", "b"}
    assert schema["required"] == ["a", "b"]
    # Field 的 description 会跟着进入 schema，模型靠它理解参数含义
    assert schema["properties"]["a"]["description"] == "第一个数字"
