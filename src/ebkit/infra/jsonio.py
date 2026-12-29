"""确定性 JSON 输出与原子写入（规格 10.1、ARCH-10）。"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any


def canonical_dumps(data: Any, *, indent: int | None = 2) -> str:
    """稳定字段顺序、UTF-8 直出的 JSON。

    同缓存输入必须产生逐字节相同的结果（ARCH-10），因此固定 sort_keys 与分隔符。
    """
    return json.dumps(
        data,
        ensure_ascii=False,
        indent=indent,
        sort_keys=True,
        separators=(",", ": ") if indent is not None else (",", ":"),
        default=_default,
    )


def _default(obj: Any) -> Any:
    if hasattr(obj, "to_json"):
        return obj.to_json()
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, (set, frozenset, tuple)):
        return list(obj)
    raise TypeError(f"无法序列化类型：{type(obj).__name__}")


def atomic_write_text(path: Path, text: str, *, encoding: str = "utf-8") -> None:
    """同目录临时文件 + 原子替换（规格 10.1：写到临时文件后原子提交）。

    注意：此函数只用于输出目录，绝不指向源电子书文件（ARCH-01）。
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-", suffix=path.suffix)
    try:
        with os.fdopen(fd, "w", encoding=encoding, newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_jsonl(path: Path, rows: list[dict]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(r, ensure_ascii=False, sort_keys=True) for r in rows]
    atomic_write_text(path, "\n".join(lines) + ("\n" if lines else ""))
