"""内容身份（规格 ALG-05 单文件部分）。

* 分块读取（默认 8 MiB），大文件不整体载入内存（需求 4.4、13.2）。
* `resource_id = "file:sha256:<hex>"`，路径与文件名不参与内容身份。
* 快速检查三元组 `(size, mtime_ns, file_id)` 只能表示“未发现变化”。
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path

CHUNK_BYTES = 8 * 1024 * 1024
IDSPEC_PREFIX_FILE = "file:sha256:"


@dataclass(frozen=True, slots=True)
class FastStat:
    size: int
    mtime_ns: int
    file_id: str | None

    def to_json(self) -> dict:
        return {"size": self.size, "mtime_ns": self.mtime_ns, "file_id": self.file_id}


def fast_stat(path: Path) -> FastStat:
    st = os.stat(path)
    file_id = f"{st.st_dev}:{st.st_ino}" if st.st_ino else None
    return FastStat(size=st.st_size, mtime_ns=st.st_mtime_ns, file_id=file_id)


def sha256_file(path: Path, *, chunk_bytes: int = CHUNK_BYTES) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:  # 只读（ARCH-01）
        while True:
            block = fh.read(chunk_bytes)
            if not block:
                break
            h.update(block)
    return h.hexdigest()


def file_resource_id(digest: str) -> str:
    return f"{IDSPEC_PREFIX_FILE}{digest}"


def short_id(resource_id: str, length: int = 12) -> str:
    """产物命名用的短 ID（规格 6.2）。"""
    digest = resource_id.split(":")[-1]
    return digest[:length]
