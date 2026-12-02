"""把具体工具装配进 ToolRegistry。

这里是"业务"和"机制"的交界处：注册中心保持通用，
文件扫描工具的参数定义、目录边界约束都集中放在这里。

以后换成代码审计 Agent，只需要在这个文件里换掉工具集合。
"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.core.tool_registry import ToolRegistry
from app.tools.directory_analyzer import (
    DEFAULT_MAX_SCAN_FILES,
    DEFAULT_TOP_N,
    analyze_directory,
)
from app.tools.dir_lister import DEFAULT_MAX_DIRECTORIES, list_directories
from app.tools.file_scanner import scan_directory

DEFAULT_WORKSPACE = "workspace/input"


def workspace_label(workspace_root: str | Path) -> str:
    """给模型看的根目录称呼。

    提示词会进模型上下文，所以不能把 C:\\Users\\<用户名>\\... 这种绝对路径写进去。
    传相对路径就原样保留（demo/sample_workspace），
    传绝对路径只取最后一段目录名（sample_workspace）。
    """
    path = Path(workspace_root)
    if path.is_absolute():
        return path.name
    return path.as_posix()


@contextmanager
def _sanitized_errors(directory: str):
    """把 handler 抛出的异常改写成"只含相对路径"的说法。

    这些消息最终会被塞进 role="tool" 交给模型，而 Python 侧的异常消息里
    往往带着解析后的绝对路径（例如 C:\\Users\\<用户名>\\...\\workspace\\input\\资料）。
    模型只需要知道"哪个相对目录出了问题"，不需要知道用户的本机目录结构。

    异常类型保持不变（去掉原始异常链），Registry 统计的 error 字段因此仍然准确。
    ValueError 不在这里处理：路径越界本身就是要原样告诉模型的语义错误。
    """
    try:
        yield
    except FileNotFoundError:
        raise FileNotFoundError(f"目录不存在: {directory}") from None
    except NotADirectoryError:
        raise NotADirectoryError(f"不是有效目录: {directory}") from None
    except PermissionError:
        raise PermissionError(f"无权访问目录: {directory}") from None
    except OSError as exc:
        raise RuntimeError(f"文件系统操作失败: {type(exc).__name__}") from None




class ScanDirectoryArgs(BaseModel):
    """scan_directory 工具的参数。"""

    # extra="forbid"：模型多传了没定义的字段会直接报错，
    # 而不是被静默忽略——静默忽略会让模型误以为自己传对了。
    model_config = ConfigDict(extra="forbid")

    directory: str = Field(
        description=(
            "相对 workspace 根目录的子目录路径，'.' 表示根目录本身。"
            "不接受绝对路径，也不允许包含 '..'"
        )
    )
    max_files: int = Field(
        default=100,
        ge=1,
        le=500,
        description="最多返回多少个文件，避免一次把目录全量塞进模型上下文",
    )
    offset: int = Field(
        default=0,
        ge=0,
        description=(
            "从第几个文件开始返回，用于分页。首次查询传 0；"
            "后续页传上一页返回的 next_offset"
        ),
    )


class ListDirectoriesArgs(BaseModel):
    """list_directories 工具的参数。"""

    model_config = ConfigDict(extra="forbid")

    # 有默认值。模型不知道从哪一层开始时，直接列根目录是安全的起点
    directory: str = Field(
        default=".",
        description=(
            "相对 workspace 根目录的目录路径，'.' 表示根目录本身。"
            "不接受绝对路径，也不允许包含 '..'"
        ),
    )
    max_directories: int = Field(
        default=DEFAULT_MAX_DIRECTORIES,
        ge=1,
        le=500,
        description="最多返回多少个直接子目录",
    )


class AnalyzeDirectoryArgs(BaseModel):
    """analyze_directory 工具的参数。"""

    model_config = ConfigDict(extra="forbid")

    directory: str = Field(
        default=".",
        description=(
            "相对 workspace 根目录的目录路径，'.' 表示根目录本身。"
            "不接受绝对路径，也不允许包含 '..'"
        ),
    )
    top_n: int = Field(
        default=DEFAULT_TOP_N,
        ge=1,
        le=50,
        description="返回最大的几个文件，默认 5",
    )
    max_files: int = Field(
        default=DEFAULT_MAX_SCAN_FILES,
        ge=1,
        le=50000,
        description=(
            "最多统计多少个文件，超过即 truncated=true 且 total_file_count 为 null"
        ),
    )


def _resolve_within(workspace_root: Path, directory: str) -> Path:
    """把相对目录解析成真实路径，并强制它留在 workspace 之内。

    模型给出的参数不能直接当路径用。这一层拒绝：
    - 绝对路径（C:/Windows、/etc/passwd）
    - 含 '..' 的穿越路径
    - 借符号链接跳出去的路径（resolve 之后再复核一次边界）
    """
    raw = Path(directory)

    if raw.is_absolute():
        raise ValueError(f"directory 必须是相对路径，收到绝对路径: {directory}")
    if ".." in raw.parts:
        raise ValueError(f"directory 不允许包含 '..': {directory}")

    root = workspace_root.expanduser().resolve()
    target = (root / raw).resolve()

    if target != root and root not in target.parents:
        raise ValueError(f"directory 越出 workspace 边界: {directory}")

    return target


def build_registry(workspace_root: str | Path = DEFAULT_WORKSPACE) -> ToolRegistry:
    """创建并初始化工具注册中心。"""
    root = Path(workspace_root)
    registry = ToolRegistry()

    def handle_scan_directory(
        directory: str, max_files: int, offset: int = 0
    ) -> dict[str, Any]:
        with _sanitized_errors(directory):
            target = _resolve_within(root, directory)
            return scan_directory(str(target), max_files=max_files, offset=offset)

    def handle_list_directories(
        directory: str = ".", max_directories: int = DEFAULT_MAX_DIRECTORIES
    ) -> dict[str, Any]:
        with _sanitized_errors(directory):
            target = _resolve_within(root, directory)
            result = list_directories(str(target), max_directories=max_directories)

        # 工具内部回显的是它收到的路径，也就是上面的绝对路径。
        # 换成模型给的那个相对写法再交出去，否则绝对路径会跟着结果进模型上下文。
        result["directory"] = directory
        return result

    def handle_analyze_directory(
        directory: str = ".",
        top_n: int = DEFAULT_TOP_N,
        max_files: int = DEFAULT_MAX_SCAN_FILES,
    ) -> dict[str, Any]:
        with _sanitized_errors(directory):
            target = _resolve_within(root, directory)
            result = analyze_directory(
                str(target), top_n=top_n, max_files=max_files
            )

        # 同上：回显用相对写法，不外泄本机路径
        result["directory"] = directory
        return result

    registry.register(
        name="scan_directory",
        description=(
            "递归扫描 workspace 内指定目录，返回**逐个文件**的元数据列表"
            "（文件名、相对路径、扩展名、大小、修改时间）。"
            "只读操作，不会读取文件内容，也不会移动或删除文件。"
            "支持分页：offset 指定起点，max_files 指定每页条数，"
            "返回的 next_offset 为 null 才表示已经取到最后一页。"
            "适合「把具体文件列给我看」「逐个列出这些文件」这类需求。"
            "如果只是要总数、分类统计、类型分布、最大文件排序，"
            "改用 analyze_directory，不要用本工具把整库明细搬进上下文。"
            "如果返回 truncated=true，说明后面还有数据，"
            "不得把这一页描述成完整统计结果，可继续用 next_offset 取下一页。"
        ),
        args_model=ScanDirectoryArgs,
        handler=handle_scan_directory,
    )

    registry.register(
        name="list_directories",
        description=(
            "列出指定目录下的直接子目录名。不递归、不返回文件、不返回绝对路径。"
            "在扫描文件之前先用它了解目录结构，不要凭猜测填写目录名。"
            "返回 truncated 为 true 时，说明子目录数量被 max_directories 截断。"
        ),
        args_model=ListDirectoriesArgs,
        handler=handle_list_directories,
    )

    registry.register(
        name="analyze_directory",
        description=(
            "递归统计 workspace 内指定目录，由 Python 完成计算，只返回聚合结果："
            "文件总数、各一级目录的文件数、扩展名分布、总字节数、最大的 N 个文件。"
            "只读元数据，不读文件内容，也不返回完整文件清单。"
            "整体统计、分类统计、文件类型分布、最大文件排序，都优先用它。"
            "根目录下的文件在 category_counts 里归为 root。"
            "如果 truncated=true，说明达到统计上限，total_file_count 为 null，"
            "此时不得把结果描述成完整统计。"
        ),
        args_model=AnalyzeDirectoryArgs,
        handler=handle_analyze_directory,
    )

    return registry
