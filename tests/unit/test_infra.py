"""身份、路径、清晰度、JSON 输出的单元测试。"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from ebkit.core.quality import PageClaritySample, assess_clarity
from ebkit.infra.hashing import fast_stat, file_resource_id, sha256_file, short_id
from ebkit.infra.jsonio import atomic_write_text, canonical_dumps
from ebkit.infra.paths import canonical_key, discover_pdfs, safe_stem, same_object


# ---------------------------------------------------------------- ALG-05 身份


def test_sha256_matches_hashlib(tmp_path: Path):
    p = tmp_path / "a.bin"
    data = os.urandom(1024 * 32)
    p.write_bytes(data)
    assert sha256_file(p) == hashlib.sha256(data).hexdigest()


def test_chunked_hash_matches_single_shot(tmp_path: Path):
    p = tmp_path / "big.bin"
    data = os.urandom(1024 * 300)
    p.write_bytes(data)
    assert sha256_file(p, chunk_bytes=4096) == hashlib.sha256(data).hexdigest()


def test_resource_id_shape_and_short_id():
    rid = file_resource_id("ab" * 32)
    assert rid.startswith("file:sha256:")
    assert short_id(rid) == "abababababab"


def test_identity_ignores_filename(tmp_path: Path):
    """4.4：路径与文件名不进入内容身份。"""
    a, b = tmp_path / "one.pdf", tmp_path / "two.pdf"
    payload = b"same-bytes" * 100
    a.write_bytes(payload)
    b.write_bytes(payload)
    assert sha256_file(a) == sha256_file(b)


def test_fast_stat_fields(tmp_path: Path):
    p = tmp_path / "x.bin"
    p.write_bytes(b"12345")
    fs = fast_stat(p)
    assert fs.size == 5 and fs.mtime_ns > 0 and fs.file_id


# ---------------------------------------------------------------- ALG-01 路径


def test_canonical_key_is_absolute_and_normalized(tmp_path: Path):
    p = tmp_path / "sub" / ".." / "file.pdf"
    assert canonical_key(p) == canonical_key(tmp_path / "file.pdf")


def test_same_object_detects_hardlink(tmp_path: Path):
    a = tmp_path / "a.pdf"
    a.write_bytes(b"x")
    b = tmp_path / "b.pdf"
    os.link(a, b)
    assert same_object(a, b) is True


def test_same_object_detects_symlink(tmp_path: Path):
    a = tmp_path / "a.pdf"
    a.write_bytes(b"x")
    b = tmp_path / "link.pdf"
    b.symlink_to(a)
    assert same_object(a, b) is True


def test_different_files_are_not_same_object(tmp_path: Path):
    a, b = tmp_path / "a.pdf", tmp_path / "b.pdf"
    a.write_bytes(b"x")
    b.write_bytes(b"x")
    assert same_object(a, b) is False


@pytest.mark.parametrize(
    "raw,expected_prefix",
    [
        ('bad:name/with*chars?.pdf', "bad_name_with_chars_"),
        ("CON", "_CON"),
        ("trailing dots...", "trailing dots"),
    ],
)
def test_safe_stem(raw: str, expected_prefix: str):
    assert safe_stem(raw).startswith(expected_prefix)


def test_safe_stem_truncates_long_cjk_names():
    name = "中文书名" * 40
    out = safe_stem(name, max_bytes=40)
    assert len(out.encode("utf-8")) <= 40 + 8  # 截断 + ~hash 后缀
    assert "~" in out


# ---------------------------------------------------------------- D-01..D-06


def test_discover_finds_pdfs_case_insensitive(tmp_path: Path):
    (tmp_path / "a.pdf").write_bytes(b"0" * 2048)
    (tmp_path / "B.PDF").write_bytes(b"0" * 2048)
    (tmp_path / "note.txt").write_bytes(b"0" * 2048)
    res = discover_pdfs([tmp_path])
    names = {p.name for p in res.files}
    assert names == {"a.pdf", "B.PDF"}
    assert any(s.reason == "extension_not_supported" for s in res.skipped)


def test_discover_respects_min_size_and_records_reason(tmp_path: Path):
    (tmp_path / "tiny.pdf").write_bytes(b"0" * 10)
    res = discover_pdfs([tmp_path], min_file_bytes=1024)
    assert res.files == []
    assert res.skipped[0].reason == "below_min_file_bytes"


def test_discover_excludes_output_dir_by_default(tmp_path: Path):
    out = tmp_path / "ebook-output"
    out.mkdir()
    (out / "generated.pdf").write_bytes(b"0" * 2048)
    (tmp_path / "book.pdf").write_bytes(b"0" * 2048)
    res = discover_pdfs([tmp_path])
    assert [p.name for p in res.files] == ["book.pdf"]
    assert any(s.reason == "excluded_by_glob" for s in res.skipped)


def test_discover_non_recursive(tmp_path: Path):
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "inner.pdf").write_bytes(b"0" * 2048)
    (tmp_path / "outer.pdf").write_bytes(b"0" * 2048)
    res = discover_pdfs([tmp_path], recursive=False)
    assert [p.name for p in res.files] == ["outer.pdf"]


def test_discover_explicit_file_bypasses_size_gate(tmp_path: Path):
    f = tmp_path / "tiny.pdf"
    f.write_bytes(b"0" * 10)
    res = discover_pdfs([f], min_file_bytes=1024)
    assert res.files == [f]


def test_discover_does_not_follow_symlinks_by_default(tmp_path: Path):
    real = tmp_path / "real"
    real.mkdir()
    (real / "x.pdf").write_bytes(b"0" * 2048)
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    res = discover_pdfs([tmp_path])
    assert len(res.files) == 1
    assert any(s.reason == "symlink_not_followed" for s in res.skipped)


def test_discover_output_is_sorted_and_deduped(tmp_path: Path):
    for n in ("b.pdf", "a.pdf", "c.pdf"):
        (tmp_path / n).write_bytes(b"0" * 2048)
    res = discover_pdfs([tmp_path, tmp_path])
    assert [p.name for p in res.files] == ["a.pdf", "b.pdf", "c.pdf"]
    assert any(s.reason == "already_visited_dir" for s in res.skipped)


# ---------------------------------------------------------------- ALG-19 清晰度


def test_clarity_no_physical_size_means_no_dpi():
    """需求 6.6：缺少物理尺寸时不得编造 DPI。"""
    v = assess_clarity([PageClaritySample(1, 2000, None), PageClaritySample(2, 2100, None)])
    assert v.dpi_estimate is None
    assert v.physical_size_source is None
    assert v.basis == "pixel_only"


def test_clarity_computes_dpi_from_cropbox():
    v = assess_clarity([PageClaritySample(1, 1654, 595.0)])
    assert v.dpi_estimate == pytest.approx(200.1, abs=0.5)
    assert v.verdict == "ok"


def test_clarity_flags_low_resolution():
    v = assess_clarity([PageClaritySample(1, 600, 595.0)])
    assert v.verdict == "risk"
    assert "low_resolution" in v.flags


def test_clarity_unknown_without_samples():
    v = assess_clarity([])
    assert v.verdict == "unknown"
    assert v.median_short_edge_px is None


# ---------------------------------------------------------------- JSON 输出


def test_canonical_dumps_is_stable_and_utf8():
    a = canonical_dumps({"b": 1, "a": "中文"})
    b = canonical_dumps({"a": "中文", "b": 1})
    assert a == b
    assert "中文" in a


def test_atomic_write_replaces_and_leaves_no_temp(tmp_path: Path):
    target = tmp_path / "out" / "x.json"
    atomic_write_text(target, '{"v":1}')
    atomic_write_text(target, '{"v":2}')
    assert json.loads(target.read_text())["v"] == 2
    assert [p.name for p in target.parent.iterdir()] == ["x.json"]
