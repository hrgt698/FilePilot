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
from app.runtime.budget import DEFAULT_MAX_TOOL_CALLS  # noqa: E402
from app.runtime.exceptions import AgentStopError  # noqa: E402
from app.runtime.trace import DEFAULT_RUNS_DIR, TraceRecorder  # noqa: E402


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


# 退出码约定。单独抽成函数，是因为它是脚本对外的接口，
# 需要被测试单独断言，而不是埋在一串 if 里。
EXIT_COMPLETED = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_STOPPED = 3


def exit_code_for(failure: Exception | None) -> int:
    """运行结果 → 进程退出码。

    2 留给 argparse 的参数错误（它自己会用），
    这里不复用，避免"参数写错"和"预算耗尽"在 CI 里被看成同一件事。
    """
    if failure is None:
        return EXIT_COMPLETED
    if isinstance(failure, AgentStopError):
        return EXIT_STOPPED
    return EXIT_FAILED


# 停止原因到"人话"的映射。放在 CLI 而不是 StopReason 里：
# 枚举要被写进 JSONL，文案只服务于终端，不该混在一起。
STOP_REASON_WARNINGS = {
    "step_budget_exhausted": "任务因步数预算耗尽而停止，当前结果不保证完整。",
    "tool_budget_exhausted": "任务因工具调用预算耗尽而停止，当前结果不保证完整。",
    "timeout": "任务因运行超时被停止，当前结果不保证完整。",
}


def report_run(
    agent: Agent,
    recorder: TraceRecorder | None,
    failure: Exception | None = None,
) -> None:
    """跑完之后一块固定格式的运行报告。

    数据源是 agent.last_summary（controller 写的运行账簿），不再是日志计数：
    - stopped 也有完整账目，不用猜；
    - 关掉轨迹（--no-trace）时同样是真实数字，不是"未统计"。
    只有 summary 缺席（比如 Agent 还没跑、或测试替身）时才退回"未统计"。
    """
    summary = getattr(agent, "last_summary", None)
    run_id = getattr(agent, "last_run_id", None)

    if summary is not None:
        status = summary.status
        stop_reason = summary.stop_reason
    else:
        status = "failed" if failure is not None else "completed"
        stop_reason = getattr(failure, "reason_value", None)

    print("--- Agent Runtime ---")
    print(f"Status: {status}")
    print(f"Run ID: {run_id or '(未产生)'}")
    print(f"Stop Reason: {stop_reason or '-'}")

    if summary is not None:
        print(f"Steps: {summary.steps_used} / {summary.max_steps}")
        print(f"Tool Calls: {summary.tool_calls_used} / {summary.max_tool_calls}")
        print(f"Tool Calls Completed: {summary.tool_calls_completed}")
        print(f"Elapsed: {summary.elapsed_seconds:.1f}s")
    else:
        print("Steps: 未统计")
        print("Tool Calls: 未统计")
        print("Tool Calls Completed: 未统计")
        print("Elapsed: 未统计")

    if recorder is None:
        print("Trace: disabled")
    elif run_id:
        print(f"Trace: {recorder.path_for(run_id)}")

    warnings = list(summary.warnings) if summary is not None else []
    # 停止原因排在最前面：用户最先想知道的是"为什么停了"
    if stop_reason in STOP_REASON_WARNINGS:
        warnings.insert(0, STOP_REASON_WARNINGS[stop_reason])
    if failure is not None and not isinstance(failure, AgentStopError):
        warnings.append(f"错误: {type(failure).__name__}: {failure}")
    if getattr(agent, "event_error_count", 0):
        # 日志坏了不能装作没事：业务照跑，但统计一定是残缺的
        warnings.append(f"轨迹不完整，{agent.event_error_count} 条事件未能写入。")
        warnings.extend(f"  {message}" for message in agent.event_errors)

    print("Warnings:")
    if warnings:
        for message in warnings:
            print(f"  - {message}")
    else:
        print("  (无)")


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
        help=(
            f"循环步数上限（默认 {MAX_STEPS}）；"
            "最后一轮若仍请求工具，将因没有后续模型请求而停止"
        ),
    )
    parser.add_argument(
        "--max-tool-calls",
        type=int,
        default=DEFAULT_MAX_TOOL_CALLS,
        help=f"工具调用总次数上限（默认 {DEFAULT_MAX_TOOL_CALLS}）",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=None,
        help=(
            "整体运行时间上限，秒（默认不限）。协作式超时：只在检查点（发请求前、"
            "每个工具开始前）判断是否到点，并把剩余时间作为单次请求超时传给 SDK；"
            "不会打断已经在跑的工具"
        ),
    )
    parser.add_argument(
        "--runs-dir",
        default=str(DEFAULT_RUNS_DIR),
        help=f"运行轨迹目录，每次任务一个 JSONL（默认 {DEFAULT_RUNS_DIR}）",
    )
    parser.add_argument(
        "--no-trace",
        action="store_true",
        help="不写运行轨迹（只跑任务）",
    )
    return parser


def main() -> None:
    args = build_parser().parse_args()
    question = " ".join(args.question).strip() or DEFAULT_QUESTION
    model_name, client = load_llm()

    print(f"用户: {question}")
    print(f"工作区: {args.workspace}\n")

    # 默认就开轨迹：这是给用户看的运行记录，不是调试开关
    recorder = None if args.no_trace else TraceRecorder(args.runs_dir)

    agent = Agent(
        client,
        model_name,
        build_registry(args.workspace),
        system_prompt=build_system_prompt(args.workspace),
        max_steps=args.max_steps,
        max_tool_calls=args.max_tool_calls,
        timeout_seconds=args.timeout,
        on_event=recorder.emit if recorder is not None else None,
    )

    result = None
    failure: Exception | None = None
    try:
        result = agent.run(question)
    except Exception as exc:  # noqa: BLE001 - 失败也要把运行报告打出来
        # AgentStopError 也是 Exception：这里统一接住，报告照打，
        # 退出码在下面按类型区分，避免"预算耗尽"被当成"跑挂了"
        failure = exc
    finally:
        if recorder is not None:
            recorder.close()

    if result is not None:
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
        print()

    report_run(agent, recorder, failure)

    # 0 完成 / 1 失败 / 3 主动停止；2 是 argparse 的参数错误，这里不占用
    raise SystemExit(exit_code_for(failure))


if __name__ == "__main__":
    main()
