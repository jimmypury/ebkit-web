"""集成测试：SQLite 元数据库目录移动后按 SHA-256 验证并重定位失效路径。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

import ebkit.infra.relocate as relocate_mod
from ebkit.infra.paths import canonical_key
from ebkit.infra.relocate import relocate
from ebkit.infra.store import MetadataStore

OTHER_TABLES = (
    "schema_meta",
    "resources",
    "books",
    "contributors",
    "identifiers",
    "subject_class",
    "field_provenance",
    "ocr_conflicts",
    "rejected_evidence",
    "extraction_runs",
    "value_conflicts",
    "stage_results",
)

TS = "2026-09-09T12:10:07+08:00"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _new_store(tmp_path: Path) -> Path:
    db = tmp_path / "output" / "catalog.sqlite"
    store = MetadataStore(db)
    store.close()
    return db


def _connect(db: Path) -> sqlite3.Connection:
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    return con


def _connect_ro(db: Path) -> sqlite3.Connection:
    con = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def _add_resource(con: sqlite3.Connection, data: bytes) -> tuple[str, str]:
    digest = _sha(data)
    resource_id = f"file:sha256:{digest}"
    con.execute(
        """INSERT INTO resources(resource_id, sha256, file_size, isbn_status,
               review_status, first_seen_at, updated_at)
           VALUES (?,?,?,?,?,?,?)""",
        (
            resource_id,
            digest,
            len(data),
            "identifier_unresolved",
            "not_needed",
            TS,
            TS,
        ),
    )
    return resource_id, digest


def _add_location(
    con: sqlite3.Connection,
    resource_id: str,
    canonical_path: str,
    *,
    fast_size: int = 123,
    fast_mtime_ns: int = 456,
) -> int:
    cur = con.execute(
        """INSERT INTO resource_locations(resource_id, canonical_path, file_name,
               available, fast_size, fast_mtime_ns, first_seen_at, last_seen_at)
           VALUES (?,?,?,1,?,?,?,?)""",
        (
            resource_id,
            canonical_path,
            Path(canonical_path).name,
            fast_size,
            fast_mtime_ns,
            TS,
            TS,
        ),
    )
    return int(cur.lastrowid)


def _add_unrelated_data(con: sqlite3.Connection, resource_id: str) -> None:
    """填充位置表以外的各张表，验证重定位不会动这些数据。"""
    con.execute(
        "INSERT INTO books(resource_id, book_name, author_display, updated_at) "
        "VALUES (?,?,?,?)",
        (resource_id, "Alpha Book", "Author A", TS),
    )
    con.execute(
        "INSERT INTO contributors(resource_id, order_no, name, role) VALUES (?,?,?,?)",
        (resource_id, 1, "Author A", "author"),
    )
    con.execute(
        "INSERT INTO identifiers(resource_id, kind, normalized, role) VALUES (?,?,?,?)",
        (resource_id, "isbn", "9787111544937", "unknown"),
    )
    con.execute(
        "INSERT INTO subject_class(resource_id, scheme, code) VALUES (?,?,?)",
        (resource_id, "clc", "TP312"),
    )
    con.execute(
        """INSERT INTO field_provenance(resource_id, field, value_json, source,
               locked_by_human, updated_at) VALUES (?,?,?,?,?,?)""",
        (resource_id, "isbn", '"9787111544937"', "human", 1, TS),
    )
    con.execute(
        """INSERT INTO ocr_conflicts(resource_id, page, model_value, ocr_layer_value,
               created_at) VALUES (?,?,?,?,?)""",
        (resource_id, 1, "978-7-111", "9787111544937", TS),
    )
    con.execute(
        """INSERT INTO rejected_evidence(resource_id, field, value_text, reason,
               source, created_at) VALUES (?,?,?,?,?,?)""",
        (resource_id, "isbn", "9780000000000", "bad checksum", "ocr", TS),
    )
    con.execute(
        "INSERT INTO extraction_runs(run_id, resource_id, started_at, ai_calls) "
        "VALUES (?,?,?,?)",
        ("run-1", resource_id, TS, 2),
    )
    con.execute(
        """INSERT INTO value_conflicts(resource_id, field, old_value, new_value,
               created_at) VALUES (?,?,?,?,?)""",
        (resource_id, "publisher", "Old", "New", TS),
    )
    con.execute(
        """INSERT INTO stage_results(resource_id, stage, source_hash, config_digest,
               state, completed_at) VALUES (?,?,?,?,?,?)""",
        (resource_id, "classify", "abc", "cfg", "done", TS),
    )


def _locations(db: Path) -> list[dict]:
    con = _connect_ro(db)
    try:
        return [
            dict(row)
            for row in con.execute("SELECT * FROM resource_locations ORDER BY location_id")
        ]
    finally:
        con.close()


def _other_tables(db: Path) -> dict[str, list[tuple]]:
    con = _connect_ro(db)
    try:
        return {
            table: sorted(tuple(row) for row in con.execute(f"SELECT * FROM {table}"))
            for table in OTHER_TABLES
        }
    finally:
        con.close()


def _build_world(tmp_path: Path) -> dict:
    old_root = tmp_path / "old" / "pdfs"
    root = tmp_path / "newlib"

    data = {
        "a": b"alpha content",
        "b": b"beta content",
        "renamed": b"renamed content",
        "dup": b"duplicate content",
        "conflict": b"conflict content",
        "present": b"present content",
        "kept": b"kept content",
        "unmatched": b"unmatched content",
        "same_name": b"same-name original",
    }
    paths = {
        "a": _write(root / "a.pdf", data["a"]),
        "b": _write(root / "nested" / "b.pdf", data["b"]),
        "renamed": _write(root / "renamed-new.pdf", data["renamed"]),
        "conflict": _write(root / "conflict.pdf", data["conflict"]),
        "present": _write(root / "present.pdf", data["present"]),
    }
    _write(root / "dup1.pdf", data["dup"])
    _write(root / "dup2.pdf", data["dup"])
    _write(root / "same-name.pdf", b"different content")
    old_kept = _write(tmp_path / "old" / "kept.pdf", data["kept"])
    _write(root / "kept-copy.pdf", data["kept"])

    db = _new_store(tmp_path)
    con = _connect(db)
    rids: dict[str, str] = {}
    for key in (
        "a",
        "b",
        "renamed",
        "dup",
        "conflict",
        "present",
        "kept",
        "unmatched",
        "same_name",
    ):
        rids[key], _ = _add_resource(con, data[key])

    def old(name: str) -> str:
        return str(old_root / name)

    locs = {
        "a": _add_location(con, rids["a"], old("a.pdf")),
        "b": _add_location(con, rids["b"], old("nested/b.pdf")),
        "renamed": _add_location(con, rids["renamed"], old("old-name.pdf")),
        "dup": _add_location(con, rids["dup"], old("dup.pdf")),
        # 失效记录唯一匹配到 conflict.pdf，但该路径已被同一资源的现有位置占用
        "conflict_missing": _add_location(con, rids["conflict"], old("conflict.pdf")),
        "conflict_existing": _add_location(
            con, rids["conflict"], canonical_key(paths["conflict"])
        ),
        "unmatched": _add_location(con, rids["unmatched"], old("unmatched.pdf")),
        # 同名但内容不同，不能按文件名匹配
        "same_name": _add_location(con, rids["same_name"], old("same-name.pdf")),
        "present": _add_location(con, rids["present"], canonical_key(paths["present"])),
        # 旧路径仍存在：即使新目录中有同内容文件，也不能改
        "kept": _add_location(con, rids["kept"], canonical_key(old_kept)),
    }
    _add_unrelated_data(con, rids["a"])
    con.commit()
    con.close()

    return {
        "db": db,
        "root": root,
        "old_root": old_root,
        "paths": paths,
        "old_kept": old_kept,
        "rids": rids,
        "locs": locs,
    }


def test_preview_apply_backup_and_idempotent(tmp_path):
    world = _build_world(tmp_path)
    db, root = world["db"], world["root"]
    locs = world["locs"]
    paths = world["paths"]
    before_locations = _locations(db)
    before_other = _other_tables(db)
    backup_dir = tmp_path / "backups"
    backup_path = backup_dir / "before.sqlite"

    # ---- 默认预览：不写库、不建备份，统计与计划可用且可 JSON 序列化
    preview = relocate(db, root)
    assert preview["apply"] is False
    assert preview["backup"] is None
    assert preview["total_locations"] == 10
    assert preview["present_locations"] == 3
    assert preview["missing_locations"] == 7
    assert preview["matched_locations"] == 4
    assert preview["planned_locations"] == 3
    assert preview["updated_locations"] == 0
    assert preview["skipped"] == {
        "unmatched": 2,
        "ambiguous": 1,
        "path_conflict": 1,
        "resource_missing": 0,
    }
    assert [c["location_id"] for c in preview["changes"]] == [
        locs["a"],
        locs["b"],
        locs["renamed"],
    ]
    assert [c["new_path"] for c in preview["changes"]] == [
        canonical_key(paths["a"]),
        canonical_key(paths["b"]),
        canonical_key(paths["renamed"]),
    ]
    assert all(c["sha256"] for c in preview["changes"])
    json.dumps(preview, ensure_ascii=False)
    assert _locations(db) == before_locations
    assert _other_tables(db) == before_other
    assert not backup_dir.exists()
    assert not backup_path.exists()

    # 预览即使传了 backup 也不创建备份
    preview_with_backup = relocate(db, root, backup=backup_path)
    assert preview_with_backup["backup"] is None
    assert not backup_dir.exists()
    assert _locations(db) == before_locations

    # ---- 实际应用：先备份（含原始路径），再更新唯一匹配的 3 条记录
    applied = relocate(db, root, apply=True, backup=backup_path)
    json.dumps(applied, ensure_ascii=False)
    assert applied["apply"] is True
    assert applied["backup"] == str(backup_path)
    assert applied["updated_locations"] == 3
    assert applied["planned_locations"] == 3
    assert applied["changes"] == preview["changes"]
    assert backup_path.is_file()
    assert _locations(backup_path) == before_locations
    assert _other_tables(db) == before_other

    after_locations = _locations(db)
    after = {row["location_id"]: row for row in after_locations}
    before = {row["location_id"]: row for row in before_locations}
    for key in ("a", "b", "renamed"):
        loc_id = locs[key]
        row, old_row = after[loc_id], before[loc_id]
        target = paths[key]
        assert row["canonical_path"] == canonical_key(target)
        assert row["file_name"] == target.name
        assert row["resource_id"] == old_row["resource_id"]
        assert row["first_seen_at"] == old_row["first_seen_at"]
        assert row["available"] == 1
        assert row["fast_size"] == target.stat().st_size
        assert row["fast_mtime_ns"] == target.stat().st_mtime_ns
    for key in (
        "dup",
        "conflict_missing",
        "conflict_existing",
        "unmatched",
        "same_name",
        "present",
        "kept",
    ):
        assert after[locs[key]] == before[locs[key]], key
    assert len(after_locations) == 10

    # ---- 重复执行完全幂等：无变更、无新备份、库内容不变
    backups_before = sorted(p.name for p in db.parent.glob("*bak*"))
    second = relocate(db, root, apply=True)
    json.dumps(second, ensure_ascii=False)
    assert second["updated_locations"] == 0
    assert second["planned_locations"] == 0
    assert second["changes"] == []
    assert second["backup"] is None
    assert second["present_locations"] == 6
    assert second["missing_locations"] == 4
    assert second["matched_locations"] == 1
    assert second["skipped"] == {
        "unmatched": 2,
        "ambiguous": 1,
        "path_conflict": 1,
        "resource_missing": 0,
    }
    assert _locations(db) == after_locations
    assert _other_tables(db) == before_other
    assert sorted(p.name for p in db.parent.glob("*bak*")) == backups_before


def test_existing_explicit_backup_is_never_overwritten(tmp_path):
    db = _new_store(tmp_path)
    root = tmp_path / "newlib"
    data = b"one"
    _write(root / "one.pdf", data)
    con = _connect(db)
    rid, _ = _add_resource(con, data)
    _add_location(con, rid, str(tmp_path / "old" / "one.pdf"))
    con.commit()
    con.close()
    before = _locations(db)

    backup = tmp_path / "existing.sqlite"
    backup.write_bytes(b"DO NOT TOUCH")
    with pytest.raises(FileExistsError):
        relocate(db, root, apply=True, backup=backup)
    assert backup.read_bytes() == b"DO NOT TOUCH"
    assert _locations(db) == before


def test_default_backup_name_does_not_overwrite(tmp_path, monkeypatch):
    monkeypatch.setattr("ebkit.infra.relocate._timestamp", lambda: "20260101-000000")
    db = _new_store(tmp_path)
    root = tmp_path / "newlib"
    data = b"default backup"
    target = _write(root / "book.pdf", data)
    con = _connect(db)
    rid, _ = _add_resource(con, data)
    loc_id = _add_location(con, rid, str(tmp_path / "old" / "book.pdf"))
    con.commit()
    con.close()
    before = _locations(db)

    existing = db.parent / f"{db.name}.20260101-000000.bak"
    existing.write_bytes(b"SENTINEL")
    result = relocate(db, root, apply=True)
    expected = db.parent / f"{db.name}.20260101-000000.bak.1"
    assert result["backup"] == str(expected)
    assert existing.read_bytes() == b"SENTINEL"
    assert _locations(expected) == before
    current = {row["location_id"]: row for row in _locations(db)}
    assert current[loc_id]["canonical_path"] == canonical_key(target)
    assert result["updated_locations"] == 1


def test_failed_update_rolls_back_and_keeps_backup(tmp_path):
    db = _new_store(tmp_path)
    root = tmp_path / "newlib"
    data_ok = b"ok content"
    data_blocked = b"blocked content"
    _write(root / "ok.pdf", data_ok)
    _write(root / "blocked.pdf", data_blocked)
    con = _connect(db)
    rid_ok, _ = _add_resource(con, data_ok)
    rid_blocked, _ = _add_resource(con, data_blocked)
    loc_ok = _add_location(con, rid_ok, str(tmp_path / "old" / "ok.pdf"))
    loc_blocked = _add_location(con, rid_blocked, str(tmp_path / "old" / "blocked.pdf"))
    con.execute(
        """CREATE TRIGGER block_update
           BEFORE UPDATE OF canonical_path ON resource_locations
           WHEN NEW.canonical_path LIKE '%blocked%'
           BEGIN SELECT RAISE(ABORT, 'blocked update'); END"""
    )
    con.commit()
    con.close()
    before = _locations(db)

    backup = tmp_path / "rollback.sqlite"
    with pytest.raises(sqlite3.IntegrityError):
        relocate(db, root, apply=True, backup=backup)
    # 第一条已执行、第二条失败 -> 整体回滚；备份保留失败前的原始状态
    assert _locations(db) == before
    assert _locations(backup) == before

    con = _connect(db)
    con.execute("DROP TRIGGER block_update")
    con.commit()
    con.close()
    retry = relocate(db, root, apply=True, backup=tmp_path / "rollback2.sqlite")
    assert retry["updated_locations"] == 2
    current = {row["location_id"]: row for row in _locations(db)}
    assert current[loc_ok]["canonical_path"] == canonical_key(root / "ok.pdf")
    assert current[loc_blocked]["canonical_path"] == canonical_key(root / "blocked.pdf")


def test_target_changed_after_plan_rolls_back_apply(tmp_path, monkeypatch):
    db = _new_store(tmp_path)
    root = tmp_path / "newlib"
    data = b"stable content"
    target = _write(root / "book.pdf", data)
    con = _connect(db)
    rid, _ = _add_resource(con, data)
    _add_location(con, rid, str(tmp_path / "old" / "book.pdf"))
    con.commit()
    con.close()
    before = _locations(db)

    original_create_backup = relocate_mod._create_backup

    def tampering_backup(db_path, backup_path):
        original_create_backup(db_path, backup_path)
        # 规划已完成、事务尚未开始：模拟目标文件被外部改写
        target.write_bytes(b"tampered after plan")

    monkeypatch.setattr(relocate_mod, "_create_backup", tampering_backup)
    backup = tmp_path / "before.sqlite"
    with pytest.raises(RuntimeError, match="目标文件"):
        relocate(db, root, apply=True, backup=backup)
    # 事务内重新哈希发现目标已变 -> 整体回滚；备份仍是变更前状态
    assert _locations(db) == before
    assert _locations(backup) == before
    assert target.read_bytes() == b"tampered after plan"

    monkeypatch.setattr(relocate_mod, "_create_backup", original_create_backup)
    target.write_bytes(data)
    retry = relocate(db, root, apply=True, backup=tmp_path / "before2.sqlite")
    assert retry["updated_locations"] == 1
    assert _locations(db)[0]["canonical_path"] == canonical_key(target)


def test_shared_target_is_not_assigned_to_any_location(tmp_path):
    db = _new_store(tmp_path)
    root = tmp_path / "newlib"
    data = b"shared content"
    target = _write(root / "shared.pdf", data)
    con = _connect(db)
    rid, _ = _add_resource(con, data)
    old_root = tmp_path / "old" / "pdfs"
    _add_location(con, rid, str(old_root / "one.pdf"))
    _add_location(con, rid, str(old_root / "two.pdf"))
    con.commit()
    con.close()
    before = _locations(db)

    preview = relocate(db, root)
    assert preview["missing_locations"] == 2
    assert preview["matched_locations"] == 2
    assert preview["planned_locations"] == 0
    assert preview["skipped"]["path_conflict"] == 2
    assert preview["changes"] == []

    applied = relocate(db, root, apply=True)
    assert applied["updated_locations"] == 0
    assert applied["changes"] == []
    assert applied["backup"] is None
    assert _locations(db) == before
    assert target.is_file()


def test_backup_failure_only_cleans_files_it_created(tmp_path, monkeypatch):
    db = _new_store(tmp_path)
    root = tmp_path / "newlib"
    data = b"backup failure"
    _write(root / "book.pdf", data)
    con = _connect(db)
    rid, _ = _add_resource(con, data)
    _add_location(con, rid, str(tmp_path / "old" / "book.pdf"))
    con.commit()
    con.close()
    before = _locations(db)

    backup = tmp_path / "chosen.sqlite"
    sidecars = [Path(f"{backup}{suffix}") for suffix in ("-wal", "-shm", "-journal")]
    for i, sidecar in enumerate(sidecars):
        sidecar.write_bytes(f"SENTINEL-{i}".encode())

    original_connect = relocate_mod._connect_readonly
    calls = {"n": 0}

    def flaky_connect(db_path):
        calls["n"] += 1
        if calls["n"] > 1:  # 第 1 次用于读取快照，第 2 次是备份时打开源库
            raise RuntimeError("simulated backup failure")
        return original_connect(db_path)

    monkeypatch.setattr(relocate_mod, "_connect_readonly", flaky_connect)
    with pytest.raises(RuntimeError, match="simulated backup failure"):
        relocate(db, root, apply=True, backup=backup)

    assert not backup.exists()
    for i, sidecar in enumerate(sidecars):
        assert sidecar.read_bytes() == f"SENTINEL-{i}".encode()
    assert list(tmp_path.glob(f".{backup.name}.*")) == []
    assert _locations(db) == before


def test_orphan_location_reports_resource_missing(tmp_path):
    db = _new_store(tmp_path)
    root = tmp_path / "newlib"
    _write(root / "x.pdf", b"x")
    con = _connect(db)
    loc_id = _add_location(con, "file:sha256:" + "0" * 64, str(tmp_path / "old" / "x.pdf"))
    con.commit()
    con.close()
    before = _locations(db)

    result = relocate(db, root)
    assert result["missing_locations"] == 1
    assert result["matched_locations"] == 0
    assert result["skipped"]["resource_missing"] == 1
    assert result["changes"] == []
    assert _locations(db) == before
    current = {row["location_id"]: row for row in _locations(db)}
    assert current[loc_id]["canonical_path"] == str(tmp_path / "old" / "x.pdf")


def test_invalid_inputs_and_empty_db(tmp_path):
    root = tmp_path / "newlib"
    root.mkdir()
    with pytest.raises(FileNotFoundError):
        relocate(tmp_path / "missing.sqlite", root)

    db = _new_store(tmp_path)
    with pytest.raises(NotADirectoryError):
        relocate(db, tmp_path / "missing-dir")

    result = relocate(db, root, apply=True)
    assert result["total_locations"] == 0
    assert result["missing_locations"] == 0
    assert result["updated_locations"] == 0
    assert result["backup"] is None
    assert result["changes"] == []
    assert list(db.parent.glob("*bak*")) == []
    json.dumps(result, ensure_ascii=False)
