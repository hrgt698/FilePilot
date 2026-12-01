"""Directory Lister 的单元测试。

重点：只列直接子目录、不递归、只回名字、上限有语义。
"""

import os

import pytest

from app.tools.dir_lister import list_directories


def test_lists_only_directories(tmp_path):
    (tmp_path / "images").mkdir()
    (tmp_path / "papers").mkdir()
    (tmp_path / "readme.md").write_text("x")

    result = list_directories(str(tmp_path))

    assert result["directories"] == ["images", "papers"]
    assert result["directory_count"] == 2
    assert result["truncated"] is False
    # 文件不该出现在结果里，那是 scan_directory 的职责
    assert "readme.md" not in result["directories"]


def test_echoes_requested_directory(tmp_path):
    (tmp_path / "images").mkdir()

    result = list_directories(str(tmp_path / "images"))

    # 回显让模型能把结果和它发出的调用对上，尤其一轮里有多个调用时
    assert result["directory"] == str(tmp_path / "images")
    assert result["directories"] == []


def test_empty_directory(tmp_path):
    result = list_directories(str(tmp_path))

    assert result == {
        "directory": str(tmp_path),
        "directory_count": 0,
        "truncated": False,
        "directories": [],
    }


def test_does_not_recurse(tmp_path):
    (tmp_path / "a" / "b" / "c").mkdir(parents=True)

    result = list_directories(str(tmp_path))

    # 只要第一层，Agent 需要自己决定要不要继续往下钻
    assert result["directories"] == ["a"]


def test_max_directories_truncates(tmp_path):
    for name in ("a", "b", "c"):
        (tmp_path / name).mkdir()

    result = list_directories(str(tmp_path), max_directories=2)

    assert result["directory_count"] == 2
    assert result["truncated"] is True
    assert len(result["directories"]) == 2


def test_exactly_at_limit_is_not_truncated(tmp_path):
    """恰好等于上限时不能误报截断，否则模型会以为还有没看到的分类。"""
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()

    result = list_directories(str(tmp_path), max_directories=2)

    assert result["directory_count"] == 2
    assert result["truncated"] is False


def test_results_are_sorted(tmp_path):
    for name in ("zeta", "alpha", "mid"):
        (tmp_path / name).mkdir()

    result = list_directories(str(tmp_path))

    assert result["directories"] == ["alpha", "mid", "zeta"]


@pytest.mark.parametrize("bad", [0, -1])
def test_invalid_max_directories(tmp_path, bad):
    with pytest.raises(ValueError):
        list_directories(str(tmp_path), max_directories=bad)


@pytest.mark.parametrize("bad", [True, "100", 1.5])
def test_max_directories_must_be_int(tmp_path, bad):
    with pytest.raises(TypeError):
        list_directories(str(tmp_path), max_directories=bad)


def test_missing_directory(tmp_path):
    with pytest.raises(FileNotFoundError):
        list_directories(str(tmp_path / "nope"))


def test_file_instead_of_directory(tmp_path):
    target = tmp_path / "a.pdf"
    target.write_text("x")

    with pytest.raises(NotADirectoryError):
        list_directories(str(target))


def test_symlink_is_skipped(tmp_path):
    (tmp_path / "real").mkdir()
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside" / "secret").mkdir()

    try:
        os.symlink(tmp_path / "outside", tmp_path / "linked", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("当前系统不允许创建目录符号链接")

    result = list_directories(str(tmp_path))

    # 链接目录不该被当作可探索的分类：跟进去就离开了 workspace 边界
    assert result["directories"] == ["outside", "real"]
