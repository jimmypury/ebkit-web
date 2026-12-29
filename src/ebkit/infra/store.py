"""SQLite 元数据库（规格第 3 章的元数据子集）。

设计目标只有一个：**以文件内容的 SHA-256 为主键沉淀书目元数据**，便于后续
数据整理与导入外部图书管理系统。

因此遵循三条：
* `resources.resource_id = "file:sha256:<hex>"` 是唯一主键，重复运行只更新不新增（G-04）；
* 同一内容出现在多个路径 → `resource_locations` 一对多，改名/移动不产生新记录（4.4）；
* 每个采纳字段都带来源、证据与置信度（`field_provenance`），人工锁定的字段自动流程不覆盖
  （ARCH-04、ARCH-05）。
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

SCHEMA_VERSION = 1

DDL = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS schema_meta (
  id              INTEGER PRIMARY KEY CHECK (id = 1),
  schema_version  INTEGER NOT NULL,
  idspec_version  TEXT NOT NULL,
  tool_version    TEXT NOT NULL,
  created_at      TEXT NOT NULL,
  updated_at      TEXT NOT NULL
);

-- 一份内容一条记录（主键即 sha256 身份）
CREATE TABLE IF NOT EXISTS resources (
  resource_id      TEXT PRIMARY KEY,
  sha256           TEXT NOT NULL UNIQUE,
  file_size        INTEGER,
  page_count       INTEGER,
  book_type        TEXT,
  text_layer_status TEXT,
  isbn             TEXT,
  isbn10           TEXT,
  isbn_status      TEXT NOT NULL,
  isbn_reason      TEXT,
  cip_number       TEXT,
  review_status    TEXT NOT NULL,
  tags_auto        TEXT,
  record_version   INTEGER NOT NULL DEFAULT 1,
  first_seen_at    TEXT NOT NULL,
  updated_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_resources_isbn ON resources(isbn);
CREATE INDEX IF NOT EXISTS idx_resources_review ON resources(review_status);

-- 同一内容的多个位置；canonical_path 唯一，改名不产生新资源
CREATE TABLE IF NOT EXISTS resource_locations (
  location_id     INTEGER PRIMARY KEY AUTOINCREMENT,
  resource_id     TEXT NOT NULL REFERENCES resources(resource_id) ON DELETE CASCADE,
  canonical_path  TEXT NOT NULL UNIQUE,
  file_name       TEXT NOT NULL,
  available       INTEGER NOT NULL DEFAULT 1,
  fast_size       INTEGER,
  fast_mtime_ns   INTEGER,
  first_seen_at   TEXT NOT NULL,
  last_seen_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_loc_res ON resource_locations(resource_id);

-- 采纳后的书目字段（供导出/导入外部系统）
CREATE TABLE IF NOT EXISTS books (
  resource_id            TEXT PRIMARY KEY REFERENCES resources(resource_id) ON DELETE CASCADE,
  book_name              TEXT,
  subtitle               TEXT,
  original_title         TEXT,
  publisher              TEXT,
  publish_date           TEXT,
  publish_date_precision TEXT,
  edition                TEXT,
  printing               TEXT,
  printing_date          TEXT,
  series                 TEXT,
  volume_title           TEXT,
  volume_number          TEXT,
  binding                TEXT,
  original_language      TEXT,
  cip_raw                TEXT,
  author_display         TEXT,
  updated_at             TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS contributors (
  resource_id TEXT NOT NULL REFERENCES resources(resource_id) ON DELETE CASCADE,
  order_no    INTEGER NOT NULL,
  name        TEXT NOT NULL,
  name_raw    TEXT,
  role        TEXT NOT NULL,
  page        INTEGER,
  PRIMARY KEY (resource_id, order_no)
);

CREATE TABLE IF NOT EXISTS identifiers (
  resource_id   TEXT NOT NULL REFERENCES resources(resource_id) ON DELETE CASCADE,
  kind          TEXT NOT NULL,
  normalized    TEXT NOT NULL,
  raw           TEXT,
  role          TEXT NOT NULL,
  role_source   TEXT,
  valid         INTEGER,
  confidence    REAL,
  from_ocr_layer INTEGER,
  evidence_page INTEGER,
  evidence_tier TEXT,
  source        TEXT,
  PRIMARY KEY (resource_id, kind, normalized, role)
);
CREATE INDEX IF NOT EXISTS idx_ident_norm ON identifiers(normalized);

CREATE TABLE IF NOT EXISTS subject_class (
  resource_id TEXT NOT NULL REFERENCES resources(resource_id) ON DELETE CASCADE,
  scheme      TEXT NOT NULL,
  code        TEXT NOT NULL,
  PRIMARY KEY (resource_id, scheme, code)
);

-- 字段级来源与证据；locked_by_human=1 的字段自动流程不得覆盖（ARCH-05）
CREATE TABLE IF NOT EXISTS field_provenance (
  resource_id     TEXT NOT NULL REFERENCES resources(resource_id) ON DELETE CASCADE,
  field           TEXT NOT NULL,
  value_json      TEXT,
  source          TEXT,
  provider        TEXT,
  confidence      REAL,
  evidence_page   INTEGER,
  evidence_quote  TEXT,
  evidence_tier   TEXT,
  rule_id         TEXT,
  conflict        INTEGER NOT NULL DEFAULT 0,
  locked_by_human INTEGER NOT NULL DEFAULT 0,
  reason          TEXT,
  candidates_json TEXT,
  updated_at      TEXT NOT NULL,
  PRIMARY KEY (resource_id, field)
);

-- OCR 层与模型读数的分歧（人工复核用）
CREATE TABLE IF NOT EXISTS ocr_conflicts (
  conflict_id      INTEGER PRIMARY KEY AUTOINCREMENT,
  resource_id      TEXT NOT NULL REFERENCES resources(resource_id) ON DELETE CASCADE,
  page             INTEGER,
  model_value      TEXT,
  ocr_layer_value  TEXT,
  digit_diff       INTEGER,
  model_checksum_ok INTEGER,
  ocr_checksum_ok  INTEGER,
  decision         TEXT,
  created_at       TEXT NOT NULL
);

-- 被拒证据（防幻觉留痕）
CREATE TABLE IF NOT EXISTS rejected_evidence (
  reject_id   INTEGER PRIMARY KEY AUTOINCREMENT,
  resource_id TEXT NOT NULL REFERENCES resources(resource_id) ON DELETE CASCADE,
  field       TEXT,
  value_text  TEXT,
  reason      TEXT,
  page        INTEGER,
  source      TEXT,
  created_at  TEXT NOT NULL
);

-- 每次抽取的运行痕迹与用量（增量复用与成本核对）
CREATE TABLE IF NOT EXISTS extraction_runs (
  run_id          TEXT NOT NULL,
  resource_id     TEXT NOT NULL REFERENCES resources(resource_id) ON DELETE CASCADE,
  started_at      TEXT NOT NULL,
  ai_provider     TEXT,
  ai_model        TEXT,
  prompt_version  TEXT,
  schema_version  TEXT,
  structured_mode TEXT,
  ai_calls        INTEGER NOT NULL DEFAULT 0,
  input_tokens    INTEGER,
  output_tokens   INTEGER,
  total_tokens    INTEGER,
  ai_pages        TEXT,
  ocr_pages       TEXT,
  timings_json    TEXT,
  errors_json     TEXT,
  PRIMARY KEY (run_id, resource_id)
);
CREATE INDEX IF NOT EXISTS idx_runs_res ON extraction_runs(resource_id);

-- 两次运行给出不同非空值时的冲突留痕（不静默择一）
CREATE TABLE IF NOT EXISTS value_conflicts (
  conflict_id INTEGER PRIMARY KEY AUTOINCREMENT,
  resource_id TEXT NOT NULL REFERENCES resources(resource_id) ON DELETE CASCADE,
  field       TEXT NOT NULL,
  old_value   TEXT,
  new_value   TEXT,
  run_id      TEXT,
  used_ai     INTEGER,
  created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_vconf_res ON value_conflicts(resource_id);

-- 阶段完成状态：内容与配置未变则可跳过（10.4 增量）
CREATE TABLE IF NOT EXISTS stage_results (
  resource_id   TEXT NOT NULL REFERENCES resources(resource_id) ON DELETE CASCADE,
  stage         TEXT NOT NULL,
  source_hash   TEXT NOT NULL,
  config_digest TEXT NOT NULL,
  state         TEXT NOT NULL,
  completed_at  TEXT NOT NULL,
  PRIMARY KEY (resource_id, stage, source_hash, config_digest)
);

-- 每个资源仅保留最后一次成功且与现有记录版本匹配的抽取结果。
CREATE TABLE IF NOT EXISTS metadata_cache (
  resource_id TEXT PRIMARY KEY REFERENCES resources(resource_id) ON DELETE CASCADE,
  record_version INTEGER NOT NULL,
  config_digest TEXT NOT NULL,
  result_json TEXT NOT NULL
);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _j(value: Any) -> str | None:
    if value in (None, [], {}):
        return None
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


@dataclass
class UpsertResult:
    resource_id: str
    created: bool
    record_version: int
    location_added: bool


class MetadataStore:
    """以 resource_id(sha256) 为主键的元数据库。"""

    def __init__(self, path: str | Path, *, tool_version: str = "0.1.0", read_only: bool = False):
        self.path = Path(path)
        if read_only:
            self.conn = sqlite3.connect(self.path.resolve().as_uri() + '?mode=ro', uri=True)
            self.conn.row_factory = sqlite3.Row
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path))
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA busy_timeout=15000")
        self.conn.executescript(DDL)
        self.conn.execute(
            """INSERT INTO schema_meta(id, schema_version, idspec_version, tool_version,
                                      created_at, updated_at)
               VALUES (1, ?, '1', ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET schema_version=excluded.schema_version,
                                             tool_version=excluded.tool_version,
                                             updated_at=excluded.updated_at""",
            (SCHEMA_VERSION, tool_version, now_iso(), now_iso()),
        )
        self.conn.commit()

    # ------------------------------------------------------------------ 事务
    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        try:
            yield self.conn
            self.conn.commit()
        except BaseException:
            self.conn.rollback()
            raise

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "MetadataStore":
        return self

    def __exit__(self, *exc: Any) -> bool:
        self.close()
        return False

    # ------------------------------------------------------------------ 写入
    def cached_metadata(self, resource_id: str, sha: str, config_digest: str) -> dict | None:
        row = self.conn.execute(
            """SELECT c.result_json FROM metadata_cache c
               JOIN resources r USING(resource_id, record_version)
               JOIN stage_results s USING(resource_id, config_digest)
               WHERE c.resource_id=? AND r.sha256=? AND s.stage='metadata'
                 AND s.source_hash=? AND s.config_digest=? AND s.state='done'""",
            (resource_id, sha, sha, config_digest),
        ).fetchone()
        if row is None:
            return None
        return json.loads(row[0])

    def _save_location(self, rec: dict, canonical_path: str, ts: str) -> None:
        fs = rec.get('fast_stat') or {}
        self.conn.execute(
            """INSERT INTO resource_locations(resource_id, canonical_path, file_name,
                    available, fast_size, fast_mtime_ns, first_seen_at, last_seen_at)
               VALUES (?,?,?,1,?,?,?,?)
               ON CONFLICT(canonical_path) DO UPDATE SET
                    resource_id=excluded.resource_id, file_name=excluded.file_name,
                    available=1, fast_size=excluded.fast_size,
                    fast_mtime_ns=excluded.fast_mtime_ns, last_seen_at=excluded.last_seen_at""",
            (rec['resource_id'], canonical_path, rec.get('file_name', ''), fs.get('size'),
             fs.get('mtime_ns'), ts, ts),
        )

    def record_location(self, rec: dict, canonical_path: str) -> None:
        with self.tx():
            self._save_location(rec, canonical_path, now_iso())

    def upsert_record(self, rec: dict, *, run_id: str, canonical_path: str,
                      config_digest: str | None = None) -> UpsertResult:
        """把一条 `MetadataRecord.to_json()` 落库（**合并语义，不是覆盖**）。

        没有 sha256 的记录不写入（不制造伪身份，需求 4.4）——直接抛错由调用方记录。

        为什么必须合并而不是覆盖（实测踩到）：先用 AI 抽出了 ISBN 与作者，随后一次
        `--no-ai` 的重跑把它们全部清空了。一次「没去看」的运行不应抹掉上一次
        「看到了」的结果。因此：
        * 标量字段：新值为空时保留旧值（COALESCE 语义）；
        * 子表（作者/标识符/分类号）：新列表为空时不动旧数据；
        * `isbn_status`：不允许从 `resolved` 被一次未启用 AI 的运行降级；
        * 真正的值冲突（两次都非空且不同）记入 `value_conflicts` 供复核，不静默择一。
        """
        rid = rec.get("resource_id")
        sha = rec.get("sha256")
        if not rid or not sha:
            raise ValueError(
                f"记录缺少内容身份，拒绝入库（path={rec.get('path')}）；"
                f"请勿使用 --no-hash 配合 --db"
            )
        ts = now_iso()
        fields = rec.get("fields") or {}
        with self.tx() as con:
            row = con.execute(
                "SELECT * FROM resources WHERE resource_id=?", (rid,)
            ).fetchone()
            created = row is None
            version = 1 if created else int(row["record_version"]) + 1
            first_seen = ts if created else row["first_seen_at"]
            old = dict(row) if row else {}
            if row is not None and rec.get('errors'):
                # 重试失败只登记位置与本次错误，不能以不完整数据覆盖书目和复核证据。
                added = con.execute('SELECT 1 FROM resource_locations WHERE canonical_path=?',
                                    (canonical_path,)).fetchone() is None
                self._save_location(rec, canonical_path, ts)
                self._record_run(rec, run_id, ts)
                con.execute("DELETE FROM stage_results WHERE resource_id=? AND stage='metadata' "
                            "AND config_digest=?", (rid, config_digest))
                con.execute('DELETE FROM metadata_cache WHERE resource_id=? AND config_digest=?',
                            (rid, config_digest))
                return UpsertResult(rid, False, old['record_version'], added)

            locked_fields = {r[0] for r in con.execute(
                'SELECT field FROM field_provenance WHERE resource_id=? AND locked_by_human=1',
                (rid,),
            )}
            if 'isbn' in locked_fields or 'isbn10' in locked_fields:
                locked_fields.update(('isbn', 'isbn10'))
            if 'publish_date' in locked_fields:
                locked_fields.add('publish_date_precision')
            if 'contributors' in locked_fields:
                locked_fields.add('author_display')
            used_ai = bool(rec.get("ai_pages")) or "ai_used" in (rec.get("tags_auto") or [])

            def keep(field_name: str, new_value):
                """新值为空则保留旧值；两者非空且不同则记冲突并保留旧值。"""
                if field_name in locked_fields or new_value in (None, "", []):
                    return old.get(field_name)
                old_value = old.get(field_name)
                if old_value not in (None, "", []) and str(old_value) != str(new_value):
                    con.execute(
                        """INSERT INTO value_conflicts(resource_id, field, old_value,
                                new_value, run_id, used_ai, created_at)
                           VALUES (?,?,?,?,?,?,?)""",
                        (rid, field_name, str(old_value), str(new_value), run_id,
                         int(used_ai), ts),
                    )
                    # 新值来自更充分的一次运行（用了 AI）才采纳，否则保留旧值待复核
                    return new_value if used_ai else old_value
                return new_value

            new_status = rec.get("isbn_status", "identifier_unresolved")
            isbn_reason = rec.get('isbn_reason') or old.get('isbn_reason')
            if (
                'isbn' in locked_fields
                or (old.get('isbn_status') == 'resolved' and new_status != 'resolved')
            ):
                new_status = old['isbn_status']
                isbn_reason = old['isbn_reason']

            con.execute(
                """INSERT INTO resources(resource_id, sha256, file_size, page_count,
                        book_type, text_layer_status, isbn, isbn10, isbn_status, isbn_reason,
                        cip_number, review_status, tags_auto, record_version,
                        first_seen_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(resource_id) DO UPDATE SET
                        file_size=excluded.file_size,
                        page_count=excluded.page_count,
                        isbn=excluded.isbn, isbn10=excluded.isbn10,
                        isbn_status=excluded.isbn_status, isbn_reason=excluded.isbn_reason,
                        cip_number=excluded.cip_number,
                        review_status=excluded.review_status,
                        tags_auto=excluded.tags_auto,
                        record_version=excluded.record_version,
                        updated_at=excluded.updated_at""",
                (
                    rid, sha, rec.get("file_size") or old.get("file_size"),
                    rec.get("page_count") or old.get("page_count"),
                    rec.get("book_type") or old.get("book_type"),
                    rec.get("text_layer_status") or old.get("text_layer_status"),
                    keep("isbn", rec.get("isbn")), keep("isbn10", rec.get("isbn10")),
                    new_status,
                    isbn_reason,
                    keep(
                        "cip_number",
                        (rec.get("cip") or [{}])[0].get("normalized")
                        if rec.get("cip") else None,
                    ),
                    rec.get("review_status", "not_needed"),
                    _j(rec.get("tags_auto")), version, first_seen, ts,
                ),
            )

            loc_before = con.execute(
                "SELECT COUNT(*) c FROM resource_locations WHERE canonical_path=?",
                (canonical_path,),
            ).fetchone()["c"]
            self._save_location(rec, canonical_path, ts)

            # ---- books：只覆盖本次真的抽到的字段，不把已有值清空
            contributors = fields.get("contributors") or []
            if 'contributors' in locked_fields:
                contributors = []
            author_display = " / ".join(
                c["name"] for c in contributors
                if isinstance(c, dict) and c.get("role") in ("author", "corporate")
            ) or None
            book_cols = {
                "book_name": fields.get("book_name"),
                "subtitle": fields.get("subtitle"),
                "original_title": fields.get("original_title"),
                "publisher": fields.get("publisher"),
                "publish_date": fields.get("publish_date"),
                "publish_date_precision": fields.get("publish_date_precision"),
                "edition": fields.get("edition"),
                "printing": fields.get("printing"),
                "printing_date": fields.get("printing_date"),
                "series": fields.get("series"),
                "volume_title": fields.get("volume_title"),
                "volume_number": fields.get("volume_number"),
                "binding": fields.get("binding"),
                "original_language": fields.get("original_language"),
                "cip_raw": fields.get("cip_raw"),
                "author_display": author_display,
            }
            con.execute(
                "INSERT INTO books(resource_id, updated_at) VALUES (?,?) "
                "ON CONFLICT(resource_id) DO UPDATE SET updated_at=excluded.updated_at",
                (rid, ts),
            )
            for col, val in book_cols.items():
                if col not in locked_fields and val not in (None, "", []):
                    con.execute(
                        f"UPDATE books SET {col}=? WHERE resource_id=?", (str(val), rid)
                    )

            if contributors:  # 空列表不覆盖：本次没抽到不等于之前抽错了
                con.execute("DELETE FROM contributors WHERE resource_id=?", (rid,))
            for i, c in enumerate(contributors, start=1):
                if isinstance(c, dict) and c.get("name"):
                    con.execute(
                        "INSERT INTO contributors(resource_id, order_no, name, name_raw, "
                        "role, page) VALUES (?,?,?,?,?,?)",
                        (rid, i, c["name"], c.get("name_raw"),
                         c.get("role", "unknown"), c.get("page")),
                    )

            # 标识符累加而非替换：主键含 role，本地抽到的 role=unknown 与
            # AI 回验后的 role=current_edition 是两条互补证据，都保留下来更有价值
            # （每行都记了 source / evidence_tier / confidence，人可以分辨）。
            seen: set[tuple] = set()
            for ident in rec.get("identifiers") or []:
                norm = ident.get("normalized")
                if not norm:
                    continue
                key = (ident.get("kind", "unknown"), norm,
                       ident.get("role") or ident.get("role_model") or "unknown")
                if key in seen:
                    continue
                seen.add(key)
                con.execute(
                    """INSERT OR REPLACE INTO identifiers(resource_id, kind, normalized, raw, role,
                            role_source, valid, confidence, from_ocr_layer,
                            evidence_page, evidence_tier, source)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (rid, key[0], norm, ident.get("raw"), key[2],
                     ident.get("role_source"),
                     None if ident.get("valid") is None else int(bool(ident.get("valid"))),
                     ident.get("confidence"),
                     None if ident.get("from_ocr_layer") is None
                     else int(bool(ident.get("from_ocr_layer"))),
                     ident.get("page"), ident.get("evidence_tier"), ident.get("source")),
                )

            if rec.get("clc_codes"):
                con.execute("DELETE FROM subject_class WHERE resource_id=?", (rid,))
            for code in rec.get("clc_codes") or []:
                con.execute(
                    "INSERT OR IGNORE INTO subject_class(resource_id, scheme, code) "
                    "VALUES (?,'clc',?)", (rid, code),
                )

            # ---- field_provenance：人工锁定的字段不被自动结果覆盖（ARCH-05）
            for name, prov in (rec.get("provenance") or {}).items():
                if name in locked_fields:
                    continue
                adopted = prov.get("adopted") or {}
                ev = adopted.get("evidence") or {}
                if prov.get("value") in (None, "", []):
                    exists = con.execute(
                        "SELECT value_json FROM field_provenance "
                        "WHERE resource_id=? AND field=?", (rid, name),
                    ).fetchone()
                    if exists and exists["value_json"] is not None:
                        continue  # 已有非空值，本次没抽到就不动它
                con.execute(
                    """INSERT INTO field_provenance(resource_id, field, value_json, source,
                            provider, confidence, evidence_page, evidence_quote,
                            evidence_tier, rule_id, conflict, locked_by_human, reason,
                            candidates_json, updated_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,0,?,?,?)
                       ON CONFLICT(resource_id, field) DO UPDATE SET
                            value_json=excluded.value_json, source=excluded.source,
                            provider=excluded.provider, confidence=excluded.confidence,
                            evidence_page=excluded.evidence_page,
                            evidence_quote=excluded.evidence_quote,
                            evidence_tier=excluded.evidence_tier,
                            rule_id=excluded.rule_id, conflict=excluded.conflict,
                            reason=excluded.reason,
                            candidates_json=excluded.candidates_json,
                            updated_at=excluded.updated_at""",
                    (rid, name, _j(prov.get("value")), adopted.get("source"),
                     adopted.get("provider"), adopted.get("confidence"),
                     ev.get("page"), ev.get("quote"),
                     "exact" if ev.get("verified") else None,
                     adopted.get("rule_id"), int(bool(prov.get("conflict"))),
                     prov.get("reason"), _j(prov.get("candidates")), ts),
                )

            con.execute("DELETE FROM ocr_conflicts WHERE resource_id=?", (rid,))
            for c in rec.get("ocr_conflicts") or []:
                con.execute(
                    """INSERT INTO ocr_conflicts(resource_id, page, model_value,
                            ocr_layer_value, digit_diff, model_checksum_ok,
                            ocr_checksum_ok, decision, created_at)
                       VALUES (?,?,?,?,?,?,?,?,?)""",
                    (rid, c.get("page"), c.get("model_value"), c.get("ocr_layer_value"),
                     c.get("digit_diff"), int(bool(c.get("model_checksum_ok"))),
                     int(bool(c.get("ocr_checksum_ok"))), c.get("decision"), ts),
                )

            con.execute("DELETE FROM rejected_evidence WHERE resource_id=?", (rid,))
            for x in rec.get("rejected_evidence") or []:
                con.execute(
                    """INSERT INTO rejected_evidence(resource_id, field, value_text,
                            reason, page, source, created_at) VALUES (?,?,?,?,?,?,?)""",
                    (rid, x.get("field"), str(x.get("value") or x.get("raw") or "")[:200],
                     x.get("reason") or x.get("rejected_reason"), x.get("page"),
                     x.get("source"), ts),
                )

            self._record_run(rec, run_id, ts)

            # 书目、抽取结果和完成标志在同一事务提交。失败的任务留给下次重试。
            con.execute("DELETE FROM stage_results WHERE resource_id=? AND stage='metadata'", (rid,))
            con.execute('DELETE FROM metadata_cache WHERE resource_id=?', (rid,))
            if config_digest and not rec.get('errors') and 'page_texts' not in rec:
                con.execute('INSERT INTO metadata_cache VALUES (?,?,?,?)',
                            (rid, version, config_digest, _j(rec)))
                con.execute("""INSERT INTO stage_results(resource_id, stage, source_hash,
                            config_digest, state, completed_at) VALUES (?,'metadata',?,?,'done',?)""",
                            (rid, sha, config_digest, ts))

        return UpsertResult(rid, created, version, loc_before == 0)

    def _record_run(self, rec: dict, run_id: str, ts: str) -> None:
        ai = rec.get('ai') or {}
        cf = ai.get('copyright_fields') or {}
        usage = ai.get('usage_total') or {}
        self.conn.execute(
            """INSERT INTO extraction_runs(run_id, resource_id, started_at, ai_provider,
                    ai_model, prompt_version, schema_version, structured_mode, ai_calls,
                    input_tokens, output_tokens, total_tokens, ai_pages, ocr_pages,
                    timings_json, errors_json)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(run_id, resource_id) DO UPDATE SET
                    total_tokens=excluded.total_tokens, errors_json=excluded.errors_json""",
            (run_id, rec['resource_id'], ts, cf.get('provider'), cf.get('model'),
             cf.get('prompt_version'), cf.get('schema_version'), cf.get('structured_mode'),
             (ai.get('budget') or {}).get('calls_used', 0),
             usage.get('input_tokens'), usage.get('output_tokens'), usage.get('total_tokens'),
             _j(rec.get('ai_pages')), _j(rec.get('ocr_pages')), _j(rec.get('timings_ms')),
             _j(rec.get('errors'))),
        )

    # ------------------------------------------------------------------ 查询
    def counts(self) -> dict[str, int]:
        q = lambda sql: self.conn.execute(sql).fetchone()[0]  # noqa: E731
        return {
            "resources": q("SELECT COUNT(*) FROM resources"),
            "locations": q("SELECT COUNT(*) FROM resource_locations"),
            "with_isbn": q("SELECT COUNT(*) FROM resources WHERE isbn IS NOT NULL"),
            "pending_review": q(
                "SELECT COUNT(*) FROM resources WHERE review_status='pending'"),
            "identifiers": q("SELECT COUNT(*) FROM identifiers"),
            "contributors": q("SELECT COUNT(*) FROM contributors"),
            "provenance_fields": q("SELECT COUNT(*) FROM field_provenance"),
            "ocr_conflicts": q("SELECT COUNT(*) FROM ocr_conflicts"),
            "runs": q("SELECT COUNT(*) FROM extraction_runs"),
            "value_conflicts": q("SELECT COUNT(*) FROM value_conflicts"),
            "total_tokens": q(
                "SELECT COALESCE(SUM(total_tokens),0) FROM extraction_runs"),
        }

    def has_completed(self, resource_id: str, stage: str, source_hash: str,
                      config_digest: str) -> bool:
        row = self.conn.execute(
            """SELECT 1 FROM stage_results WHERE resource_id=? AND stage=?
               AND source_hash=? AND config_digest=? AND state='done'""",
            (resource_id, stage, source_hash, config_digest),
        ).fetchone()
        return row is not None

    def mark_stage(self, resource_id: str, stage: str, source_hash: str,
                   config_digest: str, state: str = "done") -> None:
        with self.tx() as con:
            con.execute(
                """INSERT INTO stage_results(resource_id, stage, source_hash,
                        config_digest, state, completed_at) VALUES (?,?,?,?,?,?)
                   ON CONFLICT(resource_id, stage, source_hash, config_digest)
                   DO UPDATE SET state=excluded.state, completed_at=excluded.completed_at""",
                (resource_id, stage, source_hash, config_digest, state, now_iso()),
            )

    def pending_rows(self) -> list[dict]:
        """待复核项保留有效 ISBN 候选和证据页，避免只显示一个空的首选值。"""
        rows = [r for r in self.export_rows() if r['review_status'] == 'pending']
        for row in rows:
            rid = row['resource_id']
            ids = self.conn.execute(
                """SELECT DISTINCT normalized, evidence_page FROM identifiers
                   WHERE resource_id=? AND kind IN ('isbn10','isbn13') AND valid=1
                   ORDER BY evidence_page, normalized""", (rid,)
            )
            row['isbn_evidence'] = ' | '.join(
                f'{number} (PDF p.{page})' if page else number for number, page in ids
            )
            row['conflicting_fields'] = ', '.join(r[0] for r in self.conn.execute(
                """SELECT field FROM field_provenance WHERE resource_id=? AND conflict=1
                   UNION SELECT field FROM value_conflicts WHERE resource_id=? ORDER BY field""",
                (rid, rid),
            ))
        return rows

    def export_rows(self) -> list[dict]:
        """导出扁平行（供 CSV / 外部图书系统导入）。"""
        sql = """
        SELECT r.sha256, r.resource_id, r.file_size, r.page_count,
               r.isbn, r.isbn10, r.isbn_status, r.cip_number, r.review_status, r.tags_auto,
               b.book_name, b.subtitle, b.original_title, b.publisher, b.publish_date,
               b.publish_date_precision, b.edition, b.printing, b.series,
               b.original_language, b.author_display,
               (SELECT GROUP_CONCAT(name || '(' || role || ')', '; ')
                  FROM contributors c WHERE c.resource_id=r.resource_id) AS contributors,
               (SELECT GROUP_CONCAT(code, '; ') FROM subject_class s
                  WHERE s.resource_id=r.resource_id) AS clc,
               (SELECT GROUP_CONCAT(canonical_path, ' | ') FROM resource_locations l
                  WHERE l.resource_id=r.resource_id) AS paths,
               (SELECT COUNT(*) FROM ocr_conflicts o WHERE o.resource_id=r.resource_id)
                  AS ocr_conflicts,
               r.updated_at
        FROM resources r LEFT JOIN books b ON b.resource_id = r.resource_id
        ORDER BY r.sha256
        """
        return [dict(row) for row in self.conn.execute(sql)]
