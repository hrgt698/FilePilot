import argparse
import json

from app.core.tool_setup import DEFAULT_WORKSPACE, build_registry
from app.tools.dir_lister import DEFAULT_MAX_DIRECTORIES, list_directories
from app.tools.file_scanner import DEFAULT_MAX_FILES, scan_directory


def main():
    parser = argparse.ArgumentParser(
        description="FilePilot - Intelligent File Assistant"
    )
    parser.add_argument(
        "directory",
        nargs="?",
        help="需要扫描的目录",
    )
    parser.add_argument(
        "--max-files",
        type=int,
        default=DEFAULT_MAX_FILES,
        help=f"单次扫描返回的文件数量上限（默认 {DEFAULT_MAX_FILES}）",
    )
    parser.add_argument(
        "--list-tools",
        action="store_true",
        help="打印已注册工具的 JSON Schema，不执行扫描",
    )
    parser.add_argument(
        "--list-dirs",
        action="store_true",
        help="只列出目录下的直接子目录，不扫描文件",
    )
    parser.add_argument(
        "--max-dirs",
        type=int,
        default=DEFAULT_MAX_DIRECTORIES,
        help=f"配合 --list-dirs 使用：最多返回多少个子目录（默认 {DEFAULT_MAX_DIRECTORIES}）",
    )
    args = parser.parse_args()

    if args.list_tools:
        registry = build_registry(DEFAULT_WORKSPACE)
        print(
            json.dumps(
                registry.to_openai_tools(),
                ensure_ascii=False,
                indent=4,
            )
        )
        return

    if args.list_dirs:
        result = list_directories(args.directory or ".", max_directories=args.max_dirs)
        print(json.dumps(result, ensure_ascii=False, indent=4))
        return

    if not args.directory:
        parser.error("需要指定要扫描的目录，或使用 --list-tools / --list-dirs")

    result = scan_directory(args.directory, max_files=args.max_files)

    print(json.dumps(result, ensure_ascii=False, indent=4))


if __name__ == "__main__":
    main()
