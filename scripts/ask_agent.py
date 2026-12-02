"""完整闭环的试验场：一句话进来，模型自己决定扫哪个目录，工具执行后模型再给结论。

运行（推荐用 ask.bat，它会挑对解释器）：
    .\ask.bat "workspace 里有多少个文件？最大的五个是什么？"
也可以直接跑脚本，但必须用装了 requirements.txt 的环境：
    python scripts/ask_agent.py "帮我统计文件数量"
不带参数时用一个默认问题，方便直接看效果。
"""

import json
import sys
from pathlib import Path

# 脚本在子目录里，sys.path[0] 是 scripts/ 而非项目根，手动补上才能 import app
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

try:
    from app.core.llm_client import MODEL_NAME, client  # noqa: E402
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

from app.agent.agent import DEFAULT_SYSTEM_PROMPT, Agent  # noqa: E402
from app.core.tool_setup import DEFAULT_WORKSPACE, build_registry  # noqa: E402


DEFAULT_QUESTION = "帮我看看资料目录里有多少个文件，最大的五个文件是什么？"


def build_system_prompt() -> str:
    """在默认提示词上补一句"根目录在哪"。

    模型看不到磁盘布局，只知道 directory 是"相对根目录的路径"。
    用户说"扫描 workspace/input"时，模型会把它当成根目录下面的一个子目录去找，
    于是得出"不存在 input"这种技术上正确、读起来很蠢的结论。
    这一句把映射关系说清楚：'.' 就是 workspace/input 本身。
    """
    return (
        f"{DEFAULT_SYSTEM_PROMPT}"
        f"资料库根目录对应磁盘上的 {DEFAULT_WORKSPACE}，"
        '用户所说的「workspace/input」「资料目录」「根目录」都指它本身，'
        '此时 directory 用 "."，不要再多加一层 input。'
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


def main() -> None:
    question = " ".join(sys.argv[1:]).strip() or DEFAULT_QUESTION
    print(f"用户: {question}\n")

    agent = Agent(
        client,
        MODEL_NAME,
        build_registry(),
        system_prompt=build_system_prompt(),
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
