"""把具体工具装配进 ToolRegistry。

这里是"业务"和"机制"的交界处：注册中心保持通用，
文件扫描工具的参数定义、目录边界约束都集中放在这里。

以后换成代码审计 Agent，只需要在这个文件里换掉工具集合。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.core.tool_registry import ToolRegistry
from app.tools.file_scanner import scan_directory

DEFAULT_WORKSPACE = "workspace/input"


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

    def handle_scan_directory(directory: str, max_files: int) -> dict[str, Any]:
        try:
            target = _resolve_within(root, directory)
            return scan_directory(str(target), max_files=max_files)
        # 这里做"错误信息脱敏"。
        # scan_directory 抛出的异常消息里带着解析后的绝对路径
        # （例如 Windows 的 C:\Users\<用户名>\...\workspace\input\资料），
        # 而这条消息最终会被塞进 role="tool" 的消息交给模型。
        # 模型只需要知道"哪个相对目录出了问题"，不需要知道用户的本机目录结构。
        # 异常类型保持不变，Registry 统计的 error 字段因此仍然准确。
        except FileNotFoundError:
            raise FileNotFoundError(f"目录不存在: {directory}") from None
        except NotADirectoryError:
            raise NotADirectoryError(f"不是有效目录: {directory}") from None
        except PermissionError:
            raise PermissionError(f"无权访问目录: {directory}") from None
        except OSError as exc:
            raise RuntimeError(
                f"文件系统操作失败: {type(exc).__name__}"
            ) from None

    registry.register(
        name="scan_directory",
        description=(
            "扫描 workspace 内指定目录，返回文件元数据列表"
            "（文件名、相对路径、扩展名、大小、修改时间）。"
            "只读操作，不会读取文件内容，也不会移动或删除文件。"
            "返回结果中的 truncated 为 true 时，说明结果被 max_files 截断，并非目录全集。"
        ),
        args_model=ScanDirectoryArgs,
        handler=handle_scan_directory,
    )

    return registry
