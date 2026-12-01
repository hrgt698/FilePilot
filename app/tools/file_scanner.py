"""File Scanner：把文件系统状态转换成结构化数据。

当前版本只读取文件元数据（文件名 / 相对路径 / 扩展名 / 大小 / 修改时间），
不读取文件内容，不移动、不删除、不重命名任何文件。

内置两项资源控制：
- max_files：单次扫描最多返回多少个文件，防止上下文被撑爆
- truncated：本次结果是否因触达上限而被截断
"""

import os
from datetime import datetime
from pathlib import Path

# 单次扫描默认返回上限。
# 一条文件记录序列化后约 50 tokens，200 条约 1 万 tokens，留给后续推理足够余量。
DEFAULT_MAX_FILES = 200

# 可视为「复合后缀」的压缩尾部，用于把 .tar.gz / .tar.zst 这类完整识别出来
_COMPOUND_TAILS = frozenset(
    {".gz", ".bz2", ".xz", ".zst", ".z", ".lz", ".lzma", ".br", ".sz"}
)


def get_extension(name: str) -> str:
    """返回文件扩展名（统一小写），支持 .tar.gz 这类复合后缀。

    - "archive.tar.gz"   -> ".tar.gz"
    - "paper.PDF"        -> ".pdf"
    - "makefile"         -> ""      （无扩展名）
    - ".gitignore"       -> ""      （纯点文件不算扩展名）
    """
    suffixes = [item.lower() for item in Path(name).suffixes]
    if (
        len(suffixes) >= 2
        and suffixes[-2] == ".tar"
        and suffixes[-1] in _COMPOUND_TAILS
    ):
        return suffixes[-2] + suffixes[-1]
    return Path(name).suffix.lower()


def scan_directory(directory: str, max_files: int = DEFAULT_MAX_FILES) -> dict:
    """
    扫描指定目录，返回文件基本信息。

    返回结构：
    {
        "file_count": 本次返回的文件数量（不代表目录实际总文件数）,
        "truncated": 是否因触达 max_files 而提前停止,
        "files": [ {name, relative_path, extension, size_bytes, modified_at}, ... ]
    }

    不读取文件内容，不修改文件。
    """
    if isinstance(max_files, bool) or not isinstance(max_files, int):
        raise TypeError("max_files 必须是整数")
    if max_files <= 0:
        raise ValueError("max_files 必须大于 0")

    root = Path(directory).expanduser()

    if not root.exists():
        raise FileNotFoundError(f"目录不存在: {directory}")
    if not root.is_dir():
        raise NotADirectoryError(f"不是有效目录: {directory}")
    if root.is_symlink():
        raise ValueError("暂不允许扫描符号链接目录")

    root = root.resolve()

    results: list[dict] = []
    truncated = False

    def walk(current: Path) -> None:
        nonlocal truncated

        with os.scandir(current) as entries:
            # 按名称排序，保证多次扫描结果顺序稳定，截断位置也可复现
            for entry in sorted(entries, key=lambda e: e.name):
                # 已经触达上限：逐层退出，不再遍历剩余目录
                if truncated:
                    return

                path = Path(entry.path)

                # 跳过符号链接，避免越过指定目录边界
                if entry.is_symlink():
                    continue

                if entry.is_dir(follow_symlinks=False):
                    walk(path)
                elif entry.is_file(follow_symlinks=False):
                    # 多探一个文件：只有确实存在第 max_files + 1 个文件时，
                    # 才判定为截断，避免「恰好等于上限」被误报
                    if len(results) >= max_files:
                        truncated = True
                        return

                    stat = entry.stat(follow_symlinks=False)
                    results.append(
                        {
                            "name": path.name,
                            "relative_path": path.relative_to(root).as_posix(),
                            "extension": get_extension(path.name),
                            "size_bytes": stat.st_size,
                            "modified_at": datetime.fromtimestamp(
                                stat.st_mtime
                            ).astimezone().isoformat(timespec="seconds"),
                        }
                    )

    walk(root)

    return {
        "file_count": len(results),
        "truncated": truncated,
        "files": results,
    }
