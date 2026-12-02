"""Directory Analyzer 的单元测试。

验证的是"Python 算得准"，而不是"模型答得漂亮"：
每个断言都对着真实的目录内容，不依赖模型输出。
"""

import os
from pathlib import Path

import pytest

from app.tools.directory_analyzer import analyze_directory


def write_file(path: Path, content: str = "x") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


# ---------- 基础结构 ----------


def test_empty_directory(tmp_path):
    result = analyze_directory(str(tmp_path))

    assert result["ok"] is True
    assert result["scanned_file_count"] == 0
    assert result["total_file_count"] == 0
    assert result["truncated"] is False
    assert result["total_size_bytes"] == 0
    assert result["category_counts"] == {}
    assert result["extension_counts"] == {}
    assert result["largest_files"] == []


def test_root_level_files_are_categorized_as_root(tmp_path):
    write_file(tmp_path / "a.txt")
    write_file(tmp_path / "b.pdf")

    result = analyze_directory(str(tmp_path))

    assert result["category_counts"] == {"root": 2}
    assert result["total_file_count"] == 2


def test_nested_directories_use_first_level_only(tmp_path):
    write_file(tmp_path / "papers" / "p1.pdf")
    write_file(tmp_path / "papers" / "deep" / "p2.pdf")
    write_file(tmp_path / "images" / "i.png")
    write_file(tmp_path / "loose.txt")

    result = analyze_directory(str(tmp_path))

    # 分类只看第一级："papers/deep/p2.pdf" 也算 papers
    assert result["category_counts"] == {"papers": 2, "images": 1, "root": 1}
    assert result["total_file_count"] == 4


def test_extension_distribution(tmp_path):
    write_file(tmp_path / "a.pdf")
    write_file(tmp_path / "b.pdf")
    write_file(tmp_path / "c.tar.gz")
    write_file(tmp_path / "makefile")  # 无扩展名

    result = analyze_directory(str(tmp_path))

    assert result["extension_counts"] == {".pdf": 2, ".tar.gz": 1, "": 1}


def test_total_size_is_sum_of_files(tmp_path):
    write_file(tmp_path / "a.txt", "12345")
    write_file(tmp_path / "sub" / "b.txt", "123")

    result = analyze_directory(str(tmp_path))

    assert result["total_size_bytes"] == 8


def test_root_category_and_nested_share_total(tmp_path):
    write_file(tmp_path / "root.txt", "1")
    write_file(tmp_path / "docs" / "nested.txt", "1")

    result = analyze_directory(str(tmp_path))

    assert result["total_file_count"] == 2
    assert sum(result["category_counts"].values()) == 2
    assert sum(result["extension_counts"].values()) == 2


# ---------- Top N ----------


def test_top_n_returns_largest_files(tmp_path):
    write_file(tmp_path / "small.txt", "1")
    write_file(tmp_path / "big.txt", "1234567890")
    write_file(tmp_path / "mid.txt", "12345")

    result = analyze_directory(str(tmp_path), top_n=2)

    sizes = [item["size_bytes"] for item in result["largest_files"]]
    assert sizes == [10, 5]
    assert result["largest_files"][0]["name"] == "big.txt"


def test_top_n_larger_than_file_count(tmp_path):
    write_file(tmp_path / "a.txt", "1")
    write_file(tmp_path / "b.txt", "12")

    result = analyze_directory(str(tmp_path), top_n=10)

    assert len(result["largest_files"]) == 2
    assert [item["size_bytes"] for item in result["largest_files"]] == [2, 1]


def test_equal_sizes_are_ordered_by_relative_path(tmp_path):
    """大小相同时按 relative_path 升序，保证结果确定。"""
    for name in ("c.txt", "a.txt", "b.txt"):
        write_file(tmp_path / name, "12345")

    result = analyze_directory(str(tmp_path), top_n=3)

    assert [item["relative_path"] for item in result["largest_files"]] == [
        "a.txt",
        "b.txt",
        "c.txt",
    ]


def test_equal_sizes_across_categories(tmp_path):
    write_file(tmp_path / "z.txt", "12345")
    write_file(tmp_path / "docs" / "a.txt", "12345")

    result = analyze_directory(str(tmp_path), top_n=2)

    # "docs/a.txt" < "z.txt"
    assert [item["relative_path"] for item in result["largest_files"]] == [
        "docs/a.txt",
        "z.txt",
    ]


def test_largest_files_have_no_full_metadata(tmp_path):
    write_file(tmp_path / "a.txt", "1")

    result = analyze_directory(str(tmp_path))

    assert set(result["largest_files"][0]) == {
        "name",
        "relative_path",
        "extension",
        "size_bytes",
    }
    # 聚合工具不该把整库明细返回
    assert "files" not in result


# ---------- 规模与截断 ----------


def test_1000_files_full_statistics(tmp_path):
    for index in range(1, 1001):
        (tmp_path / f"file_{index:04d}.txt").write_text(f"Test file {index}")

    result = analyze_directory(str(tmp_path), max_files=5000)

    assert result["total_file_count"] == 1000
    assert result["truncated"] is False
    assert result["category_counts"] == {"root": 1000}
    assert result["extension_counts"] == {".txt": 1000}
    # 最大的五个：file_1000 的内容最长（"Test file 1000" 13 字节）
    assert result["largest_files"][0]["name"] == "file_1000.txt"
    assert len(result["largest_files"]) == 5


def test_truncated_when_exceeding_max_files(tmp_path):
    for index in range(1, 6):
        write_file(tmp_path / f"f{index}.txt")

    result = analyze_directory(str(tmp_path), max_files=3)

    assert result["scanned_file_count"] == 3
    # 被截断时不能把"扫到的 3 个"冒充成总数
    assert result["total_file_count"] is None
    assert result["truncated"] is True


def test_exactly_at_limit_is_not_truncated(tmp_path):
    for index in range(1, 4):
        write_file(tmp_path / f"f{index}.txt")

    result = analyze_directory(str(tmp_path), max_files=3)

    assert result["total_file_count"] == 3
    assert result["truncated"] is False


@pytest.mark.parametrize("bad", [0, -1])
def test_invalid_max_files(tmp_path, bad):
    with pytest.raises(ValueError):
        analyze_directory(str(tmp_path), max_files=bad)


@pytest.mark.parametrize("bad", [0, -1])
def test_invalid_top_n(tmp_path, bad):
    with pytest.raises(ValueError):
        analyze_directory(str(tmp_path), top_n=bad)


@pytest.mark.parametrize("bad", [True, "5", 1.5])
def test_top_n_must_be_int(tmp_path, bad):
    with pytest.raises(TypeError):
        analyze_directory(str(tmp_path), top_n=bad)


# ---------- 与 Scanner 一致的边界行为 ----------


def test_missing_directory(tmp_path):
    with pytest.raises(FileNotFoundError):
        analyze_directory(str(tmp_path / "nope"))


def test_file_instead_of_directory(tmp_path):
    target = tmp_path / "a.txt"
    target.write_text("x")

    with pytest.raises(NotADirectoryError):
        analyze_directory(str(target))


def test_symlink_is_skipped_like_scanner(tmp_path):
    write_file(tmp_path / "real.txt")
    outside = tmp_path.parent / "outside_analyzer"
    outside.mkdir(exist_ok=True)
    write_file(outside / "secret.txt")

    try:
        os.symlink(outside / "secret.txt", tmp_path / "linked.txt")
    except (OSError, NotImplementedError):
        pytest.skip("当前系统不允许创建符号链接")

    result = analyze_directory(str(tmp_path))

    assert result["total_file_count"] == 1
    assert result["largest_files"][0]["name"] == "real.txt"


# ---------- 固定演示数据（Ground Truth） ----------


DEMO = Path(__file__).resolve().parents[1] / "demo" / "sample_workspace"


@pytest.mark.skipif(not DEMO.exists(), reason="演示资料库不存在")
def test_demo_sample_workspace_ground_truth():
    """用仓库里的演示库核对预设结果，避免"看起来对"。"""
    result = analyze_directory(str(DEMO))

    assert result["total_file_count"] == 8
    assert result["truncated"] is False
    assert result["category_counts"] == {
        "projects": 3,
        "papers": 2,
        "reports": 2,
        "images": 1,
    }
    assert len(result["extension_counts"]) == 7
    assert result["extension_counts"] == {
        ".pdf": 2,
        ".docx": 1,
        ".md": 1,
        ".png": 1,
        ".py": 1,
        ".txt": 1,
        ".xlsx": 1,
    }
    assert [item["size_bytes"] for item in result["largest_files"]] == [
        102399,
        51199,
        51199,
        30719,
        4095,
    ]
    assert [item["name"] for item in result["largest_files"]] == [
        "paper1.pdf",
        "paper2.pdf",
        "report.docx",
        "experiment.xlsx",
        "test.png",
    ]


LARGE = Path(__file__).resolve().parents[1] / "demo" / "large_workspace"


@pytest.mark.skipif(not LARGE.exists(), reason="压力测试目录未生成")
def test_demo_large_workspace_1000_files():
    result = analyze_directory(str(LARGE), max_files=5000)

    assert result["total_file_count"] == 1000
    assert result["truncated"] is False
    assert result["category_counts"] == {"root": 1000}
    assert result["extension_counts"] == {".txt": 1000}
    assert result["largest_files"][0]["name"] == "file_1000.txt"
