"""Directory Lister：列出指定目录的**直接**子目录。

和 scan_directory 互补：
- scan_directory 回答"这里有哪些文件"
- list_directories 回答"这里分了几类"

刻意不递归。模型需要一层一层探索：先看有哪几个分类，再决定扫哪个。
一次把整棵目录树塞进上下文，既浪费 tokens，也让"下一步该做什么"变得模糊。
"""

import os
from pathlib import Path

# 单次最多返回多少个直接子目录。
# 正常个人资料目录一层不会超过几十个分类，100 已经足够宽松。
DEFAULT_MAX_DIRECTORIES = 100


def list_directories(
    directory: str, max_directories: int = DEFAULT_MAX_DIRECTORIES
) -> dict:
    """
    列出目录下的直接子目录，不递归、不读文件。

    返回结构：
    {
        "directory": 查询的目录（原样回显，方便模型把结果和调用对上）,
        "directory_count": 本次返回的直接子目录数量,
        "truncated": 是否因触达 max_directories 而提前停止,
        "directories": ["images", "papers", ...]
    }

    只返回目录名，不返回绝对路径：这个结果会进模型上下文。
    """
    if isinstance(max_directories, bool) or not isinstance(max_directories, int):
        raise TypeError("max_directories 必须是整数")
    if max_directories <= 0:
        raise ValueError("max_directories 必须大于 0")

    root = Path(directory).expanduser()

    if not root.exists():
        raise FileNotFoundError(f"目录不存在: {directory}")
    if not root.is_dir():
        raise NotADirectoryError(f"不是有效目录: {directory}")
    if root.is_symlink():
        raise ValueError("暂不允许列出符号链接目录")

    root = root.resolve()

    names: list[str] = []
    truncated = False

    with os.scandir(root) as entries:
        # 按名称排序：多次调用结果稳定，截断位置也可复现
        for entry in sorted(entries, key=lambda e: e.name):
            # 跳过符号链接。指向 workspace 外面的目录链接不该被当作可探索的分类
            if entry.is_symlink():
                continue
            # 只看目录，文件留给 scan_directory
            if not entry.is_dir(follow_symlinks=False):
                continue

            # 多探一个目录：只有确实存在第 max_directories + 1 个目录时才算截断，
            # 避免"恰好等于上限"被误报
            if len(names) >= max_directories:
                truncated = True
                break

            names.append(entry.name)

    return {
        "directory": directory,
        "directory_count": len(names),
        "truncated": truncated,
        "directories": names,
    }
