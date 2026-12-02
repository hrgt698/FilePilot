"""工具装配层测试：重点是"模型给的路径不能越出 workspace"。

tool_registry 只保证参数类型合法，
"这个路径能访问哪里"是 tool_setup 的责任，必须单独测。
"""

import json

import pytest

from app.core.tool_setup import build_registry, workspace_label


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


# ---------- list_directories ----------


def list_dirs(registry, **arguments):
    return registry.execute("list_directories", arguments)


def test_all_tools_registered():
    registry = build_registry("workspace/input")

    assert set(registry.names()) == {
        "scan_directory",
        "list_directories",
        "analyze_directory",
    }


def test_list_dirs_defaults_to_root(workspace):
    envelope = list_dirs(build_registry(workspace))

    # directory 有默认值 "."，模型不知道该从哪一层开始时可以直接调
    assert envelope["ok"] is True
    assert envelope["result"]["directories"] == ["images"]


def test_list_dirs_subdirectory(workspace):
    (workspace / "images" / "nested").mkdir()

    envelope = list_dirs(build_registry(workspace), directory="images")

    assert envelope["result"]["directories"] == ["nested"]


@pytest.mark.parametrize(
    "bad_directory",
    ["..", "../", "images/../../", "C:/Windows", "/etc"],
)
def test_list_dirs_rejects_path_escape(workspace, bad_directory):
    envelope = list_dirs(build_registry(workspace), directory=bad_directory)

    assert envelope["ok"] is False
    assert envelope["tool_name"] == "list_directories"
    assert envelope["error"] == "ValueError"


def test_list_dirs_error_message_does_not_leak_absolute_path(workspace):
    envelope = list_dirs(build_registry(workspace), directory="nope")

    assert envelope["ok"] is False
    assert envelope["error"] == "FileNotFoundError"
    assert envelope["message"] == "目录不存在: nope"
    assert str(workspace) not in envelope["message"]


def test_missing_directory_is_reported_by_both_tools(workspace):
    """两个工具对同一个坏目录给出的说法要一致，模型不必区分是哪层报的错。"""
    registry = build_registry(workspace)

    scan_envelope = scan(registry, directory="nope")
    list_envelope = list_dirs(registry, directory="nope")

    assert scan_envelope["message"] == list_envelope["message"]


def test_list_dirs_result_does_not_leak_absolute_path(workspace):
    """工具内部回显的路径必须是模型给的那个相对写法。

    这条回归来自真实运行：handler 把解析后的绝对路径传给 list_directories，
    工具又原样回显，结果整条本机路径跟着 role="tool" 消息进了模型上下文。
    """
    envelope = list_dirs(build_registry(workspace))

    assert envelope["ok"] is True
    assert envelope["result"]["directory"] == "."
    assert str(workspace) not in json.dumps(envelope, ensure_ascii=False)


def test_list_dirs_echoes_relative_subdirectory(workspace):
    envelope = list_dirs(build_registry(workspace), directory="images")

    assert envelope["result"]["directory"] == "images"
    assert str(workspace) not in json.dumps(envelope, ensure_ascii=False)


def test_scan_result_does_not_leak_absolute_path(workspace):
    """两个工具的结果信封都不能带本机路径，模型上下文里只该有相对路径。"""
    envelope = scan(build_registry(workspace), directory=".")

    assert envelope["ok"] is True
    assert str(workspace) not in json.dumps(envelope, ensure_ascii=False)


def test_list_dirs_schema_has_default_directory():
    registry = build_registry("workspace/input")
    tools = {tool["function"]["name"]: tool for tool in registry.to_openai_tools()}

    schema = tools["list_directories"]["function"]["parameters"]

    # directory 有默认值，所以没有必填字段；Pydantic 此时不会输出 required 键
    assert schema.get("required", []) == []
    assert schema["properties"]["max_directories"]["default"] == 100


# ---------- 切换工作区 ----------


def test_workspace_label_keeps_relative_path():
    assert workspace_label("workspace/input") == "workspace/input"
    assert workspace_label("demo\\sample_workspace") == "demo/sample_workspace"


def test_workspace_label_hides_absolute_path(tmp_path):
    """提示词会进模型上下文，绝对路径只能退化成目录名。"""
    label = workspace_label(tmp_path)

    assert label == tmp_path.name
    assert str(tmp_path) not in label


def test_registry_binds_custom_root(tmp_path):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "a.txt").write_text("x")
    registry = build_registry(tmp_path)

    envelope = registry.execute("list_directories", {"directory": "."})
    assert envelope["result"]["directories"] == ["docs"]

    envelope = registry.execute("scan_directory", {"directory": "docs"})
    assert envelope["result"]["file_count"] == 1


# ---------- 分页透传 ----------


def test_offset_reaches_tool(workspace):
    registry = build_registry(workspace)

    first = scan(registry, directory=".", max_files=2, offset=0)
    second = scan(registry, directory=".", max_files=2, offset=first["result"]["next_offset"])

    assert first["result"]["next_offset"] == 2
    assert second["result"]["offset"] == 2
    assert {f["name"] for f in first["result"]["files"]} != {
        f["name"] for f in second["result"]["files"]
    }


def test_negative_offset_is_an_envelope(workspace):
    envelope = scan(build_registry(workspace), directory=".", offset=-1)

    assert envelope["ok"] is False
    assert envelope["error"] == "ToolArgumentsError"
    assert "offset" in envelope["message"]


def test_schema_exposes_offset():
    registry = build_registry("workspace/input")
    schema = registry.to_openai_tools()[0]["function"]["parameters"]

    assert schema["properties"]["offset"]["default"] == 0
    assert schema["properties"]["offset"]["minimum"] == 0


# ---------- analyze_directory ----------


def analyze(registry, **arguments):
    return registry.execute("analyze_directory", arguments)


def test_analyze_workspace_root(workspace):
    envelope = analyze(build_registry(workspace))

    assert envelope["ok"] is True
    result = envelope["result"]
    assert result["total_file_count"] == 3
    assert result["category_counts"] == {"root": 2, "images": 1}
    assert result["truncated"] is False


@pytest.mark.parametrize(
    "bad_directory",
    ["..", "../", "images/../../", "C:/Windows", "/etc"],
)
def test_analyze_rejects_path_escape(workspace, bad_directory):
    envelope = analyze(build_registry(workspace), directory=bad_directory)

    assert envelope["ok"] is False
    assert envelope["tool_name"] == "analyze_directory"
    assert envelope["error"] == "ValueError"


def test_analyze_error_message_is_relative(workspace):
    envelope = analyze(build_registry(workspace), directory="nope")

    assert envelope["ok"] is False
    assert envelope["error"] == "FileNotFoundError"
    assert envelope["message"] == "目录不存在: nope"
    assert str(workspace) not in envelope["message"]


def test_analyze_result_does_not_leak_absolute_path(workspace):
    envelope = analyze(build_registry(workspace), directory=".")

    assert envelope["result"]["directory"] == "."
    assert str(workspace) not in json.dumps(envelope, ensure_ascii=False)


def test_analyze_out_of_range_top_n(workspace):
    for bad in (0, 51):
        envelope = analyze(build_registry(workspace), top_n=bad)
        assert envelope["ok"] is False
        assert envelope["error"] == "ToolArgumentsError"
        assert "top_n" in envelope["message"]


def test_analyze_schema_defaults():
    registry = build_registry("workspace/input")
    tools = {tool["function"]["name"]: tool for tool in registry.to_openai_tools()}

    schema = tools["analyze_directory"]["function"]["parameters"]

    assert schema["properties"]["directory"]["default"] == "."
    assert schema["properties"]["top_n"]["default"] == 5
    assert schema["properties"]["max_files"]["default"] == 5000
    assert schema.get("required", []) == []




