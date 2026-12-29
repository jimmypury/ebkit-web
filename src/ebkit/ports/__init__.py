"""端口定义（规格 4 章）。领域与应用层只依赖这些 Protocol。"""

from __future__ import annotations

from .pdf import PdfHandle, PdfReader
from .recognition import OcrEngine, VisionModel

__all__ = ["OcrEngine", "PdfHandle", "PdfReader", "VisionModel"]
