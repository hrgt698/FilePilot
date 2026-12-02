"""运行事件持久化（Runtime Harness · Phase 1）。

TraceRecorder 只做一件事：把拿到的 AgentEvent 原样追加到 JSONL。
它不改内容、不补字段、不做业务判断——生成规则全在 events.py。

为什么是 JSONL 而不是一个 JSON 文件：
- 逐条追加，程序中途崩了，已经写进去的事件仍然可读；
- 不需要"先读完整个数组再追加"，大日志也不会一次性占满内存；
- 一行一个事件，grep / jq / tail 都能直接看。
"""

from __future__ import annotations

import json
import os
import re
import threading
from pathlib import Path
from typing import Any, TextIO

from app.runtime.events import AgentEvent

DEFAULT_RUNS_DIR = "runs"

# run_id 会拼进文件名，必须挡住分隔符和 ".."，否则可以写到目录外面去
_SAFE_RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class TraceRecorderError(RuntimeError):
    """记录器层面的错误基类。"""


class TraceRecorderClosedError(TraceRecorderError):
    """记录器已关闭，拒绝继续写入。"""


class TraceWriteError(TraceRecorderError):
    """写文件失败（磁盘满、权限、目录被占用等）。"""


def validate_run_id(run_id: str) -> str:
    """校验 run_id 能否安全地当作文件名。"""
    if not isinstance(run_id, str) or not run_id:
        raise TraceRecorderError("run_id 必须是非空字符串")
    if ".." in run_id or "/" in run_id or "\\" in run_id:
        raise TraceRecorderError(f"run_id 不能包含路径分隔符或 '..': {run_id}")
    if not _SAFE_RUN_ID.match(run_id):
        raise TraceRecorderError(
            f"run_id 只允许字母、数字、点、下划线和连字符: {run_id}"
        )
    return run_id


class TraceRecorder:
    """把事件追加写入 <directory>/<run_id>.jsonl。

    每个 run_id 一个文件，一个 Recorder 可以服务于多次运行。
    所有写入走同一把锁，保证同一 Recorder 内的事件顺序与线程安全；
    每次写入后 flush，别人（tail / 另一个进程）可以立刻看到。
    """

    def __init__(self, directory: str | os.PathLike[str] = DEFAULT_RUNS_DIR) -> None:
        self._directory = Path(directory)
        self._lock = threading.Lock()
        self._handles: dict[str, TextIO] = {}
        self._closed = False
        self._directory_ready = False

    @property
    def directory(self) -> Path:
        return self._directory

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    def path_for(self, run_id: str) -> Path:
        """某个 run 的日志路径。不做 IO，方便调用方打印或测试断言。"""
        return self._directory / f"{validate_run_id(run_id)}.jsonl"

    def emit(self, event: AgentEvent) -> None:
        """追加一条事件。写失败抛 TraceWriteError；已关闭则抛 TraceRecorderClosedError。"""
        if not isinstance(event, AgentEvent):
            raise TypeError(f"emit 只接受 AgentEvent，收到 {type(event).__name__}")

        with self._lock:
            if self._closed:
                raise TraceRecorderClosedError("记录器已关闭，不能再写入事件")

            handle = self._handles.get(event.run_id)
            if handle is None:
                handle = self._open(event.run_id)

            line = event.to_json()
            try:
                handle.write(line + "\n")
                # 每次写完就 flush：崩溃时最多丢最后半行
                handle.flush()
            except OSError as exc:
                raise TraceWriteError(
                    f"写入事件失败（{self.path_for(event.run_id).name}）: "
                    f"{type(exc).__name__}"
                ) from exc

    def close(self) -> None:
        """关闭所有文件句柄。可重复调用。"""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            for run_id, handle in self._handles.items():
                try:
                    handle.close()
                except OSError:
                    # 关闭失败不该把正常流程炸掉；数据已经在 flush 时落盘
                    pass
            self._handles.clear()

    def __enter__(self) -> "TraceRecorder":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    # ---------- 内部 ----------

    def _open(self, run_id: str) -> TextIO:
        """为某个 run 打开（或创建）日志文件。

        目录延迟到第一次写入才创建：只构造 Recorder、不发事件时，
        不该在磁盘上留下空目录。
        """
        path = self.path_for(run_id)
        try:
            if not self._directory_ready:
                self._directory.mkdir(parents=True, exist_ok=True)
                self._directory_ready = True
            # encoding 固定 UTF-8；newline="\n" 避免 Windows 下把 \n 变成 \r\n，
            # 保证同一份日志在 Windows / Linux 上行尾一致
            handle = path.open("a", encoding="utf-8", newline="\n")
        except OSError as exc:
            raise TraceWriteError(
                f"无法打开日志文件 {path.name}: {type(exc).__name__}"
            ) from exc

        self._handles[run_id] = handle
        return handle
