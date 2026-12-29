"""复核清单渲染（规格 6.8：JSON + 可读 Markdown 双份）。"""

from __future__ import annotations

from ..core.review import ReviewItem, severity_counts

SEVERITY_LABEL = {"blocking": "阻断", "warning": "注意", "info": "记录"}

TYPE_LABEL = {
    "scan_pdf": "扫描",
    "native_pdf": "原生",
    "mixed_pdf": "混合",
    "unknown_pdf": "未知",
}


def render_review_markdown(
    items: list[ReviewItem], *, summary: dict, tool: dict, run_id: str
) -> str:
    counts = severity_counts(items)
    lines: list[str] = [
        "# 分类复核清单",
        "",
        f"- 运行 ID：`{run_id}`",
        f"- 工具：{tool.get('name')} {tool.get('version')}（{tool.get('component', '-')}）",
        f"- 生成时间：{summary.get('finished_at')}",
        f"- 已分类：{summary.get('counts', {}).get('classified')} 本；"
        f"待复核：{summary.get('counts', {}).get('pending_review')} 本",
        f"- 复核项：阻断 {counts['blocking']} / 注意 {counts['warning']} / 记录 {counts['info']}",
        "",
        "> 本清单只覆盖形态分类阶段。未执行 OCR、未联网补全、未做全书页码扫描。",
        "",
    ]

    if not items:
        lines += ["## 无需复核", "", "所有资源均得到明确形态结论，且未发现风险信号。", ""]
        return "\n".join(lines)

    lines += ["## 概览", "", "| 项 | 级别 | 问题 | 文件 | 形态 | 置信度 |", "| --- | --- | --- | --- | --- | --- |"]
    for it in items:
        conf = "--" if it.classification_confidence is None else f"{it.classification_confidence:.1f}"
        lines.append(
            f"| `{it.item_id}` | {SEVERITY_LABEL[it.severity]} | `{it.problem_code}` | "
            f"{it.file_name} | {TYPE_LABEL.get(it.book_type, it.book_type)} | {conf} |"
        )
    lines.append("")

    lines += ["## 明细", ""]
    for it in items:
        lines += [
            f"### {it.item_id} · {SEVERITY_LABEL[it.severity]} · `{it.problem_code}`",
            "",
            f"- 文件：`{it.path}`",
            f"- 内容身份：`{it.resource_id or '未计算'}`",
            f"- 当前结论：{TYPE_LABEL.get(it.book_type, it.book_type)}"
            + (
                ""
                if it.classification_confidence is None
                else f"（置信度 {it.classification_confidence:.1f}）"
            ),
            f"- 原因：{it.reason}",
            f"- 建议：{it.suggestion}",
            "- 证据：",
        ]
        ev = it.evidence
        rule = ev.get("rule_id")
        if rule:
            lines.append(f"  - 触发规则：`{rule}`")
        if ev.get("kind_ratios"):
            ratios = ", ".join(f"{k}={v}" for k, v in sorted(ev["kind_ratios"].items()))
            lines.append(f"  - 页型占比：{ratios}（有效样本 {ev.get('effective_samples')}）")
        if ev.get("sampled_pages"):
            lines.append(f"  - 抽样页（前 8）：{ev['sampled_pages']}")
        if ev.get("text_layer_status"):
            lines.append(
                f"  - 文本层：`{ev['text_layer_status']}`，物理页数 {ev.get('page_count_local')}"
            )
        for key, label in (
            ("errors", "错误"),
            ("clarity", "清晰度"),
            ("outline", "内置导航"),
            ("encryption", "加密/签名"),
        ):
            if ev.get(key):
                lines.append(f"  - {label}：`{ev[key]}`")
        lines.append("")
    return "\n".join(lines)
