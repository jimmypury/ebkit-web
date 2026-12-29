"""端到端测试：命令行入口、产物、退出码、确定性。"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent.parent
CLI = ROOT / "entrypoints" / "ebook_metadata.py"

EXIT_OK, EXIT_CONFIG, EXIT_REVIEW, EXIT_FAILED = 0, 2, 3, 4


def run_cli(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(CLI), *args],
        capture_output=True,
        text=True,
        timeout=600,
        cwd=str(ROOT),
    )


@pytest.fixture(scope="module")
def clean_dir(tmp_path_factory, samples) -> Path:
    """只含「可自动分类」样本的目录：用于断言退出码 0。"""
    d = tmp_path_factory.mktemp("clean")
    for name in ("native_plain", "native_outline", "scan_plain", "scan_ocr"):
        src = samples[name][0]
        (d / src.name).write_bytes(src.read_bytes())
    return d


def test_doctor_reports_dependencies():
    r = run_cli("doctor")
    assert r.returncode == EXIT_OK, r.stderr
    data = json.loads(r.stdout)
    assert data["checks"]["pdf_reader"]["available"] is True
    assert data["capabilities"]["pdf_shape_classification"] == "implemented"
    assert data["capabilities"]["bookmark_write"] == "implemented"
    assert data["capabilities"]["epub_export"] == "implemented"
    # 未实现能力必须显式标注（规格 19.3）
    assert data["capabilities"]["epub_extract"] == "not_implemented"


def test_version_flag():
    r = run_cli("--version")
    assert r.returncode == EXIT_OK
    assert "ebkit" in r.stdout


def test_classify_json_output_schema(clean_dir: Path):
    r = run_cli("classify", "--root", str(clean_dir), "--format", "json", "--quiet")
    assert r.returncode == EXIT_OK, r.stderr
    data = json.loads(r.stdout)
    for key in ("schema_version", "tool", "capabilities", "options", "thresholds",
                "summary", "records", "skipped"):
        assert key in data, key
    assert len(data["records"]) == 4
    for rec in data["records"]:
        for key in (
            "path", "file_name", "file_size", "resource_id", "book_type",
            "content_origin", "classification_confidence", "text_layer_status",
            "page_count_local", "page_count_kind", "shape", "outline",
            "encryption", "clarity", "eligibility", "tags_auto", "review_status",
            "errors", "timings_ms",
        ):
            assert key in rec, key
        assert rec["resource_id"].startswith("file:sha256:")
        assert rec["page_count_kind"] == "pdf_physical"


def test_classify_table_output_and_summary(clean_dir: Path):
    r = run_cli("classify", "--root", str(clean_dir), "--quiet")
    assert r.returncode == EXIT_OK, r.stderr
    assert "== 汇总 ==" in r.stdout
    assert "形态分布" in r.stdout
    assert "书签适用" in r.stdout
    # 声明未执行的工作（需求 14）
    assert "未执行 OCR" in r.stdout


def test_classify_writes_artifacts(clean_dir: Path, tmp_path: Path):
    out = tmp_path / "out"
    r = run_cli(
        "classify", "--root", str(clean_dir), "--output-dir", str(out), "--quiet"
    )
    assert r.returncode == EXIT_OK, r.stderr
    # 规格 6.1：两脚本必须产出 run.log / events.jsonl / summary.json
    for name in ("classification.json", "classification.jsonl", "summary.json",
                 "events.jsonl", "run.log"):
        assert (out / name).is_file(), name
    data = json.loads((out / "classification.json").read_text(encoding="utf-8"))
    assert len(data["records"]) == 4
    lines = (out / "classification.jsonl").read_text(encoding="utf-8").strip().split("\n")
    assert len(lines) == 4
    assert all(json.loads(line)["file_name"] for line in lines)
    summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    assert summary["counts"]["classified"] == 4
    assert summary["exit_code"] == EXIT_OK
    assert summary["claims"]["ocr_executed"] is False
    # 全部样本均无需复核 → 不产出 review.*（规格 6.1「有复核问题时必需」）
    assert not (out / "review.json").exists()
    # 没有临时文件残留（原子提交）
    assert sorted(p.name for p in out.iterdir()) == [
        "classification.json",
        "classification.jsonl",
        "events.jsonl",
        "run.log",
        "summary.json",
    ]
    # 每本书至少一个可追踪事件 + 运行起止事件
    events = [json.loads(x) for x in (out / "events.jsonl").read_text(encoding="utf-8").strip().split("\n")]
    codes = [e["code"] for e in events]
    assert codes[0] == "run_started" and codes[-1] == "run_finished"
    assert codes.count("classified") == 4
    assert all(e["run_id"] == summary["run_id"] for e in events)
    assert (out / "run.log").read_text(encoding="utf-8").count("stage=classify") >= 4


def test_output_is_deterministic(clean_dir: Path, tmp_path: Path):
    """同一输入两次运行，除时间戳/耗时外逐字节一致（ARCH-10）。"""

    def strip(data: dict) -> dict:
        data = json.loads(json.dumps(data))
        data.pop("generated_at", None)
        data.pop("summary", None)
        data.pop("run_id", None)
        for rec in data["records"]:
            rec.pop("timings_ms", None)
            rec.pop("fast_stat", None)
        return data

    a = run_cli("classify", "--root", str(clean_dir), "--format", "json", "--quiet")
    b = run_cli("classify", "--root", str(clean_dir), "--format", "json", "--quiet")
    assert a.returncode == b.returncode == EXIT_OK
    assert strip(json.loads(a.stdout)) == strip(json.loads(b.stdout))


def test_exit_code_3_when_review_pending(samples, tmp_path: Path):
    d = tmp_path / "review"
    d.mkdir()
    src = samples["mixed"][0]
    (d / src.name).write_bytes(src.read_bytes())
    r = run_cli("classify", "--root", str(d), "--format", "jsonl", "--quiet")
    assert r.returncode == EXIT_REVIEW
    rec = json.loads(r.stdout.strip())
    assert rec["review_status"] == "pending"


def test_review_artifacts_written_when_problems_exist(samples, tmp_path: Path):
    """规格 6.1：有复核问题时必须同时产出 review.json 与可读 review.md。"""
    d = tmp_path / "src"
    d.mkdir()
    for name in ("mixed", "blank", "scan_lowres"):
        src = samples[name][0]
        (d / src.name).write_bytes(src.read_bytes())
    out = tmp_path / "out"
    r = run_cli("classify", "--root", str(d), "--output-dir", str(out), "--quiet")
    assert r.returncode == EXIT_REVIEW, r.stderr

    review = json.loads((out / "review.json").read_text(encoding="utf-8"))
    assert review["run_id"].startswith("run-")
    assert review["items"], "应有复核项"
    ids = [it["item_id"] for it in review["items"]]
    assert ids == sorted(ids)  # 排序稳定且编号连续
    severities = [it["severity"] for it in review["items"]]
    assert severities == sorted(severities, key=["blocking", "warning", "info"].index)
    codes = {it["problem_code"] for it in review["items"]}
    assert "classification_unknown" in codes  # 全空白样本
    assert "low_resolution" in codes  # 低分辨率扫描
    for it in review["items"]:
        assert it["reason"] and it["suggestion"]
        assert it["evidence"]["rule_id"]

    md = (out / "review.md").read_text(encoding="utf-8")
    assert "# 分类复核清单" in md
    assert ids[0] in md
    assert "未执行 OCR" in md

    summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    assert summary["review"]["blocking"] >= 1
    assert sum(summary["review"].values()) == len(review["items"])


def test_events_record_failures_and_review(samples, tmp_path: Path):
    d = tmp_path / "src2"
    d.mkdir()
    for name in ("corrupt", "mixed"):
        src = samples[name][0]
        (d / src.name).write_bytes(src.read_bytes())
    out = tmp_path / "out2"
    r = run_cli("classify", "--root", str(d), "--output-dir", str(out), "--quiet")
    assert r.returncode == EXIT_FAILED, r.stderr
    events = [
        json.loads(line)
        for line in (out / "events.jsonl").read_text(encoding="utf-8").strip().split("\n")
    ]
    codes = {e["code"] for e in events}
    assert "run_started" in codes and "run_finished" in codes
    assert "needs_review" in codes
    assert codes & {"unreadable_source", "parse_error"}
    errors = [e for e in events if e["severity"] == "ERROR"]
    assert errors and all(e["recoverable"] is not None for e in errors)
    log = (out / "run.log").read_text(encoding="utf-8")
    assert "ERROR" in log


def test_skipped_objects_are_logged(samples, tmp_path: Path):
    d = tmp_path / "src3"
    d.mkdir()
    src = samples["native_plain"][0]
    (d / src.name).write_bytes(src.read_bytes())
    (d / "notes.txt").write_bytes(b"x" * 4096)  # 非 PDF → 应被跳过并记录
    out = tmp_path / "out3"
    r = run_cli("classify", "--root", str(d), "--output-dir", str(out), "--quiet")
    assert r.returncode == EXIT_OK, r.stderr
    events = [
        json.loads(line)
        for line in (out / "events.jsonl").read_text(encoding="utf-8").strip().split("\n")
    ]
    skip_events = [e for e in events if e["code"].startswith("skipped_")]
    assert skip_events, "跳过对象必须有可追踪事件（需求 14）"
    assert any("notes.txt" in (e["path"] or "") for e in skip_events)


def test_exit_code_4_when_unreadable(samples, tmp_path: Path):
    d = tmp_path / "broken"
    d.mkdir()
    src = samples["corrupt"][0]
    (d / src.name).write_bytes(src.read_bytes())
    r = run_cli("classify", "--root", str(d), "--format", "jsonl", "--quiet")
    assert r.returncode == EXIT_FAILED
    rec = json.loads(r.stdout.strip())
    assert {e["code"] for e in rec["errors"]} & {"unreadable_source", "parse_error"}


def test_exit_code_2_for_missing_root(tmp_path: Path):
    r = run_cli("classify", "--root", str(tmp_path / "does-not-exist"))
    assert r.returncode == EXIT_CONFIG
    assert "不存在" in r.stderr


def test_output_dir_inside_input_is_rejected(clean_dir: Path):
    r = run_cli(
        "classify", "--root", str(clean_dir), "--output-dir", str(clean_dir / "out")
    )
    assert r.returncode == EXIT_CONFIG
    assert "CFG-02" in r.stderr


def test_parallel_and_serial_agree(clean_dir: Path):
    def records(*extra: str) -> dict:
        r = run_cli(
            "classify", "--root", str(clean_dir), "--format", "json", "--quiet", *extra
        )
        assert r.returncode == EXIT_OK, r.stderr
        return {
            rec["file_name"]: (rec["book_type"], rec["text_layer_status"])
            for rec in json.loads(r.stdout)["records"]
        }

    assert records("--workers", "3") == records("--serial")


def test_limit_and_no_hash_options(clean_dir: Path):
    r = run_cli(
        "classify", "--root", str(clean_dir), "--format", "json", "--quiet",
        "--limit", "2", "--no-hash",
    )
    assert r.returncode == EXIT_OK
    data = json.loads(r.stdout)
    assert len(data["records"]) == 2
    assert all(rec["resource_id"] is None for rec in data["records"])


def test_timeout_is_reported_as_failure(clean_dir: Path):
    """极小超时必然触发：应产出结构化失败记录而不是崩溃（ARCH-07）。"""
    r = run_cli(
        "classify", "--root", str(clean_dir), "--format", "json", "--quiet",
        "--timeout", "0.001",
    )
    assert r.returncode in (EXIT_REVIEW, EXIT_FAILED)
    data = json.loads(r.stdout)
    codes = {e["code"] for rec in data["records"] for e in rec.get("errors", [])}
    assert codes, "应记录错误码"
    assert all(rec["review_status"] == "pending" for rec in data["records"])


def test_source_pdfs_unchanged_by_cli(clean_dir: Path):
    import hashlib

    before = {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(clean_dir.iterdir())
    }
    run_cli("classify", "--root", str(clean_dir), "--quiet")
    after = {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(clean_dir.iterdir())
    }
    assert before == after
