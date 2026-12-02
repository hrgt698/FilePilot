"""File Scanner：把文件系统状态转换成结构化数据。

当前版本只读取文件元数据（文件名 / 相对路径 / 扩展名 / 大小 / 修改时间），
不读取文件内容，不移动、不删除、不重命名任何文件。

内置三项资源控制：
- max_files：单页最多返回多少个文件，防止上下文被撑爆
- offset：从第几个文件开始返回，配合 max_files 实现分页
- next_offset：下一页的起点，为 None 表示已经取到最后一页

遍历顺序固定为「同一层按名称升序 + 深度优先」，保证同一份目录内容
反复分页时顺序一致，不会出现重复或遗漏。
目录内容在两次分页之间发生变化时，基于 offset 的分页会整体位移——
这一版先接受这个限制，后面再考虑基于路径游标的分页。
"""

import os
from datetime import datetime
from pathlib import Path

# 单页默认返回上限。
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


def validate_root(directory: str) -> Path:
    """校验扫描根目录并返回解析后的真实路径。

    scan_directory 和 analyze_directory 共用这一层，保证两个工具对
    "目录不存在 / 传的是文件 / 传的是符号链接" 给出完全一致的异常与说法。
    """
    root = Path(directory).expanduser()

    if not root.exists():
        raise FileNotFoundError(f"目录不存在: {directory}")
    if not root.is_dir():
        raise NotADirectoryError(f"不是有效目录: {directory}")
    if root.is_symlink():
        raise ValueError("暂不允许扫描符号链接目录")

    return root.resolve()


def iter_file_entries(root: Path):
    """按稳定顺序产出 (relative_path, stat)：深度优先，同一层按名称升序。

    这是扫描与统计共用的唯一遍历实现——分页顺序、符号链接跳过、扩展名识别
    都从这一处来，避免两个工具各写一套然后慢慢漂移。

    只产出普通文件（跳过符号链接与目录本身），不读文件内容，不做数量限制。
    "最多取多少个"由调用方自己 break，这样"多探一个"的判定留给调用方决定。
    """
    def walk(current: Path):
        with os.scandir(current) as entries:
            # 按名称排序，保证多次扫描（以及多页之间）顺序稳定
            for entry in sorted(entries, key=lambda e: e.name):
                path = Path(entry.path)

                # 跳过符号链接，避免越过指定目录边界
                if entry.is_symlink():
                    continue

                if entry.is_dir(follow_symlinks=False):
                    yield from walk(path)
                elif entry.is_file(follow_symlinks=False):
                    yield (
                        path.relative_to(root).as_posix(),
                        entry.stat(follow_symlinks=False),
                    )

    return walk(root)


def scan_directory(
    directory: str,
    max_files: int = DEFAULT_MAX_FILES,
    offset: int = 0,
) -> dict:
    """
    扫描指定目录，返回文件基本信息。支持 offset 分页。

    返回结构：
    {
        "file_count": 本页实际返回的文件数量（不代表目录总文件数）,
        "offset": 本页起点（原样回显，方便对账）,
        "truncated": 本页之后是否还有数据,
        "next_offset": 下一页的 offset；None 表示已是最后一页,
        "files": [ {name, relative_path, extension, size_bytes, modified_at}, ... ]
    }

    truncated 与 next_offset 的关系：
    - truncated=true  → next_offset = offset + file_count（还有下一页）
    - truncated=false → next_offset = null（本页就是最后一批）

    不读取文件内容，不修改文件。
    """
    if isinstance(max_files, bool) or not isinstance(max_files, int):
        raise TypeError("max_files 必须是整数")
    if max_files <= 0:
        raise ValueError("max_files 必须大于 0")
    if isinstance(offset, bool) or not isinstance(offset, int):
        raise TypeError("offset 必须是整数")
    if offset < 0:
        raise ValueError("offset 不能为负数")

    root = validate_root(directory)

    results: list[dict] = []
    truncated = False
    matched = 0  # 已经数过的文件序号（从 0 开始），用来和 offset 对齐

    for relative_path, stat in iter_file_entries(root):
        # 还在 offset 之前：只计数，不收集
        if matched < offset:
            matched += 1
            continue

        # 多探一个文件：只有确实存在第 max_files + 1 个待返回的文件时，
        # 才判定"后面还有数据"，避免"恰好等于一页"被误报成还有下一页
        if len(results) >= max_files:
            truncated = True
            break

        name = Path(relative_path).name
        results.append(
            {
                "name": name,
                "relative_path": relative_path,
                "extension": get_extension(name),
                "size_bytes": stat.st_size,
                "modified_at": datetime.fromtimestamp(
                    stat.st_mtime
                ).astimezone().isoformat(timespec="seconds"),
            }
        )
        matched += 1

    return {
        "file_count": len(results),
        "offset": offset,
        "truncated": truncated,
        "next_offset": offset + len(results) if truncated else None,
        "files": results,
    }
