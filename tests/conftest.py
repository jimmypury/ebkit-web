"""pytest 共享 fixture。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
for p in (str(SRC), str(ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from tests.fixtures.build import build_all  # noqa: E402


@pytest.fixture(scope="session")
def samples(tmp_path_factory) -> dict:
    """整套合成样本（会话级生成一次）。"""
    target = tmp_path_factory.mktemp("samples")
    return build_all(target)


@pytest.fixture(scope="session")
def sample_dir(samples) -> Path:
    any_path = next(iter(samples.values()))[0]
    return any_path.parent


@pytest.fixture(scope="session")
def real_pdf_dir() -> Path | None:
    """真实样本目录（存在时用于集成校验，只读）。"""
    d = ROOT / "pdfs"
    return d if d.is_dir() else None
