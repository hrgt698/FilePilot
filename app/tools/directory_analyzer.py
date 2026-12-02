"""Directory Analyzer：在 Python 侧把整个目录算完，只把统计结果交给模型。

和 scan_directory 的分工：
- scan_directory：把文件**逐条**给你看，支持 offset 分页——适合"列出这些文件"
- analyze_directory：替你**数清楚**，一次算完——适合"统计、分类、排序"

为什么需要它：1000 个文件的元数据全量回灌给模型，光文件条目就上万 tokens，
而且"数个数、排个序"这类确定性计算交给模型做还可能出错。
计算交给 Python，模型只负责理解需求、选择工具、解释结果。

实现上是流式聚合：不保存所有文件的完整元数据，内存只随 category / extension
的种类增长，不随文件数量增长。
"""

from __future__ import annotations

import heapq
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.tools.file_scanner import get_extension, iter_file_entries, validate_root

# 返回最大的几个文件
DEFAULT_TOP_N = 5

# 单次最多统计多少个文件。
# 统计本身是流式的，内存不吃紧，这个上限主要是给耗时兜底：
# 十万级文件也能跑，但没必要在一次工具调用里拖住对话。
DEFAULT_MAX_SCAN_FILES = 5000

# 直接放在根目录下的文件，统一归到这个分类
ROOT_CATEGORY = "root"


@dataclass
class _LargestCandidate:
    """Top N 的候选。只存必要字段，不存完整元数据。"""

    size_bytes: int
    relative_path: str
    name: str
    extension: str

    def __lt__(self, other: "_LargestCandidate") -> bool:
        """定义"谁更该被淘汰"，让堆顶始终是最差的那个候选。

        - 大小更小的先淘汰
        - 大小相同则路径更大的先淘汰
        最终留在堆里的是"大小降序、同大小路径升序"的前 N 个。
        """
        if self.size_bytes != other.size_bytes:
            return self.size_bytes < other.size_bytes
        return self.relative_path > other.relative_path

    def beats(self, other: "_LargestCandidate") -> bool:
        """是否比堆顶更值得保留。"""
        if self.size_bytes != other.size_bytes:
            return self.size_bytes > other.size_bytes
        return self.relative_path < other.relative_path

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "relative_path": self.relative_path,
            "extension": self.extension,
            "size_bytes": self.size_bytes,
        }


def _sorted_counts(counter: Counter) -> dict[str, int]:
    """按数量降序、同数量按键升序输出，保证结果可复现。"""
    return {
        key: count
        for key, count in sorted(counter.items(), key=lambda item: (-item[1], item[0]))
    }


def analyze_directory(
    directory: str,
    top_n: int = DEFAULT_TOP_N,
    max_files: int = DEFAULT_MAX_SCAN_FILES,
) -> dict:
    """
    递归统计指定目录，返回聚合结果（不含任何单个文件的完整清单）。

    返回结构：
    {
        "ok": true,
        "directory": 查询目录（回显）,
        "scanned_file_count": 实际统计到的文件数量,
        "total_file_count": 完整时为总数；truncated 时为 null,
        "truncated": 是否因触达 max_files 而提前停止,
        "total_size_bytes": 统计到的文件总大小,
        "category_counts": {一级分类: 文件数},
        "extension_counts": {扩展名: 文件数},
        "largest_files": [最大的 N 个文件]
    }

    根目录下的文件归入 "root" 分类。
    不读取文件内容，不修改文件。
    """
    if isinstance(top_n, bool) or not isinstance(top_n, int):
        raise TypeError("top_n 必须是整数")
    if top_n <= 0:
        raise ValueError("top_n 必须大于 0")
    if isinstance(max_files, bool) or not isinstance(max_files, int):
        raise TypeError("max_files 必须是整数")
    if max_files <= 0:
        raise ValueError("max_files 必须大于 0")

    root = validate_root(directory)

    scanned = 0
    total_size = 0
    category_counts: Counter = Counter()
    extension_counts: Counter = Counter()
    largest: list[_LargestCandidate] = []
    truncated = False

    for relative_path, stat in iter_file_entries(root):
        # 多探一个：只有确实存在第 max_files + 1 个文件时才判定为截断，
        # 恰好等于上限不误报
        if scanned >= max_files:
            truncated = True
            break

        scanned += 1
        size = stat.st_size
        total_size += size

        name = Path(relative_path).name
        extension = get_extension(name)

        # 分类 = 相对路径的第一段；没有 "/" 说明直接放在根目录
        category = (
            relative_path.split("/", 1)[0]
            if "/" in relative_path
            else ROOT_CATEGORY
        )
        category_counts[category] += 1
        extension_counts[extension] += 1

        candidate = _LargestCandidate(
            size_bytes=size,
            relative_path=relative_path,
            name=name,
            extension=extension,
        )
        if len(largest) < top_n:
            heapq.heappush(largest, candidate)
        elif candidate.beats(largest[0]):
            heapq.heapreplace(largest, candidate)

    # 堆里是无序的，输出前按"大小降序、同大小路径升序"整理一次（只有 N 个元素）
    ordered = sorted(largest, key=lambda item: (-item.size_bytes, item.relative_path))

    return {
        "ok": True,
        "directory": directory,
        "scanned_file_count": scanned,
        # 统计完整时给准确数字；被截断时给 null，避免把"扫到的数量"冒充成"总数"
        "total_file_count": None if truncated else scanned,
        "truncated": truncated,
        "total_size_bytes": total_size,
        "category_counts": _sorted_counts(category_counts),
        "extension_counts": _sorted_counts(extension_counts),
        "largest_files": [item.as_dict() for item in ordered],
    }
