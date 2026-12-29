#!/usr/bin/env python3
"""电子书分类、元数据、书库维护和依赖自检。

用法示例：
    python3 entrypoints/ebook_metadata.py classify --root ./pdfs
    python3 entrypoints/ebook_metadata.py classify --root ./pdfs --format json --page-stats
    python3 entrypoints/ebook_metadata.py doctor

退出码（规格 10.5）：0 完成 / 2 参数错误 / 3 有待复核 / 4 有失败 / 130 用户中断。
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from ebkit import CAPABILITIES, __version__  # noqa: E402
from ebkit.app.batch import (  # noqa: E402
    EXIT_CONFIG,
    EXIT_INTERRUPTED,
    EXIT_OK,
    EXIT_REVIEW,
    BatchOptions,
    classify_batch,
    write_outputs,
)
from ebkit.app.classify import ClassifyOptions  # noqa: E402
from ebkit.app.metadata import MetadataOptions, extract_metadata, metadata_digest  # noqa: E402
from ebkit.infra.aiconfig import (  # noqa: E402
    ConfigError,
    load_ai_config_file,
    load_env_file,
    model_config,
)
from ebkit.infra.jsonio import canonical_dumps  # noqa: E402
from ebkit.infra.parallel import cpu_default_workers  # noqa: E402
from ebkit.infra.paths import same_object  # noqa: E402

TYPE_LABEL = {
    "scan_pdf": "扫描",
    "native_pdf": "原生",
    "mixed_pdf": "混合",
    "unknown_pdf": "未知",
}
LAYER_LABEL = {
    "native": "原生文本",
    "ocr": "OCR层",
    "mixed": "混合",
    "none": "无文本",
    "unusable": "不可用",
    "unknown": "未知",
}
ELIG_LABEL = {
    "eligible": "可生成书签",
    "needs_type_review": "需类型复核",
    "skip_unsupported_native_pdf": "跳过(原生)",
    "skip_existing_toc": "跳过(已有导航)",
    "review_existing_toc_broken": "复核(导航失效)",
    "skip_signed_pdf": "跳过(已签名)",
    "skip_unreadable": "跳过(不可读)",
    "skip_encrypted": "跳过(加密)",
}


def _fmt_conf(v: float | None) -> str:
    return "  --" if v is None else f"{v:5.1f}"


def _display_width(s: str) -> int:
    """按东亚宽字符计算显示宽度，保证表格对齐。"""
    import unicodedata

    return sum(2 if unicodedata.east_asian_width(c) in ("W", "F") else 1 for c in s)


def _pad(s: str, width: int) -> str:
    w = _display_width(s)
    if w > width:
        out = ""
        cur = 0
        for ch in s:
            cw = 2 if _display_width(ch) == 2 else 1
            if cur + cw > width - 1:
                break
            out += ch
            cur += cw
        return out + "…" + " " * max(0, width - cur - 2)
    return s + " " * (width - w)


def print_table(records: list[dict], *, name_width: int = 44) -> None:
    header = (
        f"{_pad('文件', name_width)} {_pad('类型', 6)} {_pad('置信', 5)} "
        f"{_pad('文本层', 10)} {_pad('页数', 6)} {_pad('导航', 12)} "
        f"{_pad('DPI', 6)} {_pad('书签适用性', 16)}"
    )
    print(header)
    print("-" * (name_width + 70))
    for r in records:
        outline = r.get("outline") or {}
        toc = outline.get("toc_validity", "unknown")
        toc_items = outline.get("items_total", 0)
        toc_col = f"{toc}({toc_items})" if toc_items else toc
        clarity = r.get("clarity") or {}
        dpi = clarity.get("dpi_estimate")
        elig = (r.get("eligibility") or {}).get("eligibility", "unknown")
        print(
            f"{_pad(r.get('file_name', '?'), name_width)} "
            f"{_pad(TYPE_LABEL.get(r.get('book_type', ''), r.get('book_type', '?')), 6)} "
            f"{_fmt_conf(r.get('classification_confidence'))} "
            f"{_pad(LAYER_LABEL.get(r.get('text_layer_status', ''), '?'), 10)} "
            f"{_pad(str(r.get('page_count_local') or '--'), 6)} "
            f"{_pad(toc_col, 12)} "
            f"{_pad('--' if dpi is None else str(int(dpi)), 6)} "
            f"{_pad(ELIG_LABEL.get(elig, elig), 16)}"
        )


def print_summary(summary: dict) -> None:
    c = summary["counts"]
    print()
    print("== 汇总 ==")
    print(
        f"发现路径 {c['paths_seen']}  已分类 {c['classified']}  "
        f"唯一内容 {c['unique_resource_ids']}  完全相同副本 {c['exact_duplicate_paths']}  "
        f"跳过对象 {c['skipped_objects']}"
    )
    print(f"待复核 {c['pending_review']}  硬失败 {c['hard_failures']}  总页数 {c['total_pages']}")
    rv = summary.get("review") or {}
    if rv:
        print(
            f"复核项:   阻断 {rv.get('blocking', 0)} / 注意 {rv.get('warning', 0)} / "
            f"记录 {rv.get('info', 0)}"
        )
    print(f"形态分布: {summary['book_type']}")
    print(f"文本层:   {summary['text_layer_status']}")
    print(f"书签适用: {summary['bookmark_eligibility']}")
    if summary["error_codes"]:
        print(f"错误码:   {summary['error_codes']}")
    print(f"声明:     {summary['claims']['note']}")
    ev = summary.get("events") or {}
    if ev:
        print(f"事件:     {ev}")
    print(f"耗时:     {summary['duration_ms'] / 1000:.1f}s（workers={summary['workers']}）")


def cmd_classify(args: argparse.Namespace) -> int:
    roots = [Path(r) for r in args.root]
    missing = [str(r) for r in roots if not r.exists()]
    if missing:
        print(f"错误：根路径不存在：{missing}", file=sys.stderr)
        return EXIT_CONFIG
    out_dir = Path(args.output_dir) if args.output_dir else None
    if out_dir:
        # CFG-02：输出目录不得位于输入根之内（避免把产物当藏书重复处理）
        for r in roots:
            try:
                if r.is_dir() and (
                    same_object(out_dir, r)
                    or out_dir.resolve().is_relative_to(r.resolve())
                ):
                    print(
                        f"错误：输出目录 {out_dir} 位于输入根 {r} 之内（CFG-02）",
                        file=sys.stderr,
                    )
                    return EXIT_CONFIG
            except (OSError, ValueError):
                pass

    copts = ClassifyOptions(
        compute_hash=not args.no_hash,
        include_page_stats=args.page_stats,
        max_uniform_samples=args.samples,
        collect_vector_stats=args.vector_stats,
        password=os.environ.get(args.password_env) if args.password_env else None,
    )
    bopts = BatchOptions(
        roots=roots,
        output_dir=out_dir,
        workers=args.workers or cpu_default_workers(),
        timeout_seconds=None if args.timeout <= 0 else float(args.timeout),
        serial=args.serial,
        limit=args.limit,
        recursive=not args.no_recursive,
        follow_symlinks=args.follow_symlinks,
        classify=copts,
    )

    show_progress = not args.quiet and args.format == "table"

    def progress(i: int, total: int, rec: dict) -> None:
        if show_progress:
            name = rec.get("file_name", "?")
            bt = TYPE_LABEL.get(rec.get("book_type", ""), "?")
            print(f"[{i}/{total}] {name} → {bt}", file=sys.stderr, flush=True)

    result = classify_batch(bopts, progress=progress)

    if args.format == "table":
        print_table(result.records)
        print_summary(result.summary)
    elif args.format == "json":
        print(canonical_dumps(result.to_json()))
    elif args.format == "jsonl":
        for rec in result.records:
            print(canonical_dumps(rec, indent=None))

    if out_dir:
        paths = write_outputs(result, out_dir)
        if args.format == "table":
            print("\n产物：")
            for k, v in paths.items():
                print(f"  {k}: {v}")
    return result.exit_code


ISBN_STATUS_LABEL = {
    "resolved": "已确定",
    "ambiguous": "多候选待定",
    "no_identifier": "确认无标识符",
    "identifier_unresolved": "未识别完成",
}


def print_metadata_table(records: list[dict]) -> None:
    header = (
        f"{_pad('文件', 40)} {_pad('页数', 5)} {_pad('ISBN', 15)} {_pad('状态', 12)} "
        f"{_pad('CIP', 5)} {_pad('书名(采纳)', 26)} {_pad('未决字段', 22)} {_pad('AI', 12)}"
    )
    print(header)
    print("-" * 150)
    for r in records:
        fields = r.get("fields") or {}
        ai = (r.get("ai") or {}).get("copyright_fields") or {}
        ai_col = ai.get("status", "-")
        usage = (r.get("ai") or {}).get("usage_total") or {}
        if usage.get("total_tokens") or usage.get("input_tokens"):
            tok = usage.get("total_tokens") or (
                (usage.get("input_tokens") or 0) + (usage.get("output_tokens") or 0)
            )
            ai_col = f"{ai_col}/{tok}tok"
        print(
            f"{_pad(r.get('file_name', '?'), 40)} "
            f"{_pad(str(r.get('page_count') or '--'), 5)} "
            f"{_pad(r.get('isbn') or '--', 15)} "
            f"{_pad(ISBN_STATUS_LABEL.get(r.get('isbn_status', ''), r.get('isbn_status', '?')), 12)} "
            f"{_pad('有' if r.get('cip') else '无', 5)} "
            f"{_pad(str(fields.get('book_name') or '--'), 26)} "
            f"{_pad(','.join(r.get('unresolved') or []) or '--', 22)} "
            f"{_pad(ai_col, 12)}"
        )


def print_metadata_summary(records: list[dict], ai_json: dict) -> None:
    from collections import Counter

    status = Counter(r.get("isbn_status") for r in records)
    tags = Counter(t for r in records for t in (r.get("tags_auto") or []))
    calls = sum((r.get("ai") or {}).get("budget", {}).get("calls_used", 0) for r in records)
    tokens = sum((r.get("ai") or {}).get("budget", {}).get("tokens_used", 0) for r in records)
    pending = sum(1 for r in records if r.get("review_status") == "pending")
    rejected = sum(len(r.get("rejected_evidence") or []) for r in records)
    print()
    print("== 汇总 ==")
    print(f"已处理 {len(records)} 本  待复核 {pending}  证据被拒 {rejected} 项")
    print(f"ISBN 状态: {dict(sorted(status.items()))}")
    print(f"标签:      {dict(sorted(tags.items()))}")
    print(f"AI 用量:   调用 {calls} 次，token {tokens}（按配置只统计数量，不计金额）")
    print(f"AI 生效任务: {ai_json.get('active_tasks') or '（未启用）'}")


def _ai_settings(args):
    offline = getattr(args, 'offline', False)
    if getattr(args, 'no_ai', False) or (args.model and offline):
        return load_ai_config_file(None, offline=True), []
    path = args.env_file
    if args.model and not path and Path('.env').is_file():
        path = '.env'
    loaded = load_env_file(path)
    if args.model:
        return model_config(args.model, offline=offline), loaded
    return load_ai_config_file(args.config, offline=offline), loaded


def cmd_metadata(args: argparse.Namespace) -> int:
    if args.db and args.no_hash:
        print('错误：--db 必须计算内容哈希，不能同时使用 --no-hash', file=sys.stderr)
        return EXIT_CONFIG
    if min(args.max_ai_pages, args.max_ocr_pages, args.front_pages, args.back_pages) < 0:
        print('错误：页数不能是负数', file=sys.stderr)
        return EXIT_CONFIG
    roots = [Path(r) for r in args.root]
    missing = [str(r) for r in roots if not r.exists()]
    if missing:
        print(f"错误：根路径不存在：{missing}", file=sys.stderr)
        return EXIT_CONFIG
    try:
        ai, loaded = _ai_settings(args)
        if loaded and not args.quiet:
            shown = [n for n in loaded if not n.startswith("__warning")]
            warn = [n for n in loaded if n.startswith("__warning")]
            print(f"已从密钥文件加载环境变量：{shown}", file=sys.stderr)
            for w in warn:
                print(f"提醒：密钥文件权限较宽（{w.split(':')[1]}），建议 chmod 600",
                      file=sys.stderr)
    except ConfigError as exc:
        print(f"配置错误：{exc}", file=sys.stderr)
        return EXIT_CONFIG

    from ebkit.infra.paths import discover_pdfs

    discovery = discover_pdfs(roots)
    files = discovery.files[: args.limit] if args.limit else discovery.files
    options = MetadataOptions(
        compute_hash=not args.no_hash,
        front_pages=args.front_pages,
        back_pages=args.back_pages,
        max_ai_pages=args.max_ai_pages,
        max_ocr_pages=args.max_ocr_pages,
        use_ai_fields=not args.no_ai,
        use_ai_ocr=not args.no_ai,
        include_page_texts=args.page_texts,
    )
    password = os.environ.get(args.password_env) if args.password_env else None

    store = None
    run_id = None
    digest = None
    lookup = None
    if args.db:
        from ebkit.app.batch import new_run_id
        from ebkit.infra.store import MetadataStore

        store = MetadataStore(args.db, tool_version=__version__)
        run_id = new_run_id()
        if not args.page_texts and not args.password_env:
            from functools import partial

            digest = metadata_digest(options, ai)
            if not args.force:
                lookup = partial(store.cached_metadata, config_digest=digest)
        if not args.quiet:
            print(f"元数据库：{args.db}（run_id={run_id}）", file=sys.stderr)

    records: list[dict] = []
    db_stats = {"inserted": 0, "updated": 0, "skipped_no_hash": 0, "reused": 0}
    for i, f in enumerate(files, start=1):
        if not args.quiet and args.format == "table":
            print(f"[{i}/{len(files)}] {f.name}", file=sys.stderr, flush=True)
        rec = extract_metadata(f, options=options, ai=ai, password=password, lookup=lookup).to_json()
        records.append(rec)
        if store is not None:
            from ebkit.infra.paths import canonical_key

            if rec['cache_hit']:
                store.record_location(rec, canonical_key(f))
                db_stats['reused'] += 1
                continue
            try:
                res = store.upsert_record(rec, run_id=run_id, canonical_path=canonical_key(f),
                                          config_digest=digest)
                db_stats["inserted" if res.created else "updated"] += 1
            except ValueError as exc:
                db_stats["skipped_no_hash"] += 1
                print(f"未入库：{exc}", file=sys.stderr)

    if args.format == "table":
        print_metadata_table(records)
        print_metadata_summary(records, ai.to_json())
    elif args.format == "json":
        print(
            canonical_dumps(
                {
                    "tool": {"name": "ebkit", "version": __version__, "component": "metadata"},
                    "ai_config": ai.to_json(),
                    "records": records,
                }
            )
        )
    else:
        for rec in records:
            print(canonical_dumps(rec, indent=None))

    if args.output_dir:
        from ebkit.infra.jsonio import atomic_write_text, write_jsonl

        out = Path(args.output_dir)
        atomic_write_text(
            out / "metadata.json",
            canonical_dumps(
                {
                    "tool": {"name": "ebkit", "version": __version__, "component": "metadata"},
                    "ai_config": ai.to_json(),
                    "records": records,
                }
            )
            + "\n",
        )
        write_jsonl(out / "metadata.jsonl", records)
        if args.format == "table":
            print(f"\n产物：{out / 'metadata.json'}, {out / 'metadata.jsonl'}")

    if store is not None:
        counts = store.counts()
        store.close()
        if args.format == "table":
            print(
                f"\n入库：新增 {db_stats['inserted']} / 更新 {db_stats['updated']}"
                + f" / 复用 {db_stats['reused']}"
                + (f" / 未入库 {db_stats['skipped_no_hash']}" if db_stats["skipped_no_hash"] else "")
            )
            print(f"库内累计：{counts}")

    if any(r.get('errors') for r in records):
        return 4
    if any(r.get("review_status") == "pending" for r in records):
        return EXIT_REVIEW
    return EXIT_OK


def cmd_relocate(args: argparse.Namespace) -> int:
    import sqlite3

    from ebkit.infra.relocate import relocate

    try:
        result = relocate(args.db, args.root, apply=args.apply, backup=args.backup)
    except (OSError, sqlite3.Error, RuntimeError, ValueError) as exc:
        print(f'迁移失败：{exc}', file=sys.stderr)
        return EXIT_CONFIG
    print(canonical_dumps(result))
    return EXIT_REVIEW if any(result['skipped'].values()) else EXIT_OK


def cmd_export(args: argparse.Namespace) -> int:
    """把库内元数据导出为 CSV / JSON，主键为文件 SHA-256。"""
    import csv

    from ebkit.infra.store import MetadataStore

    if not Path(args.db).is_file():
        print(f"错误：数据库不存在：{args.db}", file=sys.stderr)
        return EXIT_CONFIG
    if args.output and (same_object(args.db, args.output) or Path(args.output).suffix.lower() == '.pdf'):
        print('错误：导出目标不能是数据库自身或 PDF', file=sys.stderr)
        return EXIT_CONFIG
    with MetadataStore(args.db, read_only=True) as store:
        rows = store.pending_rows() if args.pending_only else store.export_rows()
    if args.only_with_isbn:
        rows = [r for r in rows if r.get("isbn")]

    out = Path(args.output) if args.output else None
    if args.format == "json":
        text = canonical_dumps(rows) + "\n"
        if out:
            from ebkit.infra.jsonio import atomic_write_text

            atomic_write_text(out, text)
            print(f"已导出 {len(rows)} 条 → {out}")
        else:
            print(text, end="")
        return EXIT_OK

    fieldnames = list(rows[0].keys()) if rows else []
    if out:
        import io

        from ebkit.infra.jsonio import atomic_write_text

        fh = io.StringIO(newline='')
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
        atomic_write_text(out, '\ufeff' + fh.getvalue())
        print(f"已导出 {len(rows)} 条 → {out}（UTF-8 BOM，Excel 可直接打开）")
    else:
        writer = csv.DictWriter(sys.stdout, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
    return EXIT_OK


def _probe_provider(ai, name: str) -> dict:
    """极小连通性探测：纯文本请求（不发图），只为验证协议/端点/密钥/模型可用。"""
    from ebkit.adapters.ai_http.client import AiVisionModel
    from ebkit.core.errors import EbkitError

    prov = ai.provider(name)
    model = AiVisionModel(prov, ai)
    out: dict = {"provider": name, "protocol": prov.protocol.value if prov.protocol else None,
                 "model": prov.model, "api_url": prov.api_url}
    try:
        result = model.infer(
            "ocr_page",
            [],  # 不发图：既省钱，也不触发 allow_remote_images 闸门
            prompt='连通性自检。请只输出 JSON：{"text": "ok"}',
        )
        out.update(
            {
                "reachable": True,
                "structured_mode": result.structured_mode,
                "returned_text": (result.data.get("text") or "")[:40],
                "usage": result.usage.to_json(),
                "attempts": result.attempts,
                "latency_ms": result.latency_ms,
            }
        )
    except EbkitError as exc:
        out.update({"reachable": False, "error_code": exc.code.code, "error": exc.message[:200]})
    except Exception as exc:  # noqa: BLE001
        out.update({"reachable": False, "error_code": "unexpected",
                    "error": f"{type(exc).__name__}: {exc}"})
    return out


def cmd_doctor(args: argparse.Namespace) -> int:
    """依赖自检（规格 4 章 selfcheck、需求 12.1）。"""
    report: dict = {"tool": {"name": "ebkit", "version": __version__}, "checks": {}, "fatal": []}
    report["checks"]["python"] = {
        "version": sys.version.split()[0],
        "ok": sys.version_info >= (3, 10),
        "note": "规格建议 3.11/3.12；当前环境 3.10 已验证可运行",
    }
    try:
        from ebkit.adapters.pdf_pymupdf import PyMuPdfReader

        report["checks"]["pdf_reader"] = PyMuPdfReader().selfcheck()
    except Exception as exc:
        report["checks"]["pdf_reader"] = {"available": False, "error": str(exc)}
        report["fatal"].append("pymupdf_missing")
    for name, mod in (("pillow", "PIL"), ("pyyaml", "yaml")):
        try:
            __import__(mod)
            report["checks"][name] = {"available": True}
        except Exception:
            report["checks"][name] = {"available": False, "note": "本次分类功能不需要"}
    report["capabilities"] = CAPABILITIES
    report["ai"] = {
        "protocols_supported": ["openai_chat", "openai_responses", "anthropic_messages"],
        "tasks_implemented": ["ocr_page", "page_classify", "copyright_fields"],
        "note": "协议与 api_url 无默认值，必须在配置中显式指定",
    }
    cfg_path = getattr(args, "config", None)
    if cfg_path or args.model:
        try:
            ai, loaded = _ai_settings(args)
            report["ai"]["env_file_vars"] = [n for n in loaded if not n.startswith("__warning")]
            report["ai"]["config"] = ai.to_json()
            report["ai"]["selfcheck"] = []
            from ebkit.adapters.ai_http.client import AiVisionModel

            for prov in ai.providers:
                report["ai"]["selfcheck"].append(
                    AiVisionModel(prov, ai).selfcheck().to_json()
                )
            if getattr(args, "probe", False):
                report["ai"]["probe"] = [
                    _probe_provider(ai, name)
                    for name in sorted({n for n in ai.routes.values() if n})
                ]
                if any(not p.get("reachable") for p in report["ai"]["probe"]):
                    report["fatal"].append("ai_probe_failed")
        except ConfigError as exc:
            report["ai"]["config_error"] = str(exc)
            report["fatal"].append("ai_config_invalid")
    print(canonical_dumps(report))
    return EXIT_CONFIG if report["fatal"] else 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="ebook_metadata.py",
        description="PDF 形态分类、书目提取与书库维护",
    )
    p.add_argument("--version", action="version", version=f"ebkit {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    c = sub.add_parser("classify", help="发现并分类 PDF（ALG-06）")
    c.add_argument("--root", action="append", required=True, help="根目录或单个文件，可重复")
    c.add_argument("--output-dir", default=None, help="写出 classification.json 等产物")
    c.add_argument("--workers", type=int, default=0, help="并行进程数，0=自动")
    c.add_argument("--timeout", type=float, default=900.0, help="单文件超时秒，<=0 表示不限")
    c.add_argument("--serial", action="store_true", help="单进程执行（调试用）")
    c.add_argument("--limit", type=int, default=None, help="只处理前 N 个文件")
    c.add_argument("--samples", type=int, default=24, help="均匀抽样页数（另加首尾页）")
    c.add_argument("--no-hash", action="store_true", help="跳过内容 hash（不产生 resource_id）")
    c.add_argument("--page-stats", action="store_true", help="输出逐页统计（证据）")
    c.add_argument("--vector-stats", action="store_true", help="统计矢量绘图数量（较慢）")
    c.add_argument("--no-recursive", action="store_true")
    c.add_argument("--follow-symlinks", action="store_true")
    c.add_argument("--password-env", default=None, help="从环境变量读取 PDF 口令")
    c.add_argument("--format", choices=("table", "json", "jsonl"), default="table")
    c.add_argument("--quiet", action="store_true")
    c.set_defaults(func=cmd_classify)

    m = sub.add_parser("metadata", help="抽取书目元数据（本地优先，可选接入 AI）")
    m.add_argument("--root", action="append", required=True, help="根目录或单个文件，可重复")
    mc = m.add_mutually_exclusive_group()
    mc.add_argument("--config", default=None, help="含 ai: 段的 YAML 配置")
    mc.add_argument("--model", help="使用 API_URL/API_KEY，默认从 .env 加载，允许发送候选页图及文本")
    m.add_argument("--env-file", default=None, help="KEY=VALUE 形式的密钥文件")
    m.add_argument("--offline", action="store_true", help="禁用所有远程端点（仅保留回环）")
    m.add_argument("--no-ai", action="store_true", help="完全不使用 AI，只走本地文本层")
    m.add_argument("--front-pages", type=int, default=20)
    m.add_argument("--back-pages", type=int, default=5)
    m.add_argument("--max-ai-pages", type=int, default=4, help="每本送模型的页数上限")
    m.add_argument("--max-ocr-pages", type=int, default=6, help="每本 OCR 页数上限")
    m.add_argument("--limit", type=int, default=None)
    m.add_argument("--page-texts", action="store_true", help="输出各页文本（体积大）")
    m.add_argument('--force', action='store_true', help='忽略数据库中已完成的抽取结果')
    m.add_argument("--password-env", default=None)
    m.add_argument("--output-dir", default=None)
    m.add_argument("--db", default=None,
                   help="写入 SQLite 元数据库（以文件 sha256 为主键，重复运行只更新）")
    m.add_argument("--no-hash", action="store_true",
                   help="跳过 sha256（与 --db 互斥：无身份不入库）")
    m.add_argument("--format", choices=("table", "json", "jsonl"), default="table")
    m.add_argument("--quiet", action="store_true")
    m.set_defaults(func=cmd_metadata)

    r = sub.add_parser('relocate', help='按内容哈希重定位失效路径，默认仅预览')
    r.add_argument('--db', type=Path, required=True)
    r.add_argument('--root', type=Path, required=True, help='迁移后的书库目录')
    r.add_argument('--apply', action='store_true', help='备份后应用已核实的路径变更')
    r.add_argument('--backup', type=Path, help='备份文件名，必须为新文件')
    r.set_defaults(func=cmd_relocate)

    e = sub.add_parser("export", help="从元数据库导出（CSV/JSON，主键为 sha256）")
    e.add_argument("--db", required=True)
    e.add_argument("--output", default=None, help="输出文件；省略则打印到 stdout")
    e.add_argument("--format", choices=("csv", "json"), default="csv")
    e.add_argument("--only-with-isbn", action="store_true")
    e.add_argument('--pending-only', action='store_true', help='仅导出待复核书目')
    e.set_defaults(func=cmd_export)

    d = sub.add_parser("doctor", help="依赖自检；带 --config 时同时校验 AI 配置")
    dc = d.add_mutually_exclusive_group()
    dc.add_argument("--config", default=None, help="含 ai: 段的 YAML 配置")
    dc.add_argument("--model", help="使用 API_URL/API_KEY，默认从 .env 加载")
    d.add_argument("--env-file", default=None, help="KEY=VALUE 形式的密钥文件")
    d.add_argument(
        "--probe",
        action="store_true",
        help="向已路由的端点各发一次极小的纯文本请求，验证协议/密钥/模型是否可用",
    )
    d.set_defaults(func=cmd_doctor)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args))
    except KeyboardInterrupt:
        print("\n已中断（进度可通过重新运行恢复）", file=sys.stderr)
        return EXIT_INTERRUPTED


if __name__ == "__main__":
    sys.exit(main())
