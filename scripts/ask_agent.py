"""完整闭环的试验场：一句话进来，模型自己决定扫哪个目录，工具执行后模型再给结论。

运行（推荐用 ask.bat，它会挑对解释器）：
    .\ask.bat "workspace 里有多少个文件？最大的五个是什么？"
也可以直接跑脚本，但必须用装了 requirements.txt 的环境：
    python scripts/ask_agent.py "帮我统计文件数量"
不带参数时用一个默认问题，方便直接看效果。
"""

import argparse
import json
import sys
from pathlib import Path

# 脚本在子目录里，sys.path[0] 是 scripts/ 而非项目根，手动补上才能 import app
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.agent.agent import DEFAULT_SYSTEM_PROMPT, MAX_STEPS, Agent  # noqa: E402
from app.core.tool_setup import (  # noqa: E402
    DEFAULT_WORKSPACE,
    build_registry,
    workspace_label,
)


DEFAULT_QUESTION = "帮我看看资料目录里有多少个文件，最大的五个文件是什么？"


def load_llm():
    """按需加载 DeepSeek 客户端。

    放在 main() 里而不是模块顶层，是为了让 --help 在没装 openai 的环境里也能用：
    参数说明属于好用性，不该被一个第三方包挡住。
    """
    try:
        from app.core.llm_client import MODEL_NAME, client
    except ModuleNotFoundError as exc:
        # 最常见的失败：用了没装依赖的 base 环境（比如 Anaconda base 3.13）。
        # 与其甩一段 Traceback，不如直接把该怎么做写清楚。
        if exc.name == "openai":
            print("缺少 openai 包：当前解释器不是装了依赖的环境。")
            print(f"  当前解释器: {sys.executable}")
            print("  处理方式（任选其一）：")
            print("    1) 先激活环境：conda activate filepilot")
            print("    2) 或直接指定解释器，再用 ask.bat 运行：")
            print('       $env:FILEPILOT_PYTHON = "C:\\...\\envs\\filepilot\\python.exe"')
            print('       .\\ask.bat "帮我统计文件数量"')
            raise SystemExit(1)
        raise
    return MODEL_NAME, client


def build_system_prompt(workspace_root: str) -> str:
    """在默认提示词上补一句"根目录是哪一层"。

    模型看不到磁盘布局，只知道 directory 是"相对根目录的路径"。
    用户说"扫描 workspace/input"时，模型会把它当成根目录下面的一个子目录去找，
    于是得出"不存在 input"这种技术上正确、读起来很蠢的结论。
    这里补的称呼来自 workspace_label()，绝对路径会被退化成目录名，不进模型上下文。
    """
    label = workspace_label(workspace_root)
    return (
        f"{DEFAULT_SYSTEM_PROMPT}"
        f"本次绑定的工作区根目录是 {label}，"
        "用户所说的「workspace」「资料库」「资料目录」「根目录」都指它本身，"
        '此时 directory 用 "."，不要再往下多加一层目录名。'
    )


def summarize(envelope: dict) -> str:
    """一行摘要。扫描结果动辄上百条元数据，整份 JSON 打出来没法看。"""
    if not envelope.get("ok"):
        return f"ok=false  {envelope.get('error')}: {envelope.get('message')}"

    result = envelope.get("result")
    if isinstance(result, dict) and "directories" in result:
        return (
            f"ok=true   directory={result['directory']} "
            f"directories={result['directories']}"
        )
    if isinstance(result, dict) and "file_count" in result:
        return f"ok=true   file_count={result['file_count']} truncated={result['truncated']}"
    return "ok=true   " + json.dumps(result, ensure_ascii=False)[:120]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="跑一次 FilePilot 任务：模型自己决定调哪个工具，直到给出结论"
    )
    parser.add_argument(
        "question",
        nargs="*",
        help="自然语言任务；不传则用默认问题",
    )
    parser.add_argument(
        "--workspace",
        default=str(DEFAULT_WORKSPACE),
        help=f"资料库根目录（默认 {DEFAULT_WORKSPACE}）",
    )
    parser.add_argument(
        "--max-steps",
        type=int,
        default=MAX_STEPS,
        help=f"循环步数上限（默认 {MAX_STEPS}）",
    )
    return parser


def main() -> None:
    args = build_parser().parse_args()
    question = " ".join(args.question).strip() or DEFAULT_QUESTION
    model_name, client = load_llm()

    print(f"用户: {question}")
    print(f"工作区: {args.workspace}\n")

    agent = Agent(
        client,
        model_name,
        build_registry(args.workspace),
        system_prompt=build_system_prompt(args.workspace),
        max_steps=args.max_steps,
    )
    result = agent.run(question)

    current_step = None
    for entry in result.trace:
        if entry.step != current_step:
            current_step = entry.step
            print(f"[第 {current_step} 轮] 模型请求工具")
        print(f"  - {entry.name}({entry.arguments})")
        print(f"    -> {summarize(entry.envelope)}")

    if result.trace:
        print()
    print(f"最终回答（共 {result.steps} 轮）:")
    print(result.answer)


if __name__ == "__main__":
    main()
