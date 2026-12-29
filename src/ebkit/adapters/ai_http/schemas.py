"""任务输出的 JSON Schema 与最小校验器（规格 4.3、M-05）。

为什么自带校验器：本项目的必需依赖只有 PyMuPDF（规格 13.1 锁定依赖），不为一次
结构化校验引入 `jsonschema`。这里实现 Draft 2020-12 的一个**受控子集**，恰好覆盖
本文件定义的 schema：`type`(含联合类型)、`properties`、`required`、
`additionalProperties:false`、`items`、`enum`、`minimum/maximum`、`minItems`、
`minLength`。遇到本子集不支持的关键字会显式报错，避免「静默不校验」。

所有 schema 共同约束（G-02）：
* 任何抽取字段都必须能追溯到证据 —— 结构上体现为 `evidence` 对象（页 + 原文引用）；
* 允许多候选（`candidates` 数组），禁止在证据不足时强行给单值（M-06）；
* 未知一律 `null`，不得用空串或 0 冒充（G-03）。
"""

from __future__ import annotations

from typing import Any

SCHEMA_VERSION = "1"

_SUPPORTED_KEYWORDS = {
    "type", "properties", "required", "additionalProperties", "items", "enum",
    "minimum", "maximum", "minItems", "minLength", "description", "title",
    "$schema", "$defs", "$ref", "nullable",
}


class SchemaViolation(ValueError):
    """输出不符合 schema。携带全部错误路径，便于重试提示与诊断。"""

    def __init__(self, errors: list[str]):
        super().__init__("; ".join(errors[:12]) or "schema 校验失败")
        self.errors = errors


# ---------------------------------------------------------------- 校验器

def _type_ok(value: Any, expected: str) -> bool:
    if expected == "null":
        return value is None
    if expected == "string":
        return isinstance(value, str)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "array":
        return isinstance(value, list)
    if expected == "object":
        return isinstance(value, dict)
    raise ValueError(f"不支持的 type：{expected}")


def _validate(value: Any, schema: dict, path: str, errors: list[str], root: dict) -> None:
    unsupported = set(schema) - _SUPPORTED_KEYWORDS
    if unsupported:
        raise ValueError(f"schema 使用了本校验器不支持的关键字：{sorted(unsupported)}")

    if "$ref" in schema:
        ref = schema["$ref"]
        if not ref.startswith("#/$defs/"):
            raise ValueError(f"只支持 #/$defs/ 引用，收到 {ref}")
        target = (root.get("$defs") or {}).get(ref.split("/")[-1])
        if target is None:
            raise ValueError(f"未定义的 $defs：{ref}")
        _validate(value, target, path, errors, root)
        return

    types = schema.get("type")
    if types is not None:
        allowed = [types] if isinstance(types, str) else list(types)
        if not any(_type_ok(value, t) for t in allowed):
            errors.append(f"{path}: 期望类型 {allowed}，实际 {type(value).__name__}")
            return

    if "enum" in schema and value is not None:
        if value not in schema["enum"]:
            errors.append(f"{path}: 值 {value!r} 不在枚举 {schema['enum']} 内")

    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            errors.append(f"{path}: 字符串长度 < {schema['minLength']}")

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            errors.append(f"{path}: {value} < minimum {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            errors.append(f"{path}: {value} > maximum {schema['maximum']}")

    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            errors.append(f"{path}: 数组元素数 < {schema['minItems']}")
        item_schema = schema.get("items")
        if item_schema:
            for i, item in enumerate(value):
                _validate(item, item_schema, f"{path}[{i}]", errors, root)

    if isinstance(value, dict):
        props = schema.get("properties") or {}
        for key in schema.get("required") or []:
            if key not in value:
                errors.append(f"{path}.{key}: 缺少必填字段")
        if schema.get("additionalProperties") is False:
            extra = set(value) - set(props)
            if extra:
                errors.append(f"{path}: 存在未声明字段 {sorted(extra)}")
        for key, sub in props.items():
            if key in value:
                _validate(value[key], sub, f"{path}.{key}", errors, root)


def validate_json(data: Any, schema: dict) -> None:
    """校验失败抛 `SchemaViolation`（含全部错误路径）。"""
    errors: list[str] = []
    _validate(data, schema, "$", errors, schema)
    if errors:
        raise SchemaViolation(errors)


# ---------------------------------------------------------------- 公共片段

_EVIDENCE = {
    "type": "object",
    "description": "证据引用：无法给出证据的字段一律不得填写（G-02）",
    "properties": {
        "page": {"type": ["integer", "null"], "minimum": 1, "description": "1-based 物理页"},
        "quote": {
            "type": ["string", "null"],
            "description": "支撑该值的原文片段，必须逐字取自该页，不得改写",
        },
    },
    "required": ["page", "quote"],
    "additionalProperties": False,
}


def _field(value_type: list[str], extra: dict | None = None) -> dict:
    """带证据与置信度的单值字段。"""
    props = {
        "value": {"type": value_type},
        "evidence": _EVIDENCE,
        "confidence": {"type": ["number", "null"], "minimum": 0, "maximum": 100},
    }
    if extra:
        props.update(extra)
    return {
        "type": ["object", "null"],
        "properties": props,
        "required": ["value", "evidence"],
        "additionalProperties": False,
    }


# ---------------------------------------------------------------- 各任务 schema

OCR_PAGE_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "page": {"type": ["integer", "null"], "minimum": 1},
        "text": {"type": "string", "description": "整页文字，保留换行与阅读顺序"},
        "lines": {"type": ["array", "null"], "items": {"type": "string"}},
        "script": {
            "type": ["string", "null"],
            "enum": ["han_simplified", "han_traditional", "latin", "mixed", "other", None],
        },
        "orientation_degrees": {"type": ["integer", "null"], "enum": [0, 90, 180, 270, None]},
        "is_blank": {"type": ["boolean", "null"]},
        "unreadable_regions": {"type": ["array", "null"], "items": {"type": "string"}},
        "self_score": {"type": ["number", "null"], "minimum": 0, "maximum": 100},
    },
    "required": ["text"],
    "additionalProperties": False,
}

PAGE_CLASSIFY_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "pages": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "properties": {
                    "page": {"type": "integer", "minimum": 1},
                    "role": {
                        "type": "string",
                        "enum": [
                            "cover", "title_page", "copyright", "cip", "toc",
                            "body", "back_cover", "blank", "unknown",
                        ],
                    },
                    "confidence": {"type": ["number", "null"], "minimum": 0, "maximum": 100},
                    "signals": {"type": ["array", "null"], "items": {"type": "string"}},
                },
                "required": ["page", "role"],
                "additionalProperties": False,
            },
        },
        "self_score": {"type": ["number", "null"], "minimum": 0, "maximum": 100},
    },
    "required": ["pages"],
    "additionalProperties": False,
}

COPYRIGHT_FIELDS_SCHEMA: dict = {
    "type": "object",
    "$defs": {
        "identifier": {
            "type": "object",
            "properties": {
                "raw": {"type": "string", "minLength": 1},
                "kind": {"type": "string", "enum": ["isbn10", "isbn13", "cip", "other"]},
                "role": {
                    "type": "string",
                    "enum": [
                        "current_edition", "original_edition", "hardcover", "paperback",
                        "ebook", "set", "volume", "unknown",
                    ],
                },
                "role_signal": {
                    "type": ["string", "null"],
                    "description": "判定该角色所依据的页面文字，如「原书号」「全套」",
                },
                "evidence": _EVIDENCE,
            },
            "required": ["raw", "kind", "role", "evidence"],
            "additionalProperties": False,
        },
        "contributor": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "minLength": 1},
                "name_raw": {"type": ["string", "null"]},
                "role": {
                    "type": "string",
                    "enum": [
                        "author", "editor", "translator", "corporate",
                        "illustrator", "unknown",
                    ],
                },
                "evidence": _EVIDENCE,
            },
            "required": ["name", "role", "evidence"],
            "additionalProperties": False,
        },
        "money": {
            "type": "object",
            "properties": {
                "amount": {"type": ["string", "null"], "description": "十进制字符串，禁用浮点"},
                "currency": {"type": ["string", "null"], "description": "ISO 4217，未知为 null"},
                "raw": {"type": ["string", "null"]},
                "scope": {
                    "type": ["string", "null"],
                    "enum": ["single_volume", "set", "range", "unknown", None],
                },
                "kind": {
                    "type": ["string", "null"],
                    "enum": ["list_price", "original_price", "unknown", None],
                    "description": "只有语义明确为「定价」时才可用于定价字段（6.5）",
                },
                "evidence": _EVIDENCE,
            },
            "required": ["amount", "evidence"],
            "additionalProperties": False,
        },
    },
    "properties": {
        "book_name": _field(["string", "null"]),
        "subtitle": _field(["string", "null"]),
        "original_title": _field(["string", "null"]),
        "publisher": _field(["string", "null"]),
        "publish_date": _field(
            ["string", "null"],
            {
                "precision": {
                    "type": ["string", "null"],
                    "enum": ["year", "month", "day", None],
                    "description": "仅有年份时 precision=year，禁止补成 1 月 1 日（5.1）",
                },
                "raw": {"type": ["string", "null"]},
            },
        ),
        "edition": _field(["string", "null"]),
        "printing": _field(["string", "null"]),
        "printing_date": _field(["string", "null"]),
        "series": _field(["string", "null"]),
        "volume_title": _field(["string", "null"]),
        "volume_number": _field(["string", "null"]),
        "binding": _field(["string", "null"]),
        "languages": {"type": ["array", "null"], "items": {"type": "string"}},
        "original_language": _field(["string", "null"]),
        "cip_raw": _field(["string", "null"]),
        "cip_number": _field(["string", "null"]),
        "clc_codes": {"type": ["array", "null"], "items": {"type": "string"}},
        "contributors": {"type": ["array", "null"], "items": {"$ref": "#/$defs/contributor"}},
        "identifiers": {"type": ["array", "null"], "items": {"$ref": "#/$defs/identifier"}},
        "prices": {"type": ["array", "null"], "items": {"$ref": "#/$defs/money"}},
        "unresolved": {
            "type": ["array", "null"],
            "items": {"type": "string"},
            "description": "证据不足、未给结论的字段名清单（宁可留空，不许猜）",
        },
        "notes": {"type": ["string", "null"]},
        "self_score": {"type": ["number", "null"], "minimum": 0, "maximum": 100},
    },
    "required": ["identifiers", "contributors"],
    "additionalProperties": False,
}

TASK_SCHEMAS: dict[str, dict] = {
    "ocr_page": OCR_PAGE_SCHEMA,
    "page_classify": PAGE_CLASSIFY_SCHEMA,
    "copyright_fields": COPYRIGHT_FIELDS_SCHEMA,
}


def schema_for(task: str) -> dict:
    if task not in TASK_SCHEMAS:
        raise KeyError(f"任务 {task!r} 尚未定义输出 schema，可用：{sorted(TASK_SCHEMAS)}")
    return TASK_SCHEMAS[task]
