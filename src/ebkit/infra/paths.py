"""路径规范化与 PDF 发现（规格 ALG-01、ALG-02 的 PDF 子集）。"""

from __future__ import annotations

import os
import platform
import unicodedata
from dataclasses import dataclass, field
from fnmatch import fnmatch
from pathlib import Path

CASE_INSENSITIVE_FS = platform.system().lower() in ("windows", "darwin")

DEFAULT_EXCLUDE_GLOBS: tuple[str, ...] = (
    "**/.ebook-work/**",
    "**/ebook-output/**",
    "**/.git/**",
    "**/.locks/**",
    "**/.tmp/**",
    "**/node_modules/**",
)

SYSTEM_JUNK = {
    ".ds_store",
    "thumbs.db",
    "desktop.ini",
    ".picasa.ini",
}


def canonical_key(path: Path | str) -> str:
    """规范化路径键（ALG-01）：绝对化 + 规范化 + NFC；大小写不敏感文件系统上折叠大小写。"""
    p = os.path.normpath(os.path.abspath(str(path)))
    s = unicodedata.normalize("NFC", p)
    return s.casefold() if CASE_INSENSITIVE_FS else s


def same_object(a: Path, b: Path) -> bool:
    """判定两个路径是否指向同一对象（含符号链接与硬链接别名，ALG-01）。"""
    try:
        ra, rb = Path(a).resolve(strict=False), Path(b).resolve(strict=False)
    except OSError:
        ra, rb = Path(a), Path(b)
    if canonical_key(ra) == canonical_key(rb):
        return True
    try:
        sa, sb = os.stat(a), os.stat(b)
    except OSError:
        return False
    return (sa.st_dev, sa.st_ino) == (sb.st_dev, sb.st_ino)


@dataclass(frozen=True, slots=True)
class SkippedObject:
    path: str
    kind: str
    reason: str
    detail: dict = field(default_factory=dict)

    def to_json(self) -> dict:
        return {
            "path": self.path,
            "kind": self.kind,
            "reason": self.reason,
            "detail": self.detail,
        }


@dataclass
class DiscoveryResult:
    files: list[Path]
    skipped: list[SkippedObject]

    def to_json(self) -> dict:
        return {
            "files": [str(p) for p in self.files],
            "skipped": [s.to_json() for s in self.skipped],
        }


def _matches_any(path: Path, patterns: tuple[str, ...] | list[str]) -> str | None:
    s = path.as_posix()
    for pat in patterns:
        if fnmatch(s, pat) or fnmatch(s, pat.lstrip("*/")):
            return pat
    return None


def discover_pdfs(
    roots: list[Path],
    *,
    recursive: bool = True,
    follow_symlinks: bool = False,
    exclude_globs: tuple[str, ...] | list[str] = DEFAULT_EXCLUDE_GLOBS,
    include_globs: tuple[str, ...] | list[str] = (),
    min_file_bytes: int = 1024,
    max_depth: int | None = None,
    extensions: tuple[str, ...] = (".pdf",),
) -> DiscoveryResult:
    """发现 PDF 文件。

    实现的需求点：D-01（多根 + 单文件、扩展名不区分大小写）、D-02（递归、
    包含/排除、深度、大小门槛）、D-03（输出/工作目录默认排除）、D-04（默认不
    跟随符号链接；跟随时用 (dev,ino) 防循环）、D-06（跳过对象与原因可汇总）。
    """
    files: list[Path] = []
    skipped: list[SkippedObject] = []
    seen_keys: set[str] = set()
    visited_dirs: set[tuple[int, int]] = set()

    def consider_file(p: Path, depth: int) -> None:
        name_lower = p.name.lower()
        if name_lower in SYSTEM_JUNK:
            skipped.append(SkippedObject(str(p), "file", "system_junk"))
            return
        pat = _matches_any(p, exclude_globs)
        if pat:
            skipped.append(
                SkippedObject(str(p), "file", "excluded_by_glob", {"pattern": pat})
            )
            return
        if include_globs and not _matches_any(p, include_globs):
            skipped.append(SkippedObject(str(p), "file", "not_included"))
            return
        if p.suffix.lower() not in extensions:
            skipped.append(
                SkippedObject(str(p), "file", "extension_not_supported", {"suffix": p.suffix})
            )
            return
        try:
            size = p.stat().st_size
        except OSError as exc:
            skipped.append(SkippedObject(str(p), "file", "stat_failed", {"error": str(exc)}))
            return
        if size < min_file_bytes:
            skipped.append(
                SkippedObject(
                    str(p),
                    "file",
                    "below_min_file_bytes",
                    {"size": size, "min": min_file_bytes},
                )
            )
            return
        key = canonical_key(p)
        if key in seen_keys:
            skipped.append(SkippedObject(str(p), "file", "duplicate_path"))
            return
        seen_keys.add(key)
        files.append(p)

    def walk(d: Path, depth: int) -> None:
        if max_depth is not None and depth > max_depth:
            skipped.append(SkippedObject(str(d), "dir", "max_depth_exceeded"))
            return
        pat = _matches_any(d, exclude_globs)
        if pat:
            skipped.append(
                SkippedObject(str(d), "dir", "excluded_by_glob", {"pattern": pat})
            )
            return
        try:
            st = os.stat(d)
            marker = (st.st_dev, st.st_ino)
            if marker in visited_dirs:
                # 同一目录已遍历过：重复根、符号链接环、硬链接目录别名
                skipped.append(SkippedObject(str(d), "dir", "already_visited_dir"))
                return
            visited_dirs.add(marker)
            entries = sorted(os.scandir(d), key=lambda e: e.name)
        except PermissionError as exc:
            skipped.append(
                SkippedObject(str(d), "dir", "permission_denied", {"error": str(exc)})
            )
            return
        except OSError as exc:
            skipped.append(SkippedObject(str(d), "dir", "scandir_failed", {"error": str(exc)}))
            return
        for entry in entries:
            ep = Path(entry.path)
            try:
                if entry.is_symlink() and not follow_symlinks:
                    skipped.append(SkippedObject(str(ep), "symlink", "symlink_not_followed"))
                    continue
                if entry.is_dir(follow_symlinks=follow_symlinks):
                    if recursive:
                        walk(ep, depth + 1)
                    else:
                        skipped.append(SkippedObject(str(ep), "dir", "non_recursive"))
                elif entry.is_file(follow_symlinks=follow_symlinks):
                    consider_file(ep, depth)
            except OSError as exc:
                skipped.append(
                    SkippedObject(str(ep), "unknown", "stat_failed", {"error": str(exc)})
                )

    for root in roots:
        r = Path(root)
        if r.is_file():
            # D-06：用户显式指定的文件绕过大小门槛
            key = canonical_key(r)
            if key in seen_keys:
                skipped.append(SkippedObject(str(r), "file", "duplicate_path"))
                continue
            if r.suffix.lower() not in extensions:
                skipped.append(
                    SkippedObject(str(r), "file", "extension_not_supported", {"explicit": True})
                )
                continue
            seen_keys.add(key)
            files.append(r)
        elif r.is_dir():
            walk(r, 0)
        else:
            skipped.append(SkippedObject(str(r), "root", "root_not_found"))

    files.sort(key=lambda p: canonical_key(p))
    return DiscoveryResult(files=files, skipped=skipped)


_WINDOWS_RESERVED = {
    "con", "prn", "aux", "nul",
    *{f"com{i}" for i in range(1, 10)},
    *{f"lpt{i}" for i in range(1, 10)},
}
_ILLEGAL_CHARS = '<>:"/\\|?*'


def safe_stem(stem: str, *, max_bytes: int = 80) -> str:
    """输出文件名安全化（规格 6.2）。"""
    s = unicodedata.normalize("NFC", stem)
    out = []
    for ch in s:
        if ch in _ILLEGAL_CHARS or ord(ch) < 0x20:
            out.append("_")
        else:
            out.append(ch)
    s = "".join(out).strip().rstrip(".")
    s = s or "untitled"
    if s.split(".")[0].lower() in _WINDOWS_RESERVED:
        s = "_" + s
    data = s.encode("utf-8")
    if len(data) > max_bytes:
        cut = data[:max_bytes]
        # 不截断到半个码位
        while cut:
            try:
                s = cut.decode("utf-8")
                break
            except UnicodeDecodeError:
                cut = cut[:-1]
        import hashlib

        s = s + "~" + hashlib.sha1(stem.encode("utf-8")).hexdigest()[:6]
    return s
