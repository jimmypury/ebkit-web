"""ebkit —— 电子书元数据与扫描 PDF 书签工具的共享实现包。

版本与规格对应关系见 docs/specs/ebook_tools_dev_spec_v1.0.md 第 0 章。
"""

from __future__ import annotations

__version__ = "0.1.0"

#: 导出数据结构版本（需求 5.1 / 规格 6.x）
SCHEMA_VERSION = "1.0"

#: 内容身份序列化格式版本（规格 ALG-05，IDSPEC）
IDSPEC_VERSION = "1"

#: 评分规则版本（规格 9.1；改动任何评分公式必须递增）
SCORING_VERSION = "1"

#: 已实现能力清单（规格 19.3：未完成能力必须显式标注）
CAPABILITIES: dict[str, str] = {
    "pdf_shape_classification": "implemented",  # ALG-06
    "text_layer_detection": "implemented",  # ALG-06
    "builtin_outline_probe": "implemented",  # S5 子集（导航存在性与目标有效性）
    "bookmark_eligibility": "implemented",  # 需求 7.1 预检矩阵
    "epub_extract": "not_implemented",
    "txt_extract": "not_implemented",
    "image_bundle_discovery": "not_implemented",
    "content_identity_hash": "implemented",  # ALG-05（单文件部分）
    "sqlite_catalog": "implemented",
    "ocr_metadata": "implemented",  # 可选 AI OCR
    "metadata_export": "implemented",
    "network_bib_enrich": "not_implemented",
    "toc_parse": "implemented",  # Web 转换，支持标题互证的印刷目录
    "page_mapping": "partial",  # 支持常量偏移，未覆盖所有分段编号
    "bookmark_write": "implemented",
    "image_zip_import": "implemented",
    "epub_export": "implemented",
    "web_conversion": "implemented",  # 需安装 web 可选依赖
}
