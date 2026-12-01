"""完整闭环的试验场：一句话进来，模型自己决定扫哪个目录，工具执行后模型再给结论。

运行：
    python scripts/ask_agent.py "workspace 里有多少个文件？最大的五个是什么？"
不带参数时用一个默认问题，方便直接看效果。
"""

import json
import sys
from pathlib import Path

# 脚本在子目录里，sys.path[0] 是 scripts/ 而非项目根，手动补上才能 import app
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.agent.agent import Agent  # noqa: E402
from app.core.llm_client import MODEL_NAME, client  # noqa: E402
from app.core.tool_setup import build_registry  # noqa: E402

DEFAULT_QUESTION = "帮我看看资料目录里有多少个文件，最大的五个文件是什么？"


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

    agent = Agent(client, MODEL_NAME, build_registry())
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
