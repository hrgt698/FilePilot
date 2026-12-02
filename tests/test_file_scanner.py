import pytest

from app.tools.file_scanner import get_extension, scan_directory


def test_scan_directory(tmp_path):
    # 构造测试目录
    (tmp_path / "paper.pdf").write_text("test")
    (tmp_path / "project.py").write_text("print('hello')")

    nested = tmp_path / "documents"
    nested.mkdir()
    (nested / "report.docx").write_text("test")

    # 执行扫描
    result = scan_directory(str(tmp_path))

    # 验证文件数量
    assert result["file_count"] == 3
    assert result["truncated"] is False
    assert len(result["files"]) == 3

    # 验证文件扩展名
    extensions = {item["extension"] for item in result["files"]}
    assert ".pdf" in extensions
    assert ".py" in extensions
    assert ".docx" in extensions


def test_scan_nonexistent_directory():
    with pytest.raises(FileNotFoundError):
        scan_directory("not_exists_directory")


def test_scan_file_instead_of_directory(tmp_path):
    file_path = tmp_path / "test.txt"
    file_path.write_text("hello")

    with pytest.raises(NotADirectoryError):
        scan_directory(str(file_path))


def test_scan_truncated_by_max_files(tmp_path):
    # 构造 5 个文件，上限设为 2
    for name in ["a.txt", "b.txt", "c.txt", "d.txt", "e.txt"]:
        (tmp_path / name).write_text("x")

    result = scan_directory(str(tmp_path), max_files=2)

    # 只返回 2 个，且明确标记为截断
    assert result["file_count"] == 2
    assert len(result["files"]) == 2
    assert result["truncated"] is True

    # 截断顺序稳定：按名称排序后取前 2 个
    assert [item["name"] for item in result["files"]] == ["a.txt", "b.txt"]


def test_scan_exactly_max_files_not_truncated(tmp_path):
    # 恰好等于上限时不应误报截断
    (tmp_path / "a.txt").write_text("x")
    (tmp_path / "b.txt").write_text("x")

    result = scan_directory(str(tmp_path), max_files=2)

    assert result["file_count"] == 2
    assert result["truncated"] is False


def test_scan_invalid_max_files(tmp_path):
    (tmp_path / "a.txt").write_text("x")

    with pytest.raises(ValueError):
        scan_directory(str(tmp_path), max_files=0)

    with pytest.raises(TypeError):
        scan_directory(str(tmp_path), max_files="200")


def test_compound_extension_recognized(tmp_path):
    (tmp_path / "archive.tar.gz").write_text("x")
    (tmp_path / "backup.tar.zst").write_text("x")
    # 单一后缀不应被误判为复合后缀
    (tmp_path / "single.gz").write_text("x")
    (tmp_path / "data.csv").write_text("x")

    result = scan_directory(str(tmp_path))
    extensions = {item["name"]: item["extension"] for item in result["files"]}

    assert extensions["archive.tar.gz"] == ".tar.gz"
    assert extensions["backup.tar.zst"] == ".tar.zst"
    assert extensions["single.gz"] == ".gz"
    assert extensions["data.csv"] == ".csv"


def test_get_extension_edges():
    # 大小写归一
    assert get_extension("PAPER.PDF") == ".pdf"
    assert get_extension("ARCHIVE.TAR.GZ") == ".tar.gz"
    # 无扩展名与纯点文件
    assert get_extension("makefile") == ""
    assert get_extension(".gitignore") == ""
    # 版本号夹在中间时仍取末尾复合后缀
    assert get_extension("report.2024.tar.gz") == ".tar.gz"


# ---------- 分页 ----------


def make_files(directory, count, prefix="file"):
    for index in range(1, count + 1):
        (directory / f"{prefix}_{index:04d}.txt").write_text("x")


def test_first_page_reports_next_offset(tmp_path):
    make_files(tmp_path, 101)

    result = scan_directory(str(tmp_path), max_files=100, offset=0)

    assert result["file_count"] == 100
    assert result["offset"] == 0
    assert result["truncated"] is True
    assert result["next_offset"] == 100


def test_last_page_has_null_next_offset(tmp_path):
    make_files(tmp_path, 100)

    result = scan_directory(str(tmp_path), max_files=100, offset=0)

    assert result["file_count"] == 100
    assert result["truncated"] is False
    assert result["next_offset"] is None


def test_pagination_covers_1000_files_without_gap_or_overlap(tmp_path):
    """10 页拼起来必须恰好是 1000 个文件，无重复、无遗漏。"""
    make_files(tmp_path, 1000)

    collected = []
    offset = 0
    pages = 0

    while True:
        result = scan_directory(str(tmp_path), max_files=100, offset=offset)
        pages += 1
        assert result["file_count"] == 100
        collected.extend(item["relative_path"] for item in result["files"])
        if result["next_offset"] is None:
            break
        offset = result["next_offset"]
        assert pages <= 10, "分页没有收敛"

    assert pages == 10
    assert len(collected) == 1000
    assert len(set(collected)) == 1000  # 无重复
    expected = {f"file_{index:04d}.txt" for index in range(1, 1001)}
    assert set(collected) == expected  # 无遗漏


def test_pages_are_in_stable_order(tmp_path):
    make_files(tmp_path, 10)

    first = scan_directory(str(tmp_path), max_files=5, offset=0)
    second = scan_directory(str(tmp_path), max_files=5, offset=5)

    names = [item["name"] for item in first["files"]] + [
        item["name"] for item in second["files"]
    ]
    assert names == sorted(names)


def test_empty_directory(tmp_path):
    result = scan_directory(str(tmp_path))

    assert result["file_count"] == 0
    assert result["truncated"] is False
    assert result["next_offset"] is None
    assert result["files"] == []


def test_offset_beyond_file_count(tmp_path):
    make_files(tmp_path, 3)

    result = scan_directory(str(tmp_path), max_files=10, offset=5)

    assert result["file_count"] == 0
    assert result["files"] == []
    # 越界的 offset 不是错误，只是"没有更多数据"
    assert result["truncated"] is False
    assert result["next_offset"] is None


def test_offset_exactly_at_file_count(tmp_path):
    make_files(tmp_path, 3)

    result = scan_directory(str(tmp_path), max_files=10, offset=3)

    assert result["file_count"] == 0
    assert result["next_offset"] is None


def test_last_partial_page(tmp_path):
    make_files(tmp_path, 105)

    result = scan_directory(str(tmp_path), max_files=100, offset=100)

    assert result["file_count"] == 5
    assert result["truncated"] is False
    assert result["next_offset"] is None


def test_negative_offset_rejected(tmp_path):
    make_files(tmp_path, 3)

    with pytest.raises(ValueError):
        scan_directory(str(tmp_path), offset=-1)


@pytest.mark.parametrize("bad", [True, "0", 1.5])
def test_offset_must_be_int(tmp_path, bad):
    make_files(tmp_path, 3)

    with pytest.raises(TypeError):
        scan_directory(str(tmp_path), offset=bad)


def test_pagination_keeps_compound_extension(tmp_path):
    (tmp_path / "a.tar.gz").write_text("x")
    (tmp_path / "b.txt").write_text("x")

    result = scan_directory(str(tmp_path), max_files=1, offset=0)

    assert result["files"][0]["extension"] == ".tar.gz"
    assert result["next_offset"] == 1

