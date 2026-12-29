"""事件与日志输出的单元测试（规格 6.9、SEC-05）。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ebkit.infra.events import EventSink, redact


def test_redact_masks_secret_keys():
    data = {
        "api_key": "AKIA123456",
        "nested": {"password": "hunter2", "keep": 1},
        "list": [{"token": "abc"}, {"ok": "v"}],
        "plain": "value",
    }
    out = redact(data)
    assert out["api_key"] == "***"
    assert out["nested"]["password"] == "***"
    assert out["nested"]["keep"] == 1
    assert out["list"][0]["token"] == "***"
    assert out["list"][1]["ok"] == "v"
    assert out["plain"] == "value"


def test_redact_is_case_insensitive_and_partial():
    assert redact({"API_KEY_ENV": "X"})["API_KEY_ENV"] == "***"
    assert redact({"Authorization": "Bearer x"})["Authorization"] == "***"


def test_events_written_to_both_files(tmp_path: Path):
    with EventSink("run-1", tmp_path) as sink:
        sink.info("discover_done", "发现 3 个候选", stage="discover", detail={"count": 3})
        sink.warn("needs_review", "混合 PDF 需复核", stage="classify", path="/x/a.pdf")
        sink.error("parse_error", "无法解析", stage="probe", recoverable=True)

    lines = (tmp_path / "events.jsonl").read_text(encoding="utf-8").strip().split("\n")
    assert len(lines) == 3
    first = json.loads(lines[0])
    assert first["seq"] == 1
    assert first["run_id"] == "run-1"
    assert first["code"] == "discover_done"
    assert first["detail"] == {"count": 3}
    # seq 单调递增（便于中断后对账）
    assert [json.loads(x)["seq"] for x in lines] == [1, 2, 3]

    log = (tmp_path / "run.log").read_text(encoding="utf-8")
    assert "run=run-1" in log
    assert "stage=classify" in log
    assert "code=parse_error" in log
    assert "可恢复" in log


def test_secrets_never_reach_disk(tmp_path: Path):
    with EventSink("run-2", tmp_path) as sink:
        sink.info("probe", "打开加密文件", detail={"password": "hunter2", "path": "/a.pdf"})
    text = (tmp_path / "events.jsonl").read_text(encoding="utf-8")
    assert "hunter2" not in text
    assert "***" in text


def test_resource_id_shortened_in_log(tmp_path: Path):
    rid = "file:sha256:" + "ab" * 32
    with EventSink("run-3", tmp_path) as sink:
        sink.info("classified", "已分类", resource_id=rid)
    log = (tmp_path / "run.log").read_text(encoding="utf-8")
    assert "res=abababababab" in log
    assert rid not in log


def test_memory_only_sink_without_output_dir():
    sink = EventSink("run-4", None)
    sink.info("a", "one")
    sink.warn("b", "two")
    assert len(sink.events) == 2
    assert sink.counts_by_severity() == {"INFO": 1, "WARN": 1}
    sink.close()


def test_min_log_severity_filters_run_log_only(tmp_path: Path):
    with EventSink("run-5", tmp_path, min_log_severity="WARN") as sink:
        sink.info("quiet", "只进 jsonl")
        sink.warn("loud", "进两处")
    assert len((tmp_path / "events.jsonl").read_text(encoding="utf-8").strip().split("\n")) == 2
    log = (tmp_path / "run.log").read_text(encoding="utf-8")
    assert "quiet" not in log
    assert "loud" in log


def test_unknown_severity_rejected():
    sink = EventSink("run-6", None)
    with pytest.raises(ValueError):
        sink.emit("x", "y", severity="FATAL")
    sink.close()
