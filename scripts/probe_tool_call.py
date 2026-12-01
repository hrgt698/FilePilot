"""一次性实验：只验证模型会不会主动请求工具，不执行工具。

运行：python scripts/probe_tool_call.py
"""

import json
import sys
from pathlib import Path

# 脚本放在子目录时，sys.path[0] 是 scripts/ 而不是项目根目录，
# 这里手动把项目根加进去，才能 import app 包
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.llm_client import MODEL_NAME, client  # noqa: E402
from app.core.tool_setup import build_registry  # noqa: E402

SYSTEM_PROMPT = (
    "你是 FilePilot，一个个人资料管理助手。"
    "当用户询问目录文件信息时，请优先使用提供的工具获取真实数据。"
    "不要编造扫描结果。"
)


def main() -> None:
    registry = build_registry()

    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {
            "role": "user",
            "content": "帮我看看资料目录中有多少个文件，最大的五个文件是什么？",
        },
    ]

    response = client.chat.completions.create(
        model=MODEL_NAME,
        messages=messages,
        tools=registry.to_openai_tools(),
        tool_choice="auto",
    )

    message = response.choices[0].message

    print("模型返回内容：")
    print(message.content)
    print("\n模型是否决定调用工具：")
    print(message.tool_calls)

    if message.tool_calls:
        print("\n解析后的调用参数：")
        for call in message.tool_calls:
            # SDK 返回的 arguments 是 JSON 字符串，不是 dict，需要自己解析
            print(f"- {call.function.name}({call.function.arguments})")
            print("  ->", json.loads(call.function.arguments))


if __name__ == "__main__":
    main()
