"""复核清单生成与渲染的单元测试（规格 6.8、9.3）。"""

from __future__ import annotations

from ebkit.core.review import (
    PROBLEM_CATALOG,
    SEVERITY_ORDER,
    collect_review_items,
    severity_counts,
)
from ebkit.infra.report import render_review_markdown


def rec(**kw) -> dict:
    base = {
        "path": "/books/a.pdf",
        "file_name": "a.pdf",
        "resource_id": "file:sha256:" + "aa" * 32,
        "book_type": "native_pdf",
        "classification_confidence": 99.0,
        "text_layer_status": "native",
        "page_count_local": 100,
        "review_status": "not_needed",
        "tags_auto": [],
        "errors": [],
        "shape": {
            "rule_id": "CLS-D2-native-dominant",
            "kind_ratios": {"text_native": 1.0},
            "effective_samples": 20,
            "sampled_pages": [1, 2, 3],
        },
        "eligibility": {"eligibility": "skip_unsupported_native_pdf",
                        "reason_code": "unsupported_native_pdf"},
        "outline": {"toc_validity": "absent"},
        "clarity": {"verdict": "not_applicable"},
        "encryption": {},
    }
    base.update(kw)
    return base


def test_clean_record_produces_no_items():
    assert collect_review_items([rec()]) == []


def test_unknown_classification_is_blocking():
    items = collect_review_items(
        [rec(book_type="unknown_pdf", classification_confidence=None,
             tags_auto=["classification_unknown"])]
    )
    assert len(items) == 1
    assert items[0].severity == "blocking"
    assert items[0].problem_code == "classification_unknown"
    assert items[0].item_id == "rv-0001"
    assert items[0].evidence["rule_id"] == "CLS-D2-native-dominant"


def test_weak_dominant_is_warning():
    items = collect_review_items([rec(tags_auto=["classification_uncertain", "native"])])
    assert [i.problem_code for i in items] == ["classification_uncertain"]
    assert items[0].severity == "warning"


def test_error_codes_become_items():
    items = collect_review_items(
        [rec(errors=[{"code": "unreadable_source", "message": "坏文件", "recoverable": True}])]
    )
    assert items[0].problem_code == "unreadable_source"
    assert items[0].severity == "blocking"
    assert items[0].evidence["errors"]


def test_signed_pdf_is_info_from_eligibility():
    items = collect_review_items(
        [rec(eligibility={"eligibility": "skip_signed_pdf", "reason_code": "signed_pdf"})]
    )
    assert items[0].problem_code == "signed_pdf"
    assert items[0].severity == "info"
    assert items[0].evidence["encryption"] is not None


def test_low_resolution_carries_clarity_evidence():
    items = collect_review_items(
        [rec(book_type="scan_pdf", tags_auto=["low_resolution", "scanned"],
             clarity={"verdict": "risk", "dpi_estimate": 98.7})]
    )
    assert items[0].problem_code == "low_resolution"
    assert items[0].evidence["clarity"]["dpi_estimate"] == 98.7


def test_items_are_deduplicated_per_record():
    items = collect_review_items(
        [rec(tags_auto=["low_resolution", "low_resolution"],
             errors=[{"code": "low_resolution"}])]
    )
    assert len(items) == 1


def test_sorting_is_blocking_first_then_path():
    items = collect_review_items(
        [
            rec(path="/b.pdf", file_name="b.pdf", tags_auto=["low_resolution"]),
            rec(path="/a.pdf", file_name="a.pdf", tags_auto=["classification_unknown"]),
            rec(path="/c.pdf", file_name="c.pdf", tags_auto=["low_resolution"]),
        ]
    )
    assert [i.severity for i in items] == ["blocking", "warning", "warning"]
    assert [i.path for i in items] == ["/a.pdf", "/b.pdf", "/c.pdf"]
    assert [i.item_id for i in items] == ["rv-0001", "rv-0002", "rv-0003"]


def test_severity_counts():
    items = collect_review_items(
        [rec(tags_auto=["classification_unknown"]), rec(tags_auto=["low_resolution"])]
    )
    assert severity_counts(items) == {"blocking": 1, "warning": 1, "info": 0}


def test_catalog_severities_are_valid():
    for code, (sev, reason, suggestion) in PROBLEM_CATALOG.items():
        assert sev in SEVERITY_ORDER, code
        assert reason and suggestion, code


def test_markdown_renders_all_items():
    items = collect_review_items(
        [
            rec(tags_auto=["classification_unknown"], book_type="unknown_pdf",
                classification_confidence=None),
            rec(path="/z.pdf", file_name="z.pdf", tags_auto=["low_resolution"]),
        ]
    )
    md = render_review_markdown(
        items,
        summary={"finished_at": "2026-09-09T08:00:00+08:00",
                 "counts": {"classified": 2, "pending_review": 2}},
        tool={"name": "ebkit", "version": "0.1.0", "component": "pdf_classifier"},
        run_id="run-x",
    )
    assert "# 分类复核清单" in md
    assert "rv-0001" in md and "rv-0002" in md
    assert "阻断 1" in md and "注意 1" in md
    assert "classification_unknown" in md
    assert "未执行 OCR" in md  # 必须声明未做的工作
    assert "/z.pdf" in md


def test_markdown_handles_empty_list():
    md = render_review_markdown(
        [],
        summary={"finished_at": "t", "counts": {"classified": 3, "pending_review": 0}},
        tool={"name": "ebkit", "version": "0.1.0"},
        run_id="run-y",
    )
    assert "无需复核" in md
