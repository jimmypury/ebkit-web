"""PDF 读取端口（规格 4.1）。

约束：
* 所有页码为 1-based（ARCH-06）；库内部 0-based 只允许存在于适配器内部。
* 只读：实现不得以任何方式写入源文件（ARCH-01、G-01）。
"""

from __future__ import annotations

from pathlib import Path
from typing import Protocol, runtime_checkable

from ..core.models.pdfstats import PageGeometry, PageShapeStats
from ..core.outline import OutlineItem


@runtime_checkable
class PdfHandle(Protocol):
    """已打开的 PDF。使用方必须调用 close() 或用作上下文管理器。"""

    @property
    def page_count(self) -> int: ...

    @property
    def is_encrypted(self) -> bool: ...

    @property
    def needs_password(self) -> bool: ...

    @property
    def has_signature(self) -> bool | None:
        """无法判断时返回 None（G-03）。"""

    def info_dict(self) -> dict[str, str | None]: ...

    def page_geometry(self, page: int) -> PageGeometry:
        """page 为 1-based。"""

    def outline_items(self) -> list[OutlineItem] | None:
        """返回扁平化导航条目；检查失败返回 None（区别于「没有导航」的空列表）。"""

    def has_page_toc_links(self, pages: list[int]) -> bool | None:
        """指定页上是否存在内部跳转链接注释（与 Outline 独立，需求 2.2）。"""

    def page_shape_stats(self, page: int) -> PageShapeStats:
        """单页形态统计（ALG-06 输入）；解析失败必须返回 readable=False 的记录。"""

    def close(self) -> None: ...


@runtime_checkable
class PdfReader(Protocol):
    name: str

    def open(self, path: Path, password: str | None = None) -> PdfHandle: ...

    def selfcheck(self) -> dict[str, object]: ...
