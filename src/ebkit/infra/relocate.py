"""重定位 SQLite 元数据库里因目录移动而失效的图书路径。

规则（保守优先）：

* 只处理 ``resource_locations.canonical_path`` 在磁盘上确实不存在的记录；
* 在新根目录内递归扫描普通文件，按文件内容的 SHA-256 与 ``resources.sha256``
  匹配，且只有**唯一**一份内容匹配时才提出改动（同名但内容不同不算）；
* 目标 ``canonical_path`` 已被数据库里其他位置占用，或同一目标会分配给多条
  位置记录时视为位置冲突，不修改；
* 默认只预览，不写数据库、不创建备份；``apply=True`` 时先用 SQLite backup API
  创建不覆盖已有文件的备份，全部更新在单个事务中完成，任何失败整体回滚；
* 只更新位置记录的路径/快照字段，``location_id``、``resource_id``、
  ``first_seen_at`` 及所有资源/书目/证据等表保持不变；重复执行幂等。
"""

from __future__ import annotations

import os
import sqlite3
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

from ebkit.infra.hashing import sha256_file
from ebkit.infra.paths import canonical_key
from ebkit.infra.store import now_iso

_SKIPPED_KEYS = ("unmatched", "ambiguous", "path_conflict", "resource_missing")


def _connect_readonly(db: Path) -> sqlite3.Connection:
    con = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=15)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout=15000")
    return con


def _read_snapshot(db: Path) -> tuple[list[dict[str, Any]], dict[str, str]]:
    con = _connect_readonly(db)
    try:
        locations = [
            dict(row)
            for row in con.execute(
                "SELECT location_id, resource_id, canonical_path, file_name, available, "
                "fast_size, fast_mtime_ns, first_seen_at, last_seen_at "
                "FROM resource_locations ORDER BY location_id"
            )
        ]
        resources = {
            row["resource_id"]: row["sha256"]
            for row in con.execute("SELECT resource_id, sha256 FROM resources")
        }
    finally:
        con.close()
    return locations, resources


def _sha_index(root: Path) -> dict[str, list[str]]:
    """新根目录内普通文件（不跟随符号链接）的 sha256 -> 规范化路径列表。"""
    index: dict[str, list[str]] = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        for name in sorted(filenames):
            path = Path(dirpath) / name
            try:
                if path.is_symlink() or not path.is_file():
                    continue
                digest = sha256_file(path)
            except OSError:
                continue
            index.setdefault(digest, []).append(canonical_key(path))
    return index


def _plan(
    root: Path,
    locations: list[dict[str, Any]],
    resources: dict[str, str],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    present = 0
    missing: list[dict[str, Any]] = []
    for row in locations:
        if Path(row["canonical_path"]).exists():
            present += 1
        else:
            missing.append(row)

    skipped = {key: 0 for key in _SKIPPED_KEYS}
    matched = 0
    changes: list[dict[str, Any]] = []
    if missing:
        index = _sha_index(root)
        # 先收集内容唯一匹配的候选，再统一判定是否可分配：同一目标若被多条
        # 失效记录匹配，不能任意分给其中一条，必须全部按位置冲突保持原样。
        candidates: list[tuple[dict[str, Any], str, str]] = []
        for row in missing:
            sha = resources.get(row["resource_id"])
            if not sha:
                skipped["resource_missing"] += 1
                continue
            matches = index.get(sha, [])
            if not matches:
                skipped["unmatched"] += 1
                continue
            if len(matches) > 1:
                skipped["ambiguous"] += 1
                continue
            matched += 1
            candidates.append((row, sha, matches[0]))
        used_paths = {row["canonical_path"] for row in locations}
        used_keys = {canonical_key(row["canonical_path"]) for row in locations}
        claim_counts: dict[str, int] = {}
        for _, _, target in candidates:
            claim_counts[target] = claim_counts.get(target, 0) + 1
        for row, sha, target in candidates:
            if claim_counts[target] > 1 or target in used_paths or target in used_keys:
                skipped["path_conflict"] += 1
                continue
            changes.append(
                {
                    "location_id": row["location_id"],
                    "resource_id": row["resource_id"],
                    "sha256": sha,
                    "old_path": row["canonical_path"],
                    "new_path": target,
                    "file_name": Path(target).name,
                }
            )

    stats = {
        "total_locations": len(locations),
        "present_locations": present,
        "missing_locations": len(missing),
        "matched_locations": matched,
        "planned_locations": len(changes),
        "skipped": skipped,
    }
    return stats, changes


def _public_change(change: dict[str, Any]) -> dict[str, Any]:
    return {
        "location_id": change["location_id"],
        "resource_id": change["resource_id"],
        "sha256": change["sha256"],
        "old_path": change["old_path"],
        "new_path": change["new_path"],
    }


def _timestamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def _default_backup_path(db: Path) -> Path:
    base = db.with_name(f"{db.name}.{_timestamp()}.bak")
    if not base.exists():
        return base
    for n in range(1, 1000):
        candidate = base.with_name(f"{base.name}.{n}")
        if not candidate.exists():
            return candidate
    raise FileExistsError(f"无法为备份生成不冲突的文件名：{base}*")


def _create_backup(db: Path, target: Path) -> None:
    """用 SQLite backup API 创建备份，目标已存在时拒绝覆盖。

    先备份到同目录下本次独占创建的临时文件，成功后以硬链接原子地放到目标
    路径（目标已存在则失败）。异常时只清理本次创建的临时文件及其旁文件，
    不会碰目标路径或其同名旁文件（可能是其他数据库遗留的文件）。
    """
    if target.exists() or target.is_symlink():
        raise FileExistsError(f"备份文件已存在，拒绝覆盖：{target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=target.parent
    )
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        src = _connect_readonly(db)
        try:
            dst = sqlite3.connect(str(tmp))
            try:
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()
        try:
            os.link(tmp, target)
        except FileExistsError as exc:
            raise FileExistsError(f"备份文件已存在，拒绝覆盖：{target}") from exc
    finally:
        for suffix in ("", "-wal", "-shm", "-journal"):
            Path(f"{tmp}{suffix}").unlink(missing_ok=True)


def _verify_target(path: Path, expected_sha: str) -> os.stat_result:
    """更新前重新验证目标仍是原 SHA-256 的普通文件；异常会触发整体回滚。"""
    try:
        if path.is_symlink() or not path.is_file():
            raise RuntimeError(f"目标文件已不存在或不是普通文件，已回滚：{path}")
        before = path.stat()
        actual = sha256_file(path)
        after = path.stat()
    except OSError as exc:
        raise RuntimeError(f"目标文件读取失败，已回滚：{path}（{exc}）") from exc
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise RuntimeError(f"目标文件在重定位期间发生变化，已回滚：{path}")
    if actual != expected_sha:
        raise RuntimeError(f"目标文件在重定位期间发生变化，已回滚：{path}")
    return after


def _apply_changes(db: Path, changes: list[dict[str, Any]]) -> int:
    con = sqlite3.connect(str(db), timeout=15, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout=15000")
    try:
        con.execute("BEGIN IMMEDIATE")
        rows = {
            row["location_id"]: dict(row)
            for row in con.execute(
                "SELECT location_id, resource_id, canonical_path FROM resource_locations"
            )
        }
        used_paths = {row["canonical_path"] for row in rows.values()}
        used_keys = {canonical_key(row["canonical_path"]) for row in rows.values()}
        now = now_iso()
        updated = 0
        for change in changes:
            current = rows.get(change["location_id"])
            if (
                current is None
                or current["resource_id"] != change["resource_id"]
                or current["canonical_path"] != change["old_path"]
            ):
                raise RuntimeError(
                    f"元数据库在重定位期间发生变化，已回滚："
                    f"location_id={change['location_id']}"
                )
            if change["new_path"] in used_paths or change["new_path"] in used_keys:
                raise RuntimeError(f"目标路径已被占用，已回滚：{change['new_path']}")
            if Path(change["old_path"]).exists():
                raise RuntimeError(f"旧路径重新出现，已回滚：{change['old_path']}")
            target = Path(change["new_path"])
            # 规划/备份完成后到真正 UPDATE 前目标文件可能被替换或改写，必须在
            # 事务内重新校验 SHA-256（含前后 stat），不一致则整体回滚。
            st = _verify_target(target, change["sha256"])
            con.execute(
                "UPDATE resource_locations SET canonical_path=?, file_name=?, "
                "available=1, fast_size=?, fast_mtime_ns=?, last_seen_at=? "
                "WHERE location_id=?",
                (
                    change["new_path"],
                    change["file_name"],
                    st.st_size,
                    st.st_mtime_ns,
                    now,
                    change["location_id"],
                ),
            )
            used_paths.add(change["new_path"])
            used_keys.add(change["new_path"])
            updated += 1
        con.execute("COMMIT")
        return updated
    except BaseException:
        if con.in_transaction:
            con.execute("ROLLBACK")
        raise
    finally:
        con.close()


def relocate(
    db: Path,
    root: Path,
    *,
    apply: bool = False,
    backup: Path | None = None,
) -> dict:
    """把失效的旧目录位置重定位到 ``root`` 下按 SHA-256 唯一匹配的文件。

    返回可 JSON 序列化的统计：

    ``db`` / ``root`` / ``apply`` / ``backup``
        输入路径、是否应用，以及实际创建的备份路径（预览或无事可做时为 None）。
    ``total_locations`` / ``present_locations`` / ``missing_locations``
        位置总数、旧路径仍存在的数量、旧路径缺失的数量。
    ``matched_locations``
        缺失记录中在新根目录内有唯一 SHA-256 匹配的数量（含随后判为冲突的）。
    ``planned_locations``
        通过冲突检查、计划更新的数量。
    ``updated_locations``
        实际更新数量（预览时为 0）。
    ``skipped``
        缺失但未重定位的记录数：``unmatched``、``ambiguous``、``path_conflict``、
        ``resource_missing``。
    ``changes``
        计划/已执行变更：``location_id``、``resource_id``、``sha256``、
        ``old_path``、``new_path``。

    ``apply=True`` 且存在计划更新时，先创建不覆盖的备份再在单事务中更新；
    更新前在事务内重新校验目标文件仍是原 SHA-256 的普通文件（并核对哈希前后
    stat 一致），任何校验或数据库写入失败都会整体回滚。预览以及无更新时不会
    创建备份。旧路径仍存在、没有唯一匹配、目标路径已被其他位置占用或同一
    目标被多条缺失记录匹配时一律保持原样，不会任意分配给其中一条。
    """
    db = Path(os.path.abspath(Path(db).expanduser()))
    root = Path(os.path.abspath(Path(root).expanduser()))
    if not db.is_file():
        raise FileNotFoundError(f"元数据库不存在：{db}")
    if not root.is_dir():
        raise NotADirectoryError(f"新根目录不存在或不是目录：{root}")

    locations, resources = _read_snapshot(db)
    stats, changes = _plan(root, locations, resources)
    result: dict[str, Any] = {
        "db": str(db),
        "root": str(root),
        "apply": bool(apply),
        "backup": None,
        **stats,
        "updated_locations": 0,
        "changes": [_public_change(change) for change in changes],
    }
    if not apply or not changes:
        return result

    backup_path = (
        Path(os.path.abspath(Path(backup).expanduser()))
        if backup is not None
        else _default_backup_path(db)
    )
    _create_backup(db, backup_path)
    result["backup"] = str(backup_path)
    result["updated_locations"] = _apply_changes(db, changes)
    return result
