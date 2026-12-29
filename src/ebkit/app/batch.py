"""批量分类编排 + 汇总报告（规格 7.2 的分类子集、6.9 summary.json、10.5 退出码）。"""

from __future__ import annotations

import time
import uuid
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from .. import SCHEMA_VERSION, __version__
from ..core.enums import BookmarkEligibility
from ..core.review import collect_review_items, severity_counts
from ..infra.events import EventSink
from ..infra.jsonio import atomic_write_text, canonical_dumps, write_jsonl
from ..infra.parallel import TaskOutcome, run_parallel, run_serial
from ..infra.paths import DiscoveryResult, discover_pdfs
from ..infra.report import render_review_markdown
from .classify import ClassifyOptions, classify_worker, run_header

EXIT_OK = 0
EXIT_CONFIG = 2
EXIT_REVIEW = 3
EXIT_FAILED = 4
EXIT_INTERRUPTED = 130


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def new_run_id() -> str:
    """`run-<UTC 时间戳>-<随机后缀>`（规格 6.9）。"""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"run-{stamp}-{uuid.uuid4().hex[:6]}"


@dataclass
class BatchOptions:
    roots: list[Path]
    output_dir: Path | None = None
    workers: int = 2
    timeout_seconds: float | None = 900.0
    serial: bool = False
    limit: int | None = None
    recursive: bool = True
    follow_symlinks: bool = False
    min_file_bytes: int = 1024
    run_id: str | None = None
    classify: ClassifyOptions = field(default_factory=ClassifyOptions)


@dataclass
class BatchResult:
    header: dict
    records: list[dict]
    discovery: DiscoveryResult
    summary: dict
    exit_code: int
    run_id: str = ""
    review_items: list[dict] = field(default_factory=list)
    review_markdown: str = ""

    def to_json(self) -> dict:
        return {
            **self.header,
            "run_id": self.run_id,
            "generated_at": self.summary.get("finished_at"),
            "summary": self.summary,
            "skipped": [s.to_json() for s in self.discovery.skipped],
            "records": self.records,
        }

    def review_json(self) -> dict:
        return {
            "schema_version": SCHEMA_VERSION,
            "run_id": self.run_id,
            "generated_at": self.summary.get("finished_at"),
            "tool": self.header.get("tool"),
            "editable_contract": {
                "note": "本阶段的复核清单为只读诊断；形态结论的人工修订入口属后续阶段",
                "unset_semantics": "缺省键=不修改；显式 null=清空为未知（需求 9.3.2）",
            },
            "counts": severity_counts_from_items(self.review_items),
            "items": self.review_items,
        }


def _iter_payloads(files: list[Path], options: ClassifyOptions) -> Iterator[tuple[str, dict]]:
    for f in files:
        yield str(f), {"path": str(f), "options": asdict(options)}


def _failure_record(path: str, outcome: TaskOutcome) -> dict:
    """把子进程崩溃/超时转成结构化记录（ARCH-07：不吞掉、不中断批次）。"""
    code = {
        "timeout": "budget_exceeded",
        "crash": "parse_error",
        "exception": "parse_error",
    }.get(outcome.error_kind or "", "parse_error")
    return {
        "path": path,
        "file_name": Path(path).name,
        "book_type": "unknown_pdf",
        "content_origin": "unknown",
        "classification_confidence": None,
        "text_layer_status": "unknown",
        "page_count_local": None,
        "page_count_kind": "unknown",
        "review_status": "pending",
        "tags_auto": ["needs_review", "parse_error"],
        "errors": [
            {
                "code": code,
                "message": outcome.error or "worker failed",
                "recoverable": True,
                "detail": {"error_kind": outcome.error_kind},
            }
        ],
        "timings_ms": {"total": outcome.duration_ms},
        "eligibility": {
            "eligibility": BookmarkEligibility.SKIP_UNREADABLE.value,
            "reason_code": code,
            "reason": "分类未完成，书签适用性未知",
            "notes": [],
        },
    }


def severity_counts_from_items(items: list[dict]) -> dict[str, int]:
    out = {"blocking": 0, "warning": 0, "info": 0}
    for it in items:
        out[it["severity"]] = out.get(it["severity"], 0) + 1
    return out


def _emit_record_events(sink: EventSink, rec: dict) -> None:
    """每条记录至少产生一个事件；异常与低置信度必须可追踪（需求 14 末段）。"""
    shape = rec.get("shape") or {}
    conf = rec.get("classification_confidence")
    sink.info(
        "classified",
        f"{rec.get('file_name')} → {rec.get('book_type')}"
        + (f"（置信度 {conf:.1f}）" if isinstance(conf, (int, float)) else "（置信度未知）"),
        stage="classify",
        resource_id=rec.get("resource_id"),
        path=rec.get("path"),
        detail={
            "rule_id": shape.get("rule_id"),
            "text_layer_status": rec.get("text_layer_status"),
            "page_count_local": rec.get("page_count_local"),
            "eligibility": (rec.get("eligibility") or {}).get("eligibility"),
        },
    )
    for err in rec.get("errors") or []:
        sink.emit(
            err.get("code", "unknown"),
            err.get("message", ""),
            stage="classify",
            severity="ERROR" if err.get("code") in ("unreadable_source", "permission_denied") else "WARN",
            resource_id=rec.get("resource_id"),
            path=rec.get("path"),
            recoverable=err.get("recoverable"),
            detail=err.get("detail") or {},
        )
    if rec.get("review_status") == "pending":
        sink.warn(
            "needs_review",
            f"{rec.get('file_name')} 需要人工复核（{','.join(rec.get('tags_auto') or [])}）",
            stage="classify",
            resource_id=rec.get("resource_id"),
            path=rec.get("path"),
            recoverable=True,
        )


def build_summary(
    records: list[dict],
    discovery: DiscoveryResult,
    *,
    started_at: str,
    finished_at: str,
    duration_ms: int,
    workers: int,
) -> dict:
    types = Counter(r.get("book_type", "unknown_pdf") for r in records)
    origins = Counter(r.get("content_origin", "unknown") for r in records)
    layers = Counter(r.get("text_layer_status", "unknown") for r in records)
    elig = Counter(
        (r.get("eligibility") or {}).get("eligibility", "unknown") for r in records
    )
    reasons = Counter(
        (r.get("eligibility") or {}).get("reason_code", "unknown") for r in records
    )
    error_codes = Counter(
        e.get("code", "unknown") for r in records for e in (r.get("errors") or [])
    )
    tags = Counter(t for r in records for t in (r.get("tags_auto") or []))
    pending = [r for r in records if r.get("review_status") == "pending"]
    failed = [
        r
        for r in records
        if any(
            (e.get("code") in ("unreadable_source", "permission_denied"))
            for e in (r.get("errors") or [])
        )
    ]
    pages = [r.get("page_count_local") or 0 for r in records]
    unique_ids = {r.get("resource_id") for r in records if r.get("resource_id")}

    return {
        "started_at": started_at,
        "finished_at": finished_at,
        "duration_ms": duration_ms,
        "workers": workers,
        "counts": {
            "paths_seen": len(records) + len(discovery.skipped),
            "classified": len(records),
            "unique_resource_ids": len(unique_ids),
            "exact_duplicate_paths": max(0, len(records) - len(unique_ids))
            if unique_ids
            else 0,
            "skipped_objects": len(discovery.skipped),
            "pending_review": len(pending),
            "hard_failures": len(failed),
            "total_pages": sum(pages),
        },
        "book_type": dict(sorted(types.items())),
        "content_origin": dict(sorted(origins.items())),
        "text_layer_status": dict(sorted(layers.items())),
        "bookmark_eligibility": dict(sorted(elig.items())),
        "eligibility_reason": dict(sorted(reasons.items())),
        "error_codes": dict(sorted(error_codes.items())),
        "tags_auto": dict(sorted(tags.items())),
        "claims": {
            "ocr_executed": False,
            "network_completed": False,
            "full_page_scan": False,
            "note": "本次只完成形态分类与导航探测；未执行 OCR、未联网、未做全书页码扫描",
        },
    }


def classify_batch(options: BatchOptions, *, progress=None, sink=None) -> BatchResult:
    started = now_iso()
    t0 = time.monotonic()
    run_id = options.run_id or new_run_id()
    own_sink = sink is None
    sink = sink or EventSink(run_id, options.output_dir)
    sink.info(
        "run_started",
        f"开始分类：{len(options.roots)} 个根路径",
        stage="discover",
        detail={
            "roots": [str(r) for r in options.roots],
            "workers": 1 if options.serial else options.workers,
            "timeout_seconds": options.timeout_seconds,
            "compute_hash": options.classify.compute_hash,
        },
    )
    discovery = discover_pdfs(
        options.roots,
        recursive=options.recursive,
        follow_symlinks=options.follow_symlinks,
        min_file_bytes=options.min_file_bytes,
    )
    sink.info(
        "discover_done",
        f"发现 {len(discovery.files)} 个 PDF，跳过 {len(discovery.skipped)} 个对象",
        stage="discover",
        detail={"found": len(discovery.files), "skipped": len(discovery.skipped)},
    )
    for skipped in discovery.skipped:
        sink.info(
            f"skipped_{skipped.reason}",
            f"跳过 {skipped.kind}：{skipped.reason}",
            stage="discover",
            path=skipped.path,
            detail=skipped.detail,
        )
    files = discovery.files[: options.limit] if options.limit else discovery.files

    records: list[dict] = []
    payloads = list(_iter_payloads(files, options.classify))
    runner = (
        run_serial(classify_worker, payloads)
        if options.serial
        else run_parallel(
            classify_worker,
            payloads,
            workers=options.workers,
            timeout_seconds=options.timeout_seconds,
        )
    )
    interrupted = False
    try:
        for i, outcome in enumerate(runner, start=1):
            if outcome.ok and isinstance(outcome.value, dict):
                rec = outcome.value
                rec.setdefault("timings_ms", {})["total"] = outcome.duration_ms
                _emit_record_events(sink, rec)
            else:
                rec = _failure_record(outcome.key, outcome)
                sink.error(
                    rec["errors"][0]["code"],
                    f"处理失败（{outcome.error_kind}）：{outcome.error}",
                    stage="classify",
                    path=outcome.key,
                    recoverable=True,
                    detail={"duration_ms": outcome.duration_ms},
                )
            records.append(rec)
            if progress:
                progress(i, len(payloads), rec)
    except KeyboardInterrupt:  # pragma: no cover - 交互中断
        interrupted = True
        sink.warn("interrupted", "收到中断信号，停止取新任务", stage="classify", recoverable=True)

    records.sort(key=lambda r: r.get("path", ""))
    finished = now_iso()
    summary = build_summary(
        records,
        discovery,
        started_at=started,
        finished_at=finished,
        duration_ms=int((time.monotonic() - t0) * 1000),
        workers=1 if options.serial else options.workers,
    )
    header = run_header(roots=[str(r) for r in options.roots], options=options.classify)
    header["run_id"] = run_id
    review_items = collect_review_items(records)

    if interrupted:
        exit_code = EXIT_INTERRUPTED
    elif summary["counts"]["hard_failures"]:
        exit_code = EXIT_FAILED
    elif summary["counts"]["pending_review"]:
        exit_code = EXIT_REVIEW
    else:
        exit_code = EXIT_OK

    summary["review"] = severity_counts(review_items)
    summary["events"] = sink.counts_by_severity()
    sink.info(
        "run_finished",
        f"完成：{len(records)} 本，待复核 {summary['counts']['pending_review']}，"
        f"退出码 {exit_code}",
        stage="-",
        detail={"exit_code": exit_code, "duration_ms": summary["duration_ms"]},
    )
    if own_sink:
        sink.close()

    return BatchResult(
        header=header,
        records=records,
        discovery=discovery,
        summary=summary,
        exit_code=exit_code,
        run_id=run_id,
        review_items=[it.to_json() for it in review_items],
        review_markdown=render_review_markdown(
            review_items, summary=summary, tool=header["tool"], run_id=run_id
        ),
    )


def write_outputs(result: BatchResult, output_dir: Path) -> dict[str, Path]:
    """写出全部产物（原子提交）。

    规格 6.1 要求两脚本必须产出 `run.log` / `events.jsonl` / `summary.json`；
    存在复核问题时还必须产出 `review.json` + 可读 `review.md`。
    `run.log` 与 `events.jsonl` 由 EventSink 在运行过程中流式写入。
    """
    output_dir = Path(output_dir)
    paths = {
        "classification_json": output_dir / "classification.json",
        "classification_jsonl": output_dir / "classification.jsonl",
        "summary_json": output_dir / "summary.json",
    }
    atomic_write_text(paths["classification_json"], canonical_dumps(result.to_json()) + "\n")
    write_jsonl(paths["classification_jsonl"], result.records)
    atomic_write_text(
        paths["summary_json"],
        canonical_dumps(
            {
                "schema_version": SCHEMA_VERSION,
                "tool": {"name": "ebkit", "version": __version__},
                "run_id": result.run_id,
                **result.summary,
                "exit_code": result.exit_code,
            }
        )
        + "\n",
    )
    if result.review_items:
        paths["review_json"] = output_dir / "review.json"
        paths["review_md"] = output_dir / "review.md"
        atomic_write_text(paths["review_json"], canonical_dumps(result.review_json()) + "\n")
        atomic_write_text(paths["review_md"], result.review_markdown)
    for name in ("events.jsonl", "run.log"):
        p = output_dir / name
        if p.exists():
            paths[name.replace(".", "_")] = p
    return paths
