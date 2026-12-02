# FilePilot

面向个人资料管理场景的智能 Agent。

当前进度：

- 第一阶段：File Scanner，把文件系统状态转换成结构化数据
- 第二阶段：Tool Registry，为 Tool Calling 准备通用注册与调用机制
- 第三阶段：Agent Loop，模型自行决定调哪个工具，结果回填后继续推理直到给出结论
- 当前补充：`list_directories` 探查目录结构、`scan_directory` 的 `offset` 分页、
  `analyze_directory` 由 Python 完成聚合统计
- Runtime Harness：AgentEvent 事件流 + JSONL 运行轨迹 + 运行预算（步数 / 工具次数 / 时间）
  与主动停止（`run_stopped`），详见「Agent Runtime」一节

## 目录结构

```
FilePilot/
├── app/
│   ├── __init__.py
│   ├── main.py                 # CLI 入口（含 --list-tools / --list-dirs）
│   ├── agent/
│   │   ├── __init__.py
│   │   └── agent.py            # Agent Loop：攒消息 → 请求 → 执行工具 → 回填
│   ├── core/                   # 与业务无关的 Agent 基础设施
│   │   ├── __init__.py
│   │   ├── llm_client.py       # DeepSeek 客户端（OpenAI 兼容接口）
│   │   ├── tool_registry.py    # 通用工具注册 / 调用 / 结果信封
│   │   ├── tool_runner.py      # 把 tool_calls 逐个执行成 role="tool" 消息（含准入检查点）
│   │   └── tool_setup.py       # 把具体工具装配进 Registry（含路径边界与错误脱敏）
│   ├── runtime/                # 运行控制层：事件、轨迹、预算、停止语义
│   │   ├── __init__.py         # 对外统一导出
│   │   ├── events.py           # AgentEvent / EventFactory / EventDispatcher / 字段白名单
│   │   ├── trace.py            # TraceRecorder：一次 run 一个 JSONL，逐行 flush
│   │   ├── budget.py           # RunLimits / RunBudget：步数、工具次数、timeout
│   │   ├── controller.py       # RunController：三个检查点、重复检测、RunSummary
│   │   └── exceptions.py       # AgentLoopError / StopReason / AgentStopError
│   └── tools/
│       ├── __init__.py
│       ├── file_scanner.py     # 遍历 + 元数据 + 分页（validate_root / iter_file_entries 是共用底座）
│       ├── directory_analyzer.py # 流式聚合：总数、分类、扩展名、Top N
│       └── dir_lister.py       # 只列直接子目录，不递归
├── scripts/
│   ├── probe_tool_call.py      # 只验证"模型会不会请求工具"，不执行
│   └── ask_agent.py            # 跑完整闭环，打印每轮工具调用与 Agent Runtime 报告
├── tests/
│   ├── test_file_scanner.py
│   ├── test_dir_lister.py
│   ├── test_directory_analyzer.py
│   ├── test_tool_registry.py
│   ├── test_tool_setup.py
│   ├── test_tool_runner.py
│   ├── test_agent.py           # 用假 client 离线测试循环，不消耗额度
│   ├── test_trace.py           # JSONL 轨迹：格式、flush、并发、坏 run_id
│   ├── test_agent_events.py    # 事件流顺序 / failure_stage / 事件故障不影响业务
│   ├── test_budget.py          # 预算与假时钟
│   ├── test_controller.py      # 检查点顺序、重复检测、RunSummary
│   └── test_agent_runtime.py   # 接入后的三种状态、预算边界、退出码
├── demo/
│   ├── boundary/               # 截图用的 12 个演示文件
│   └── sample_workspace/       # 多分类演示资料库（4 类 8 个文件）
│       ├── images/             # 1 个 .png
│       ├── papers/             # 2 个 .pdf
│       ├── projects/           # .md / .py / .txt
│       └── reports/            # .docx / .xlsx
├── runs/                       # 运行轨迹 JSONL，每次任务一个文件（已忽略，不入库）
├── workspace/
│   ├── input/                  # 工具默认访问的根目录
│   └── output/                 # 执行结果
├── scan.bat                    # 一键扫描（免 conda 激活）
├── ask.bat                     # 一键跑 Agent 闭环（参数原样透传）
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

`scan.bat` / `test.bat` / `ask.bat` 默认调用 PATH 上的 `python`，所以**先激活环境**再运行。

如果你的 PowerShell 从未执行过 `conda init powershell`，
`conda activate` 会静默失效（`python` 仍指向 base）。这种情况下可以绕过激活，
把解释器路径交给脚本：

```powershell
$env:FILEPILOT_PYTHON = "C:\你的路径\envs\filepilot\python.exe"
```

`ask_agent.py` 额外依赖 `openai`，跑在没装依赖的 base 环境里会直接给出提示而不是 Traceback。

## 使用

```powershell
cd <项目目录>

.\scan.bat                          # 扫默认 workspace\input
.\scan.bat "D:\待整理" 500            # 扫指定目录，最多返回 500 个文件
.\ask.bat "统计文件数量，找出最大的五个"  # 跑完整 Agent 闭环
.\test.bat                          # 跑测试
```

`ask.bat` 可以指定资料库根目录，其他用户 clone 下来也能指向自己的目录：

```powershell
.\ask.bat --workspace demo\sample_workspace "帮我分析整个资料库"
.\ask.bat --workspace D:\我的资料 "统计文件数量"
.\ask.bat --workspace demo\large_workspace "这个资料库一共有多少个文件？"

# 收紧运行预算：最多 4 步、最多 6 次工具调用、60 秒内没跑完就停
.\ask.bat --workspace demo\sample_workspace --max-steps 4 --max-tool-calls 6 --timeout 60 "帮我分析整个资料库"
```

也可以直接用 `python scripts\ask_agent.py --workspace ... "..."`，参数完全一致。

```powershell
# 打印已注册工具的 JSON Schema（就是将来发给模型的那份说明书）
python -m app.main --list-tools

# 只列子目录，不发请求给模型
python -m app.main --list-dirs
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
- **资源控制**：`max_files`（默认 100，上限 500）限制单页返回数量，触达上限立即停止遍历。
  `truncated` 为 `true` 表示本页之后还有数据，`next_offset` 给出下一页起点；
  `next_offset` 为 `null` 才代表已经取到最后一页。
- **`file_count` 语义**：本页返回的文件数量，**不等于**目录实际总文件数。
- **复合后缀**：`get_extension` 会把 `.tar.gz`、`.tar.zst` 这类归档后缀完整识别。

## 两个工具的分工

`scan_directory` 回答"这里有哪些文件"，`list_directories` 回答"这里分了几类"。
前者递归到底，后者只看一层——这是刻意的：

- **不递归**：Agent 应该一层一层往下钻，而不是一次把整棵目录树塞进上下文。
  一层几十个分类、递归三层就是几千个名字，tokens 花光了对决策没有帮助。
- **只回目录名**：不返回绝对路径，也不返回文件。文件名该由 `scan_directory` 给。
- **`max_directories`**（默认 100，上限 500）与 `file_count` 同一个口径：
  触达上限即 `truncated=true`，并且用"多探一个目录"判定，恰好等于上限不误报。
- **符号链接跳过**：指向 workspace 外面的链接目录不该被当作可探索的分类。
- **`directory` 有默认值 `.`**：模型不知道从哪一层开始时，直接列根目录是安全起点。

`list_directories` 是这一轮真实运行逼出来的：模型拿不到目录名，只能猜，
于是猜出一个不存在的「资料」，绕了一圈才发现目录叫 `images`。
给它一个专门的探查动作，猜目录这条路径就不需要存在了。

**但"能探查"也会带来"过度探查"**：`scan_directory` 本来就递归，
扫描 `"."` 时 `images/test.png` 已经在结果里了，再单独扫一次 `images` 完全是重复劳动。
一次真实运行里模型就是这么干的：

```
[第 1 轮] list_directories(".")  -> directories=['images']
          scan_directory(".")    -> file_count=6
[第 2 轮] scan_directory("images") -> file_count=1   # 这 1 个文件上一轮已经拿到了
```

这属于**分工没讲清楚**，而不是模型笨。所以约束写了两层：

- **System Prompt**（`agent.py`）讲行为规则：全局统计、全局最大文件、类型分布，
  直接扫 `"."` 一次就够，不要对已包含在结果里的子目录重复扫描；
  只有用户明确要求单独分析某个子目录时才再扫。
- **Tool Description**（`tool_setup.py`）讲能力边界：`scan_directory`
  "递归扫描"、"结果已包含全部子目录，不需要重复扫描子目录"。

两层一起写，是因为它们回答的是不同问题：Prompt 说"该怎么做"，Description 说"这个工具到底是什么"。
改完实测：全局统计类问题稳定只用 1 次工具调用；分类问题会先 `list_directories`，
再扫根目录一次，从 `relative_path` 推导每类数量——依然没有逐个子目录重复扫描。

> 一个真实的坑：`list_directories` 最初把 `directory` 原样回显，
> 而 handler 传给它的是 `_resolve_within()` 解析后的**绝对路径**，
> 于是整条 `C:\Users\<用户名>\...` 跟着 `role="tool"` 消息进了模型上下文——
> 正是脱敏要防的东西，从一个没想到的字段漏了出去。
> 修法是在装配层把回显改回模型给的那个相对写法，并补了断言
> `str(workspace) not in json.dumps(envelope)`。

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

**为什么还需要 `max_steps`**：模型会猜目录、也会重复调用工具，
步数上限是最后一道闸——它不评价动作对不对，只保证循环一定会停。

约束分工写清楚之后，全局统计类问题只用一次调用：

```
[第 1 轮] 模型请求工具
  - scan_directory({"directory": ".", "max_files": 500})
    -> ok=true   file_count=6 truncated=False
```

分类类问题会先探查再扫（`python scripts/ask_agent.py "帮我看看资料目录下面分了哪些类别，每类里有多少文件？"`）：

```
[第 1 轮] 模型请求工具
  - list_directories({"directory": ".", "max_directories": 200})
    -> ok=true   directory=. directories=['images']
[第 2 轮] 模型请求工具
  - scan_directory({"directory": ".", "max_files": 500})
    -> ok=true   file_count=6 truncated=False
```

先列根目录拿到真实分类，再扫根目录一次，从 `relative_path` 推导每类数量。
每一步的依据都来自上一步的真实返回，而不是模型的想象。
这就从"猜对为止"变成了"看到再决定"，而且不再重复扫描子目录。

## Agent Runtime：预算、停止与运行轨迹

前面的 Agent Loop 只保证"能跑完"，不保证"跑得住"。模型会猜目录、会重复扫同一处、
会一次提出五个工具调用，也可能在某次请求上卡住。这一层解决的就是这件事：
**给每次运行一份账本，到点就停，并且停得有据可查。**

### 三个模块的分工

```
Agent.run()
  └── RunController  ←── RunLimits(max_steps, max_tool_calls, timeout_seconds)
        ├── before_model_request(step)   发请求前：还有没有步数 / 还有没有时间
        ├── before_tool_batch(count)     一整批工具：额度够不够（只查不扣）
        └── before_tool_call(name, args) 单个工具执行前：扣额度 + 重复检测
              └── 抛 AgentStopError(StopReason) → run_stopped

RunController ──事件──> EventDispatcher ──> TraceRecorder ──> runs/run_xxx.jsonl
             └──快照──> RunSummary ──> agent.last_summary ──> CLI 报告
```

- `budget.py`：纯算术。`RunLimits` 是三条硬边界，`RunBudget` 只回答"还能不能"，
  不抛异常、不认识事件。时钟可注入（`clock=`），所以超时能用假时钟写成确定性测试：
  `Agent(..., clock=fake_clock)` 会把它透传给每次 `run()` 新建的 controller；
  不传则用 `RunController` 默认的 `time.monotonic`，生产路径上没有第二份默认值。
- `controller.py`：策略层。决定"不能"时该抛什么、记什么、摘要长什么样。
- `exceptions.py`：`AgentLoopError`（结构性失败）、`StopReason`（封闭枚举）、
  `AgentStopError`（继承 `AgentLoopError`，所以既有 `except AgentLoopError` 照样接得住）。

依赖方向是单向的：`runtime` 不 import `agent`。`AgentLoopError` 的唯一定义就在
`runtime/exceptions.py`，`agent.py` 只做 re-export，避免"runtime 要继承 agent 里的类、
agent 又要 import runtime"的循环。

### 三个参数的含义

| 参数 | 默认 | 管什么 | 计数口径 |
|---|---|---|---|
| `max_steps` | 6 | 模型请求次数（也是循环轮数） | 每次请求前 +1，用满即 `step_budget_exhausted` |
| `max_tool_calls` | 20 | 工具**执行**总次数 | 每个工具真正开始前 +1，用满即 `tool_budget_exhausted` |
| `timeout_seconds` | `None`（不限） | 整次运行的墙上时间 | 到达 deadline 即 `timeout` |

三条边界各自回答一个问题：模型会不会无限自问自答、工具会不会被反复刷、
一次运行会不会挂到天荒地老。

**检查顺序固定为 timeout → step budget → tool budget**。同一时刻两条预算同时到线时，
停止原因必须是确定的，否则同一份代码在不同机器上会报出不同的 reason，日志就没法比较。

### 预算统计口径：准入才扣，执行才算

一条容易写错、写错了还看不出来的规则：

- **`tool_calls_used`**：已经**获得执行许可**的工具数。在 `TOOL_STARTED` 之前扣。
- **`tool_calls_completed`**：执行**生命周期已结束**的工具数，成功和失败都算，在 `finally` 里 +1。

于是理想情况下 `used == completed`；批次中途超时或工具抛异常时，
`used` 只包含真正启动过的那些，绝不会把"没跑的工具"算成"已使用"。

批次入口 `before_tool_batch()` **只查不扣**：如果它在入口就把整批额度扣掉，
中途超时时 CLI 上的 `10 / 10` 就是假的——那 10 次里有几次根本没发生。

### 多工具调用：All-or-Nothing

模型一次返回 3 个 `tool_calls`，但只剩 2 次额度时，**整批拒绝**，一个都不执行：

```
工具调用预算耗尽（剩余 2 次），本批次需要 3 次，整批未执行，已停止
```

不选"执行前 2 个"的理由：`tool_calls` 是模型**一组**请求，只回一半结果，
它会以为剩下那个也做了；等到接入 `move_file` / `delete_file` 这类写操作，
"做了一半"比"什么都没做"更难收拾。代价是额度很小时可能一步都跑不了（`0 / 1`），
这是刻意的取舍。

**最后一轮的特殊守卫**：`max_steps` 用满的那一轮如果模型还在请求工具，
这批工具的结果永远没有下一次模型请求来消费。所以 `before_tool_batch()` 里
`remaining_steps == 0` 直接停止，一个工具都不执行——只读工具白跑一次无所谓，
写操作就是"产生了副作用、却没人看结果"。

`before_tool_call()` 必须在 `TOOL_STARTED` 事件之前：放在之后，一旦被拒，
日志里就会留下"有 started 没 ended"的悬空记录。

### 三种运行状态

| 状态 | 事件 | 触发条件 | 退出码 |
|---|---|---|---|
| `completed` | `run_completed` | 模型给出了最终文本回答 | 0 |
| `failed` | `run_failed` | 意外异常：API 报错、空回答、输入为空 | 1 |
| `stopped` | `run_stopped` | 预算或时间到点，`AgentStopError` | 3 |

`argparse` 的参数错误固定退出码 **2**，不与其他情况复用——CI 里"参数写错"和
"预算耗尽"必须是两件事。

`KeyboardInterrupt` / `SystemExit` 不是业务失败：它们仍然先记一条 `run_failed`
再原样向上抛（`_request()` 只捕 `Exception`，不捕 `BaseException`），
不会被包装成可重试的请求错误。

`stopped` 时不产生虚假的最终回答，`AgentResult` 也不会被伪造——停止就是停止，
调用方拿到的是一次异常，外加一份 `agent.last_summary`。

### 超时是协作式的

`timeout_seconds` 不靠 `signal` 或线程强杀，而是在**检查点**判断：

1. 每次模型请求前（`before_model_request`）
2. 模型请求**返回之后**（`check_deadline`，写在 `model_request_completed` 事件之后）
3. 每批工具前、每个工具开始前（`before_tool_batch` / `before_tool_call`）
4. 发请求时把**剩余时间**作为单次请求的 `timeout` 参数交给 SDK
   （`timeout=None` 时不传这个参数，保持 SDK 默认行为）

第 2 条是补上去的：只在前三类检查点判断的话，最后一次请求哪怕跑了 90 秒
（预算 60），只要它返回的是文本，流程就会以 `completed` 收尾——时间预算对最后一步
等于不存在。现在的语义是：请求发出去、结果拿到、`model_request_completed` 记完，
再复查一次截止时间；到点就停，事件顺序是
`model_request_completed → run_stopped`，不会返回 `AgentResult`。

请求被 SDK 主动中断（`APITimeoutError`）时走的是另一条路径，而且**请求的生命周期必须闭合**：

| 情形 | 事件顺序 |
|---|---|
| 请求开始前就到点 | `run_started → run_stopped`（不发 started，也不发 failed） |
| SDK 中断请求（已到点） | `run_started → model_request_started → model_request_failed → run_stopped` |
| 请求正常返回但已到点 | `run_started → model_request_started → model_request_completed → run_stopped` |
| 普通接口异常（未到点） | `run_started → model_request_started → model_request_failed → run_failed` |

关键点：**失败归因在 `Agent.run()` 里一次性决定，不在 `_request()` 里**。
如果 `_request()` 自己抛 `AgentStopError`，那条 `model_request_failed` 就没人发了，
日志里会留下"`started` 之后直接 `run_stopped`"的半截记录。所以 `_request()` 只负责
把异常包成 `_RequestStageError`，由上层先记 `failed`（`failure_stage=provider_request`、
原始 `error_type`、真实 `duration_ms`），再判断是否到点：到点则改抛
`AgentStopError(TIMEOUT)`，否则原样抛原始异常。

一次真实的 SDK 超时（`--timeout 0.05`）：

```
1  run_started
2  model_request_started
3  model_request_failed   error  provider_request  APITimeoutError  1844ms
4  run_stopped            stopped                                    timeout
```

所以一次卡死的 HTTP 连接活不过整次运行的时间预算，但**已经在跑的工具不会被打断**：
一个耗时 30 秒的本地扫描，在 `--timeout 5` 下仍然会跑完，只是它结束之后
不会再有下一个动作。要让工具本身可中断，得在工具内部实现取消，那是下一步的事。

如果 SDK 侧超时发生在截止时刻之后，会被归类为 `timeout` 而不是 `run_failed`：
时间预算到点是"我们决定停"，不是"接口挂了"。

### 重复调用检测

判定键是**工具名 + 归一化参数**：JSON 解析后按 key 排序重新序列化，
所以 `{"a":1,"b":2}` 与 `{ "b" : 2, "a" : 1 }` 算同一次调用；非法 JSON 原样入键，不让检测崩掉。

第一版**只告警不拦截**：`repeat_count >= 2` 时该次 `tool_started` 事件带上
`repeat_count`，`RunSummary.repeat_count` 累计次数，`warnings` 里留一条说明
（最多 10 条，防止刷屏；计数不截断）。重复有时是模型在自我纠正，
直接拒绝会让它彻底失去纠错机会。

### 运行轨迹 JSONL

一次 `run()` 一个文件：`runs/run_20261202T092130-f54709ee.jsonl`，
文件名里的 `run_id` 与事件、摘要、CLI 报告完全一致。UTF-8、`ensure_ascii=False`、
逐行写 + `flush()`，进程被打断也留得下已经发生的事。

```json
{"sequence": 4, "event_type": "run_stopped", "status": "stopped",
 "stop_reason": "tool_budget_exhausted", "step": 1, "duration_ms": 1103,
 "steps_used": 1, "tool_calls_used": 0, "max_steps": 6, "max_tool_calls": 1}
```

- `sequence` 在一个 run 内连续递增，中途不会缺号，可直接用来还原顺序；
- 字段走白名单校验，`stop_reason` 只认 `StopReason` 的三个值，写错直接抛
  `EventValidationError`，不让脏值进日志；
- 事件写入是 **fail-open**：轨迹坏了业务照跑，错误记在 `agent.event_errors` 里，
  CLI 会在 `Warnings` 里明说"轨迹不完整"；
- 日志里只有计数和名字，不含 `messages`、tools schema、绝对路径。

`runs/` 已加入 `.gitignore`。`--no-trace` 可以整体关掉写盘，但运行报告照样有数据：
它的数据源是 `agent.last_summary`，不是去数日志。

### CLI 报告

```
--- Agent Runtime ---
Status: stopped
Run ID: run_20261202T092130-f54709ee
Stop Reason: tool_budget_exhausted
Steps: 1 / 6
Tool Calls: 0 / 1
Tool Calls Completed: 0
Elapsed: 1.1s
Trace: runs\run_20261202T092130-f54709ee.jsonl
Warnings:
  - 任务因工具调用预算耗尽而停止，当前结果不保证完整。
```

`Status` / `Stop Reason` / `Steps` / `Tool Calls` 全部来自 `RunSummary`，
所以 `completed`、`failed`、`stopped` 三种结局都有同一份格式的报告，
不会出现"失败了就什么都不打印"的情况。

## 演示资料库与压力测试

`demo/sample_workspace` 是给 Agent 用的真实场景，4 个分类、8 个文件。
它的统计结果是固定的，可以当 Ground Truth 用：

| 分类 | 文件数 | 类型 |
|---|---|---|
| `images` | 1 | `.png` |
| `papers` | 2 | `.pdf` |
| `projects` | 3 | `.md`、`.py`、`.txt` |
| `reports` | 2 | `.docx`、`.xlsx` |
| **合计** | **8** | **7 种扩展名** |

最大的五个（逐个核对过字节数）：`paper1.pdf` 102,399 → `paper2.pdf` 51,199 →
`report.docx` 51,199 → `experiment.xlsx` 30,719 → `test.png` 4,095。

> 注意：8 个文件、7 种扩展名。不是"5 种"——`.pdf` 出现两次，其余各一次。

跑综合任务（统计每类数量、类型分布、最大五个）：

```powershell
.\ask.bat --workspace demo\sample_workspace "帮我分析整个资料库，统计每个文件夹的文件数量和文件类型分布，并找出最大的五个文件。"
```

实测 2 轮收工：第 1 轮并行 `list_directories(".")` + `scan_directory(".", 500)`，
第 2 轮直接给报告。报告里的 8 个文件、1/2/3/2 分布、7 种类型、五个文件大小全部与上表一致。

**大目录压力测试**。1000 个文件用脚本生成，不入库（`.gitignore` 里已忽略 `demo/large_workspace/`）：

```powershell
python -c "from pathlib import Path; p=Path('demo/large_workspace'); p.mkdir(parents=True, exist_ok=True); [(p/f'file_{i:04d}.txt').write_text(f'Test file {i}') for i in range(1,1001)]"
```

`scan_directory` 在不同上限下的行为（实测）：

| `max_files` | 返回数量 | `truncated` | JSON 体积 | 耗时 |
|---|---|---|---|---|
| 100 | 100 | true | 14 KB | 5 ms |
| 500 | 500 | true | 70 KB | 14 ms |
| 999 | 999 | true | 140 KB | 22 ms |
| 1000 | 1000 | false | 141 KB | 23 ms |
| 1001 | 1000 | false | 141 KB | 22 ms |

999 仍然 `true`（第 1000 个确实存在），1000 与 1001 都是 `false`——
"多探一个"的判定在千文件规模上没有出现误报。

Agent 在截断结果面前的表现（`.\ask.bat --workspace demo\large_workspace "这个资料库一共有多少个文件？"`）：

```
[第 1 轮] scan_directory({"directory": ".", "max_files": 500}) -> file_count=500 truncated=True
...
最终回答：无法给出精确数字……至少有 500 个文件，但实际可能更多。
```

它没有把 500 说成 1000，也没有把截断结果描述成完整统计。同时它自己指出了产品缺口：
**单次扫描上限 500、不支持分页**，所以超过 500 就是不可知的。

## 分页

上面那条缺口已经补上：`scan_directory` 新增 `offset`，返回体新增 `offset` / `next_offset`。

```
scan_directory(directory=".", max_files=100, offset=0)   -> next_offset=100
scan_directory(directory=".", max_files=100, offset=100) -> next_offset=200
...
scan_directory(directory=".", max_files=100, offset=900) -> next_offset=null
```

约定：

- `file_count` 仍是**本页**条数，不是总量；
- `truncated` 表示"本页之后还有没有数据"，`next_offset` 为 `null` 才代表最后一页；
- `next_offset` 由服务端算，不让模型自己加——模型算术出错会直接导致跳页或重读。

**顺序稳定性**是分页的前提：遍历固定为「同一层按名称升序 + 深度优先」，
同一份目录内容反复分页顺序一致。目录在两次分页之间被改动时，offset 分页会整体位移，
这一版接受该限制，后续再考虑基于路径游标的分页。

1000 个文件、每页 100 条的实测（`demo/large_workspace`）：

| 页码 | offset | 返回数 | truncated | next_offset |
|---|---|---|---|---|
| 1 | 0 | 100 | true | 100 |
| 2 | 100 | 100 | true | 200 |
| … | … | … | … | … |
| 9 | 800 | 100 | true | 900 |
| 10 | 900 | 100 | **false** | **null** |

10 页合并后 1000 条，去重后仍是 1000 条，与磁盘实际文件集合逐一比对：无重复、无遗漏、无多余。

**但分页只解决"拿得到"，不解决"算得准"**。10 页全部回灌给模型意味着：
上下文涨到上万 tokens、模型自己统计 1000 个文件、统计结果仍可能出错。
所以下一步要做的是 Python 侧的聚合工具（`analyze_directory`）：
总数、每目录数量、扩展名分布、最大 N 个、总大小都由代码算，
模型只负责选工具和解释结果。分页用于"逐条浏览"，聚合用于"一次性统计"，两者不是替代关系。

## 聚合：确定性计算交给 Python

`analyze_directory` 递归统计一个目录，**不返回任何完整文件清单**，只回聚合结果：

| 字段 | 含义 |
|---|---|
| `scanned_file_count` | 实际统计到的文件数量 |
| `total_file_count` | 完整时是准确总数；被截断时是 `null` |
| `truncated` | 是否因触达 `max_files` 提前停止 |
| `total_size_bytes` | 统计到的文件总字节数 |
| `category_counts` | 各**一级目录**的文件数，根目录文件归入 `root` |
| `extension_counts` | 扩展名分布，无扩展名的键是 `""` |
| `largest_files` | 最大的 N 个（默认 5），只含 name / relative_path / extension / size_bytes |

三点实现决定：

- **共用遍历**：`file_scanner` 抽出 `validate_root()` 与 `iter_file_entries()`，
  `scan_directory` 与 `analyze_directory` 都走这一条路径。分页顺序、符号链接跳过、
  扩展名识别只有一份实现，不会两个工具各写一套然后慢慢漂移。
- **流式聚合**：遍历时边读边累加，内存只随"分类种类 / 扩展名种类"增长，
  不随文件数量增长；不保存任何完整元数据。
- **Top N 用堆**：维护一个大小为 N 的小顶堆，"堆顶 = 最该被淘汰的那个"。
  排序规则写进 `__lt__`：大小更小的先淘汰，大小相同则路径更大的先淘汰，
  于是最终留下的正是"大小降序、同大小路径升序"的前 N 个，且从不对全量做排序。

`total_file_count` 在截断时为 `null` 而不是"扫到的数量"，是刻意的：
把 `5000` 冒充成"总共 5000 个"是最容易犯、也最难被发现的谎报。

结果里自带一个 `"ok": true`，信封顶层也有 `ok`——两者恒等，是重复信息。
保留它只是为了让工具结果自身可读；如果你倾向"单一事实来源"，删掉一行即可。

真实输出（`demo/sample_workspace`）：

```json
{
  "scanned_file_count": 8,
  "total_file_count": 8,
  "truncated": false,
  "total_size_bytes": 241833,
  "category_counts": {"projects": 3, "papers": 2, "reports": 2, "images": 1},
  "extension_counts": {".pdf": 2, ".docx": 1, ".md": 1, ".png": 1, ".py": 1, ".txt": 1, ".xlsx": 1},
  "largest_files": [
    {"name": "paper1.pdf", "size_bytes": 102399, ...},
    {"name": "paper2.pdf", "size_bytes": 51199, ...},
    {"name": "report.docx", "size_bytes": 51199, ...},
    {"name": "experiment.xlsx", "size_bytes": 30719, ...},
    {"name": "test.png", "size_bytes": 4095, ...}
  ]
}
```

`demo/large_workspace`（1000 个文件）一次调用即完成：`total_file_count=1000`、
`category_counts={"root": 1000}`、`extension_counts={".txt": 1000}`、
`total_size_bytes=12893`，Top 5 里最长的 `file_1000.txt`（14 字节）排第一，
其余 13 字节的按路径升序取 `file_0100`…`file_0103`。

同一类问题交给 Agent 时，它只用一次 `analyze_directory` 调用、两轮就给出报告：

```
[第 1 轮] analyze_directory({"directory": ".", "top_n": 5})
          -> ok=true  total_file_count=8 truncated=false
```

**工具选择规则**（写进 system prompt 与工具描述）：
整体统计 / 分类统计 / 类型分布 / 最大文件排序 → `analyze_directory`；
要看具体文件清单 → `scan_directory`；
要逐页取明细 → `scan_directory` 的 `offset` / `next_offset`。
只要 `truncated=true`，都不得描述成完整统计。


## 测试

```powershell
.\test.bat
```

306 个用例（另有 2 个在 Windows 上因无法创建符号链接而自动跳过），覆盖：

- 扫描：递归、目录不存在、误传文件、`max_files` 截断、恰好等于上限不误报、非法参数、复合后缀、扩展名边界
- 分页：首页 `next_offset`、末页 `null`、**1000 文件 10 页遍历无重复无遗漏**、跨页顺序稳定、
  空目录、恰好一整页、末尾不满一页、offset 越界与等于总数、负数 offset、非整数 offset、跨页保留复合后缀
- 聚合：空目录、根目录文件归 `root`、多级子目录只算第一级、扩展名分布、总大小、Top N、
  同大小按路径升序、Top N 大于文件数、**1000 文件完整统计**、超上限时 `total_file_count` 为 `null`、
  恰好等于上限不误报、非法参数、符号链接一致、以及**两个演示工作区的 Ground Truth 断言**
- 目录枚举：只列目录不列文件、不递归、空目录、`max_directories` 截断、恰好等于上限不误报、
  排序稳定、非法上限、目录不存在、误传文件、符号链接跳过
- 注册中心：注册与执行、JSON 字符串参数、参数校验失败、未注册工具、重复注册、非法注册、Schema 导出、
  以及**handler 抛异常时返回失败信封而不是抛出**
- 装配层：根目录与子目录、`max_files` / `max_directories` 透传、**路径越界拒绝**、参数范围、Schema 必填项、
  **错误消息不含本机绝对路径**、**结果信封不含本机绝对路径（含 `directory` 回显）**、
  **工作区切换（自定义根目录 + 提示词里的路径退化为目录名）**
- 执行层：多个 `tool_calls` 的顺序与 ID 对应、content 是 JSON 字符串、非法 JSON / 未知工具都变成失败消息
- 循环层（用假 client，不消耗额度）：无工具调用时一步结束、assistant 的 `tool_calls` 原样保留且只含三个字段、
  `tool_call_id` 配对、同一轮多个调用的顺序、第二次请求的消息序列、工具失败后循环继续、
  **先探查目录再扫描的完整链路**、步数上限、空输入
- 轨迹层：JSONL 逐行格式、`ensure_ascii=False`、写后立即可读、`close()` 后拒写、
  坏 `run_id` 拒绝建文件、并发写不串行
- 事件层：完整事件顺序、`sequence` 连续、`failure_stage` 三值、事件回调抛异常不影响业务、
  字段白名单、`stop_reason` 只接受封闭枚举
- 预算层：假时钟下的超时边界（含等于 deadline）、步数 / 工具额度边界、
  `timeout=None` 永不过期、非法 `RunLimits`（bool、负数、`timeout<=0`）
- 控制层：三个检查点的优先级（timeout → step → tool）、批次准入只查不扣、
  逐条预留、中途超时只算已启动的工具、`repeat_count` 与告警上限、`RunSummary` 快照
- 接入层：`completed` / `failed` / `stopped` 三种结局、步数与工具额度耗尽、
  模型请求处超时与批次中途超时、最后一轮返回文本可完成 / 返回 `tool_calls` 一定停、
  额度不足整批拒绝且不产生 `tool_started`、工具失败也计 `completed`、重复调用告警但仍执行、
  多调用顺序与 id、两次 run 用不同 `run_id`、`KeyboardInterrupt` / `SystemExit` 保持原样传播、
  `AgentResult` 四字段不变、CLI 退出码 0 / 1 / 2 / 3

