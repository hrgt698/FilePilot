"""工具装配层测试：重点是"模型给的路径不能越出 workspace"。

tool_registry 只保证参数类型合法，
"这个路径能访问哪里"是 tool_setup 的责任，必须单独测。
"""

import pytest

from app.core.tool_setup import build_registry


@pytest.fixture
def workspace(tmp_path):
    (tmp_path / "a.pdf").write_text("x")
    (tmp_path / "b.py").write_text("print('hi')")
    sub = tmp_path / "images"
    sub.mkdir()
    (sub / "c.png").write_text("x")
    # workspace 之外的文件，用来验证越界会被拒绝
    (tmp_path.parent / "secret.txt").write_text("should not be reachable")
    return tmp_path


def scan(registry, **arguments):
    return registry.execute("scan_directory", arguments)


def test_scan_workspace_root(workspace):
    envelope = scan(build_registry(workspace), directory=".", max_files=10)

    assert envelope["ok"] is True
    result = envelope["result"]
    assert result["file_count"] == 3
    assert result["truncated"] is False
    assert {f["extension"] for f in result["files"]} == {".pdf", ".py", ".png"}


def test_scan_subdirectory(workspace):
    envelope = scan(build_registry(workspace), directory="images")

    assert envelope["ok"] is True
    assert envelope["result"]["file_count"] == 1
    assert envelope["result"]["files"][0]["relative_path"] == "c.png"


def test_max_files_reaches_tool(workspace):
    envelope = scan(build_registry(workspace), directory=".", max_files=2)

    assert envelope["ok"] is True
    assert envelope["result"]["file_count"] == 2
    assert envelope["result"]["truncated"] is True


@pytest.mark.parametrize(
    "bad_directory",
    [
        "..",
        "../",
        "images/../../",
        "C:/Windows",
        "/etc",
    ],
)
def test_reject_path_escape(workspace, bad_directory):
    envelope = scan(build_registry(workspace), directory=bad_directory)

    # 越界不是崩溃，而是返回给模型的一条失败结果
    assert envelope["ok"] is False
    assert envelope["tool_name"] == "scan_directory"
    assert envelope["error"] == "ValueError"
    assert "directory" in envelope["message"]


def test_reject_out_of_range_max_files(workspace):
    for bad in (0, 501):
        envelope = scan(build_registry(workspace), directory=".", max_files=bad)
        assert envelope["ok"] is False
        assert envelope["error"] == "ToolArgumentsError"
        assert "max_files" in envelope["message"]


def test_error_message_does_not_leak_absolute_path(workspace):
    # 这条消息会被塞进 role="tool" 交给模型，不能带出本机路径
    envelope = scan(build_registry(workspace), directory="nope")

    assert envelope["ok"] is False
    assert envelope["error"] == "FileNotFoundError"
    assert envelope["message"] == "目录不存在: nope"
    assert str(workspace) not in envelope["message"]


def test_file_instead_of_directory_message_is_relative(workspace):
    envelope = scan(build_registry(workspace), directory="a.pdf")

    assert envelope["ok"] is False
    assert envelope["error"] == "NotADirectoryError"
    assert envelope["message"] == "不是有效目录: a.pdf"
    assert str(workspace) not in envelope["message"]


def test_schema_marks_directory_required():
    registry = build_registry("workspace/input")

    schema = registry.to_openai_tools()[0]["function"]["parameters"]

    assert "directory" in schema["properties"]
    assert "max_files" in schema["properties"]
    assert schema["required"] == ["directory"]
    assert schema["properties"]["max_files"]["default"] == 100
