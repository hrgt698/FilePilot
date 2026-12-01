# FilePilot

面向个人资料管理场景的智能 Agent。

当前进度：

- 第一阶段：File Scanner，把文件系统状态转换成结构化数据
- 第二阶段：Tool Registry，为 Tool Calling 准备通用注册与调用机制
- 第三阶段：Agent Loop，模型自行决定调哪个工具，结果回填后继续推理直到给出结论

## 目录结构

```
FilePilot/
├── app/
│   ├── __init__.py
│   ├── main.py                 # CLI 入口（含 --list-tools）
│   ├── agent/
│   │   ├── __init__.py
│   │   └── agent.py            # Agent Loop：攒消息 → 请求 → 执行工具 → 回填
│   ├── core/                   # 与业务无关的 Agent 基础设施
│   │   ├── __init__.py
│   │   ├── llm_client.py       # DeepSeek 客户端（OpenAI 兼容接口）
│   │   ├── tool_registry.py    # 通用工具注册 / 调用 / 结果信封
│   │   ├── tool_runner.py      # 把 tool_calls 逐个执行成 role="tool" 消息
│   │   └── tool_setup.py       # 把具体工具装配进 Registry（含路径边界与错误脱敏）
│   └── tools/
│       ├── __init__.py
│       └── file_scanner.py     # 第一个 Agent 工具
├── scripts/
│   ├── probe_tool_call.py      # 只验证"模型会不会请求工具"，不执行
│   └── ask_agent.py            # 跑完整闭环，打印每一轮的工具调用与回执
├── tests/
│   ├── test_file_scanner.py
│   ├── test_tool_registry.py
│   ├── test_tool_setup.py
│   ├── test_tool_runner.py
│   └── test_agent.py           # 用假 client 离线测试循环，不消耗额度
├── demo/
│   └── boundary/               # 截图用的 12 个演示文件
├── workspace/
│   ├── input/                  # 工具唯一允许访问的根目录
│   └── output/                 # 执行结果
├── scan.bat                    # 一键扫描（免 conda 激活）
├── test.bat                    # 一键跑测试
├── pytest.ini                  # 只收集 tests/，避免误收集实验脚本
├── .env.example                # 环境变量模板（复制为 .env 后填 key）
├── .env                        # 本地密钥（已忽略，不入库）
├── .gitignore
├── requirements.txt
└── README.md
```

## 环境

```powershell
conda create -n filepilot python=3.11 -y
conda activate filepilot
pip install -r requirements.txt
```

`scan.bat` / `test.bat` 默认调用 PATH 上的 `python`，所以**先激活环境**再运行。

如果你的 PowerShell 从未执行过 `conda init powershell`，
`conda activate` 会静默失效（`python` 仍指向 base）。这种情况下可以绕过激活，
把解释器路径交给脚本：

```powershell
$env:FILEPILOT_PYTHON = "C:\你的路径\envs\filepilot\python.exe"
```

## 使用

```powershell
cd <项目目录>

.\scan.bat                          # 扫默认 workspace\input
.\scan.bat "D:\待整理" 500            # 扫指定目录，最多返回 500 个文件
.\test.bat                          # 跑测试
```

```powershell
# 打印已注册工具的 JSON Schema（就是将来发给模型的那份说明书）
python -m app.main --list-tools
```

## 分层设计

`ToolRegistry` 不认识任何具体业务，只负责三件事：登记工具、导出 JSON Schema、按名称执行并校验参数。
`tool_setup.py` 负责把 `scan_directory` 接进去，并在这里做业务侧的约束（路径边界、参数范围）。

这样以后 FilePilot 从文件管理 Agent 变成代码审计 Agent，只需要替换 `tool_setup.py`，
注册中心本身不用重写。

参数用 Pydantic 模型定义，`model_json_schema()` 直接产出给模型看的说明书：

```json
{
  "name": "scan_directory",
  "description": "扫描 workspace 内指定目录，返回文件元数据列表……",
  "parameters": {
    "type": "object",
    "properties": {
      "directory": {"type": "string", "description": "相对 workspace 根目录的子目录路径……"},
      "max_files": {"type": "integer", "default": 100, "minimum": 1, "maximum": 500}
    },
    "required": ["directory"]
  }
}
```

## 设计约定

- **只读**：扫描工具只读取文件元数据，不读内容、不移动、不删除、不重命名。
- **模型参数不可信**：进入 handler 之前先过 Pydantic 校验（`extra="forbid"`，多传字段直接报错），
  再经过 `_resolve_within()` 的路径边界检查。绝对路径、含 `..` 的穿越路径、
  经符号链接跳出去的路径一律拒绝。
- **统一结果信封**：`execute()` 永远不抛异常。成功返回
  `{"ok": true, "tool_name": ..., "result": ...}`，失败返回
  `{"ok": false, "tool_name": ..., "error": ..., "message": ...}`。
  覆盖四类失败：未注册的工具、arguments 不是合法 JSON、参数校验失败、handler 内部异常。
  一次工具调用失败不会打断 Agent 循环，模型能读到错误并决定下一步。
- **错误信息脱敏**：失败信封里的 `message` 会被塞进 `role="tool"` 消息交给模型。
  `tool_setup` 把 handler 抛出的异常统一改写为只含**相对路径**的说法
  （`目录不存在: 资料` 而不是 `目录不存在: C:\Users\...\workspace\input\资料`），
  异常类型保持不变，便于后续区分错误类别。开发者排查用的完整异常链在本地，
  不进模型上下文。
- **多工具调用串行执行**：模型可以在同一轮响应里提出多个 `tool_calls`，
  这只是"请求"，不代表已经执行。`run_tool_calls()` 按模型给出的顺序逐个调用，
  并保证 `tool_call_id` 一一对应。目前工具只读，串行代价可忽略；
  将来接入移动 / 删除等写操作时，串行与确定顺序是避免目录冲突和覆盖的前提。
- **相对路径**：输出 `relative_path` 而非绝对路径，避免在模型上下文中暴露本机完整路径。
- **边界安全**：`scan_directory` 跳过符号链接，不越过传入目录的边界。
- **资源控制**：`max_files`（默认 100，上限 500）限制单次返回数量，触达上限立即停止遍历。
  `truncated` 为 `true` 表示结果可能不完整，模型不应把它当作全集。
- **`file_count` 语义**：本次返回的文件数量，**不等于**目录实际总文件数。
- **复合后缀**：`get_extension` 会把 `.tar.gz`、`.tar.zst` 这类归档后缀完整识别。

## 接入模型与 Agent Loop

`llm_client.py` 只负责连接：`base_url` 指向 `https://api.deepseek.com`（OpenAI 兼容），
模型名固定 `deepseek-v4-flash`，key 从项目根的 `.env` 读取。
模型名的合法取值只有 `deepseek-v4-flash` 与 `deepseek-v4-pro`，写成 `deepseek-flash` 会 400。

跑闭环需要 `openai` 包，必须用装好 `requirements.txt` 的环境。
如果 PATH 上的 `python` 是没装依赖的 base 环境，会直接报 `ModuleNotFoundError: No module named 'openai'`：

```powershell
$env:FILEPILOT_PYTHON = "C:\你的路径\envs\filepilot\python.exe"
& $env:FILEPILOT_PYTHON scripts\ask_agent.py
```

`agent.py` 负责调度。一次 `run()` 的流程：

1. 组装 `messages`：`system` + `user`
2. 带着 `registry.to_openai_tools()` 发请求，`tool_choice="auto"`
3. 模型没返回 `tool_calls` → 这一轮就是最终回答，结束
4. 有 `tool_calls` → 先把 assistant 的**原样** `tool_calls` 消息追加进 `messages`
5. `run_tool_calls()` 逐个执行，产出 `role="tool"` 消息，紧跟第 4 步之后追加
6. 回到第 2 步；超过 `max_steps`（默认 6）抛 `AgentLoopError`

两条硬约束，错了接口直接 400：

- **assistant 的 `tool_calls` 消息必须保留**，`id` 一个字符都不能改。后面每条 `role="tool"` 消息靠
  `tool_call_id` 与之配对，少一条或对不上都会报错。
- **顺序不能乱**：assistant 的 `tool_calls` 之后必须紧跟对应的 tool 消息，中间插入任何其他消息都不合法。

回填的 assistant 消息只保留 `role` / `content` / `tool_calls` 三个字段。
刻意不用 `message.model_dump()`——SDK 会把 `reasoning_content` 之类一起带上，
回填时可能触发接口对未知字段的校验。

一次真实运行（`python scripts/ask_agent.py`）：

```
[第 1 轮] 模型请求工具
  - scan_directory({"directory": ".", "max_files": 100})
    -> ok=true   file_count=6 truncated=False
[第 2 轮] 模型请求工具
  - scan_directory({"directory": "资料", "max_files": 200})
    -> ok=false  FileNotFoundError: 目录不存在: 资料
  - scan_directory({"directory": "images", "max_files": 200})
    -> ok=true   file_count=1 truncated=False
```

第 2 轮模型一次提了两个调用：一个编出来的「资料」失败，一个猜中的 `images` 成功。
失败信封没有打断循环，模型读到 `目录不存在: 资料` 后改用自己扫出来的目录名，
第 3 轮才给出结论。这就是把异常转成信封、而不是让程序 Traceback 的意义。

**为什么还需要 `max_steps`**：脱敏之后模型看不到真实目录名，会靠猜，
猜错就重扫，天然有绕圈的可能。步数上限是最后一道闸，
system prompt 里也提示了"不确定目录名时先扫 `.`，从 `relative_path` 里确认"。

## 测试

```powershell
.\test.bat
```

45 个用例，覆盖：

- 扫描：递归、目录不存在、误传文件、`max_files` 截断、恰好等于上限不误报、非法参数、复合后缀、扩展名边界
- 注册中心：注册与执行、JSON 字符串参数、参数校验失败、未注册工具、重复注册、非法注册、Schema 导出、
  以及**handler 抛异常时返回失败信封而不是抛出**
- 装配层：根目录与子目录扫描、`max_files` 透传、**路径越界拒绝**、参数范围、Schema 必填项、
  **错误消息不含本机绝对路径**
- 执行层：多个 `tool_calls` 的顺序与 ID 对应、content 是 JSON 字符串、非法 JSON / 未知工具都变成失败消息
- 循环层（用假 client，不消耗额度）：无工具调用时一步结束、assistant 的 `tool_calls` 原样保留且只含三个字段、
  `tool_call_id` 配对、同一轮多个调用的顺序、第二次请求的消息序列、工具失败后循环继续、步数上限、空输入
