"""事件模型与记录器的测试。

验证的是"记录本身可靠"：字段规则、序号、落盘、并发、关闭、
以及"敏感内容进不来"——这一条用结构测试守，不靠人工检查。
"""

import json
import threading
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.runtime.events import (
    MAX_TEXT_LENGTH,
    OPTIONAL_FIELDS,
    REQUIRED_FIELDS,
    SCHEMA_VERSION,
    AgentEvent,
    EventFactory,
    EventType,
    EventValidationError,
    new_run_id,
    utc_now_iso,
)
from app.runtime.trace import (
    TraceRecorder,
    TraceRecorderClosedError,
    TraceRecorderError,
    TraceWriteError,
)


# ---------- 时间戳与 run_id ----------


def test_timestamp_is_utc_iso8601():
    stamp = utc_now_iso()

    parsed = datetime.fromisoformat(stamp)
    assert parsed.tzinfo is not None
    assert parsed.utcoffset().total_seconds() == 0
    assert stamp.endswith("+00:00")


def test_run_id_shape():
    run_id = new_run_id()

    assert run_id.startswith("run_")
    # 只允许字母数字、下划线、连字符：可以直接当文件名
    assert all(ch.isalnum() or ch in "_-" for ch in run_id)


def test_run_id_is_unique():
    assert len({new_run_id() for _ in range(50)}) == 50


# ---------- 事件构造 ----------


def test_factory_fills_required_fields():
    factory = EventFactory(run_id="run_test-1")
    event = factory.make(EventType.RUN_STARTED)

    assert event.schema_version == SCHEMA_VERSION
    assert event.run_id == "run_test-1"
    assert event.sequence == 1
    assert event.event_type is EventType.RUN_STARTED
    assert len(event.event_id) == 32
    assert event.timestamp.endswith("+00:00")


def test_sequence_increments_per_event():
    factory = EventFactory(run_id="run_seq")

    sequences = [factory.make(EventType.TOOL_STARTED).sequence for _ in range(5)]

    assert sequences == [1, 2, 3, 4, 5]
    assert factory.emitted_count == 5


def test_event_ids_differ():
    factory = EventFactory(run_id="run_ids")

    ids = {factory.make(EventType.RUN_STARTED).event_id for _ in range(20)}

    assert len(ids) == 20


def test_accepts_event_type_as_string():
    factory = EventFactory(run_id="run_str")

    event = factory.make("tool_started", tool_name="scan_directory")

    assert event.event_type is EventType.TOOL_STARTED


def test_rejects_unknown_event_type():
    factory = EventFactory(run_id="run_bad")

    with pytest.raises(EventValidationError, match="未知事件类型"):
        factory.make("tool_crashed")


def test_rejects_unknown_fields():
    """白名单：想顺手塞个 messages 或 api_key 进来会直接报错。"""
    factory = EventFactory(run_id="run_unknown")

    for forbidden in ("messages", "api_key", "user_input", "content", "path"):
        with pytest.raises(EventValidationError, match="不允许的事件字段"):
            factory.make(EventType.MODEL_REQUEST_STARTED, **{forbidden: "x"})


def test_rejects_bool_as_int():
    factory = EventFactory(run_id="run_bool")

    # bool 是 int 的子类，不排除的话 True 会被当成 1 存进去
    with pytest.raises(EventValidationError, match="必须是整数"):
        factory.make(EventType.MODEL_REQUEST_STARTED, messages_count=True)


def test_rejects_negative_numbers():
    factory = EventFactory(run_id="run_negative")

    with pytest.raises(EventValidationError, match="不能为负数"):
        factory.make(EventType.MODEL_REQUEST_COMPLETED, duration_ms=-1)


def test_rejects_overlong_text():
    """超长文本通常是有人把正文塞进了摘要字段。"""
    factory = EventFactory(run_id="run_long")

    with pytest.raises(EventValidationError, match="上限"):
        factory.make(
            EventType.RUN_COMPLETED, status="x" * (MAX_TEXT_LENGTH + 1)
        )


def test_rejects_empty_text():
    factory = EventFactory(run_id="run_empty")

    with pytest.raises(EventValidationError, match="不能是空字符串"):
        factory.make(EventType.TOOL_STARTED, tool_name="")


def test_rejects_bad_event_id_factory():
    factory = EventFactory(
        run_id="run_badid", event_id_factory=lambda: "not-an-id"
    )

    with pytest.raises(EventValidationError, match="32 位十六进制"):
        factory.make(EventType.RUN_STARTED)


# ---------- 序列化 ----------


def test_to_dict_omits_none_fields():
    factory = EventFactory(run_id="run_dict")
    payload = factory.make(EventType.RUN_STARTED).to_dict()

    assert set(payload) == set(REQUIRED_FIELDS)


def test_to_dict_includes_provided_optional_fields():
    factory = EventFactory(run_id="run_opt")
    event = factory.make(
        EventType.TOOL_COMPLETED,
        step=2,
        tool_name="scan_directory",
        tool_call_id="call_1",
        status="ok",
        duration_ms=12,
    )
    payload = event.to_dict()

    assert payload["event_type"] == "tool_completed"
    assert payload["tool_name"] == "scan_directory"
    assert payload["duration_ms"] == 12
    assert "error_type" not in payload


def test_to_dict_never_contains_sensitive_keys():
    """所有事件类型序列化后，键必须落在白名单内。"""
    factory = EventFactory(run_id="run_keys")

    for event_type in EventType:
        payload = factory.make(event_type).to_dict()
        assert set(payload) <= set(REQUIRED_FIELDS) | set(OPTIONAL_FIELDS)


def test_json_roundtrip():
    factory = EventFactory(run_id="run_rt")
    event = factory.make(
        EventType.MODEL_REQUEST_COMPLETED,
        step=1,
        messages_count=3,
        tools_count=3,
        duration_ms=88,
    )

    restored = AgentEvent.from_dict(json.loads(event.to_json()))

    assert restored == event


def test_json_is_single_line():
    factory = EventFactory(run_id="run_line")
    event = factory.make(EventType.RUN_STARTED, status="中文状态")

    line = event.to_json()

    assert "\n" not in line
    # ensure_ascii=False：中文保持原样，不变成 \uXXXX
    assert "中文状态" in line


def test_from_dict_rejects_missing_fields():
    with pytest.raises(EventValidationError, match="缺少必需字段"):
        AgentEvent.from_dict({"run_id": "x"})


def test_from_dict_rejects_unknown_fields():
    factory = EventFactory(run_id="run_from")
    payload = factory.make(EventType.RUN_STARTED).to_dict()
    payload["api_key"] = "sk-should-not-be-here"

    with pytest.raises(EventValidationError, match="未知字段"):
        AgentEvent.from_dict(payload)


# ---------- 记录器：写入与落盘 ----------


def test_writes_one_json_object_per_line(tmp_path):
    recorder = TraceRecorder(tmp_path / "runs")
    factory = EventFactory(run_id="run_write-1")

    with recorder:
        recorder.emit(factory.make(EventType.RUN_STARTED))
        recorder.emit(factory.make(EventType.RUN_COMPLETED, status="ok"))

    lines = recorder.path_for("run_write-1").read_text(encoding="utf-8").splitlines()

    assert len(lines) == 2
    assert [json.loads(line)["event_type"] for line in lines] == [
        "run_started",
        "run_completed",
    ]


def test_creates_directory_automatically(tmp_path):
    target = tmp_path / "deep" / "nested" / "runs"
    recorder = TraceRecorder(target)

    with recorder:
        recorder.emit(EventFactory(run_id="run_mkdir").make(EventType.RUN_STARTED))

    assert target.is_dir()
    assert (target / "run_mkdir.jsonl").is_file()


def test_does_not_create_directory_before_first_emit(tmp_path):
    target = tmp_path / "lazy" / "runs"
    TraceRecorder(target)

    # 只构造不写，不该在磁盘上留空目录
    assert not target.exists()


def test_separate_file_per_run_id(tmp_path):
    recorder = TraceRecorder(tmp_path / "runs")

    with recorder:
        recorder.emit(EventFactory(run_id="run_a").make(EventType.RUN_STARTED))
        recorder.emit(EventFactory(run_id="run_b").make(EventType.RUN_STARTED))

    assert (tmp_path / "runs" / "run_a.jsonl").is_file()
    assert (tmp_path / "runs" / "run_b.jsonl").is_file()


def test_flushes_without_close(tmp_path):
    """不关闭记录器也要能立刻读到内容——崩溃时靠的就是这一点。"""
    recorder = TraceRecorder(tmp_path / "runs")
    factory = EventFactory(run_id="run_flush")
    recorder.emit(factory.make(EventType.RUN_STARTED))

    content = recorder.path_for("run_flush").read_text(encoding="utf-8")
    recorder.close()

    assert "run_started" in content


def test_append_across_reopen(tmp_path):
    """同一个 run 分两次写入，应该是追加而不是覆盖。"""
    directory = tmp_path / "runs"

    first = TraceRecorder(directory)
    first.emit(EventFactory(run_id="run_append").make(EventType.RUN_STARTED))
    first.close()

    second = TraceRecorder(directory)
    second.emit(EventFactory(run_id="run_append").make(EventType.RUN_COMPLETED))
    second.close()

    lines = (directory / "run_append.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2


def test_sequence_order_matches_file_order(tmp_path):
    recorder = TraceRecorder(tmp_path / "runs")
    factory = EventFactory(run_id="run_order")

    with recorder:
        for _ in range(10):
            recorder.emit(factory.make(EventType.TOOL_STARTED, tool_name="scan_directory"))

    lines = recorder.path_for("run_order").read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["sequence"] for line in lines] == list(range(1, 11))


# ---------- 记录器：关闭与异常 ----------


def test_emit_after_close_is_rejected(tmp_path):
    recorder = TraceRecorder(tmp_path / "runs")
    factory = EventFactory(run_id="run_closed")
    recorder.emit(factory.make(EventType.RUN_STARTED))
    recorder.close()

    with pytest.raises(TraceRecorderClosedError):
        recorder.emit(factory.make(EventType.RUN_COMPLETED))


def test_close_is_idempotent(tmp_path):
    recorder = TraceRecorder(tmp_path / "runs")
    recorder.close()
    recorder.close()

    assert recorder.closed is True


def test_context_manager_closes(tmp_path):
    recorder = TraceRecorder(tmp_path / "runs")

    with recorder:
        pass

    assert recorder.closed is True


def test_emit_rejects_non_event(tmp_path):
    recorder = TraceRecorder(tmp_path / "runs")

    with pytest.raises(TypeError):
        recorder.emit({"event_type": "run_started"})

    recorder.close()


def test_path_for_returns_expected_name(tmp_path):
    recorder = TraceRecorder(tmp_path / "runs")

    assert recorder.path_for("run_abc") == tmp_path / "runs" / "run_abc.jsonl"


@pytest.mark.parametrize(
    "bad_run_id",
    ["../evil", "a/b", "a\\b", "..", "", "run space", "run:colon"],
)
def test_rejects_unsafe_run_id(tmp_path, bad_run_id):
    recorder = TraceRecorder(tmp_path / "runs")

    with pytest.raises(TraceRecorderError):
        recorder.path_for(bad_run_id)


def test_write_failure_raises_trace_write_error(tmp_path):
    """目录位置被同名文件占住时，写入必须变成 TraceWriteError 而不是 OSError。"""
    blocked = tmp_path / "runs"
    blocked.write_text("我是文件，不是目录", encoding="utf-8")

    recorder = TraceRecorder(blocked)
    factory = EventFactory(run_id="run_blocked")

    with pytest.raises(TraceWriteError):
        recorder.emit(factory.make(EventType.RUN_STARTED))

    recorder.close()


# ---------- 并发 ----------


def test_concurrent_emit_keeps_all_lines(tmp_path):
    recorder = TraceRecorder(tmp_path / "runs")
    factory = EventFactory(run_id="run_threads")
    threads_count, per_thread = 4, 50

    def worker():
        for _ in range(per_thread):
            recorder.emit(factory.make(EventType.TOOL_STARTED, tool_name="scan_directory"))

    threads = [threading.Thread(target=worker) for _ in range(threads_count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    content = recorder.path_for("run_threads").read_text(encoding="utf-8")
    recorder.close()

    lines = content.splitlines()
    assert len(lines) == threads_count * per_thread
    # 每行都是完整 JSON，没有交错写坏的行
    sequences = [json.loads(line)["sequence"] for line in lines]
    assert sorted(sequences) == list(range(1, threads_count * per_thread + 1))
    assert len(set(sequences)) == len(sequences)


# ---------- 完整场景 ----------


def test_full_run_event_stream(tmp_path):
    """模拟一次两轮运行的完整事件流，核对顺序与内容。"""
    recorder = TraceRecorder(tmp_path / "runs")
    factory = EventFactory(run_id="run_full")

    with recorder:
        recorder.emit(factory.make(EventType.RUN_STARTED))
        recorder.emit(
            factory.make(
                EventType.MODEL_REQUEST_STARTED,
                step=1,
                request_id="req_1",
                messages_count=2,
                tools_count=3,
            )
        )
        recorder.emit(
            factory.make(
                EventType.MODEL_REQUEST_COMPLETED,
                step=1,
                request_id="req_1",
                duration_ms=640,
                tool_calls_count=1,
            )
        )
        recorder.emit(
            factory.make(
                EventType.TOOL_STARTED,
                step=1,
                tool_name="analyze_directory",
                tool_call_id="call_1",
            )
        )
        recorder.emit(
            factory.make(
                EventType.TOOL_COMPLETED,
                step=1,
                tool_name="analyze_directory",
                tool_call_id="call_1",
                status="ok",
                duration_ms=8,
            )
        )
        recorder.emit(
            factory.make(
                EventType.MODEL_REQUEST_STARTED,
                step=2,
                request_id="req_2",
                messages_count=4,
                tools_count=3,
            )
        )
        recorder.emit(
            factory.make(
                EventType.RUN_COMPLETED,
                step=2,
                status="ok",
                duration_ms=1200,
            )
        )

    lines = recorder.path_for("run_full").read_text(encoding="utf-8").splitlines()
    events = [json.loads(line) for line in lines]

    assert [e["event_type"] for e in events] == [
        "run_started",
        "model_request_started",
        "model_request_completed",
        "tool_started",
        "tool_completed",
        "model_request_started",
        "run_completed",
    ]
    assert [e["sequence"] for e in events] == list(range(1, 8))
    assert all(e["run_id"] == "run_full" for e in events)
    assert all(e["schema_version"] == SCHEMA_VERSION for e in events)
    # 事件里不该出现消息正文
    assert all("messages" not in e for e in events)


def test_failed_events_carry_error_type(tmp_path):
    recorder = TraceRecorder(tmp_path / "runs")
    factory = EventFactory(run_id="run_fail")

    with recorder:
        recorder.emit(factory.make(EventType.TOOL_FAILED, tool_name="scan_directory", error_type="FileNotFoundError"))

    payload = json.loads(
        recorder.path_for("run_fail").read_text(encoding="utf-8").strip()
    )
    assert payload["error_type"] == "FileNotFoundError"


def test_jsonl_survives_partial_run(tmp_path):
    """写到一半不关闭，已写入的内容也必须可读。"""
    recorder = TraceRecorder(tmp_path / "runs")
    factory = EventFactory(run_id="run_partial")

    recorder.emit(factory.make(EventType.RUN_STARTED))
    recorder.emit(factory.make(EventType.TOOL_STARTED, tool_name="scan_directory"))
    # 故意不 close：模拟程序在此处崩溃

    lines = recorder.path_for("run_partial").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert all(json.loads(line) for line in lines)
