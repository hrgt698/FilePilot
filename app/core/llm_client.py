"""DeepSeek 客户端。

DeepSeek 的接口与 OpenAI 兼容，所以直接复用 openai SDK，
只把 base_url 指向 https://api.deepseek.com。
"""

import os
from pathlib import Path

from dotenv import load_dotenv
from openai import OpenAI

# .env 固定在项目根目录加载。
# 如果只写 load_dotenv()，它会从当前工作目录向上找，
# 换个目录运行（比如从 tests/ 里跑）就读不到 key。
_PROJECT_ROOT = Path(__file__).resolve().parents[2]
load_dotenv(_PROJECT_ROOT / ".env")

# 官方文档当前给出的取值只有 deepseek-v4-flash 与 deepseek-v4-pro。
# flash 更便宜、更快，适合做工具调用这类结构化任务。
MODEL_NAME = "deepseek-v4-flash"

api_key = os.getenv("DEEPSEEK_API_KEY")
if not api_key:
    raise RuntimeError(
        "未配置 DEEPSEEK_API_KEY：请在项目根目录的 .env 中填写 "
        "DEEPSEEK_API_KEY=sk-xxxx（不要把 key 提交到 Git）"
    )

client = OpenAI(
    api_key=api_key,
    base_url="https://api.deepseek.com",
)
