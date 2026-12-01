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
