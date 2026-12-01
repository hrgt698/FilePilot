import argparse
import json

from app.tools.file_scanner import DEFAULT_MAX_FILES, scan_directory


def main():
    parser = argparse.ArgumentParser(
        description="FilePilot - Intelligent File Assistant"
    )
    parser.add_argument(
        "directory",
        help="需要扫描的目录",
    )
    parser.add_argument(
        "--max-files",
        type=int,
        default=DEFAULT_MAX_FILES,
        help=f"单次扫描返回的文件数量上限（默认 {DEFAULT_MAX_FILES}）",
    )
    args = parser.parse_args()

    result = scan_directory(args.directory, max_files=args.max_files)

    print(json.dumps(result, ensure_ascii=False, indent=4))


if __name__ == "__main__":
    main()
