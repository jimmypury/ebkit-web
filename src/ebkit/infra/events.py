"""结构化事件与人类日志（规格 6.9、10.3）。

两路输出，同一份事件：
* `events.jsonl` —— 每行一个 JSON 事件，字段固定，供外部编排消费；
* `run.log`      —— 人类可读行，含 run_id / 阶段 / 资源 / 错误码 / 可恢复性。

安全约束（SEC-05）：写出前经 `redact()` 过滤疑似密钥字段，密码/令牌不得落盘。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TextIO

SEVERITIES = ("DEBUG", "INFO", "WARN", "ERROR")

#: 需要脱敏的键名片段（大小写不敏感）
_SECRET_HINTS = ("password", "passwd", "secret", "token", "api_key", "apikey", "authorization")

_REDACTED = "***"


def redact(value: Any) -> Any:
    """递归脱敏：命中敏感键名的值一律替换，不改变结构。"""
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if any(h in str(k).lower() for h in _SECRET_HINTS):
                out[k] = _REDACTED
            else:
                out[k] = redact(v)
        return out
    if isinstance(value, (list, tuple)):
        return [redact(v) for v in value]
    return value


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="milliseconds")


@dataclass
class Event:
    seq: int
    ts: str
    run_id: str
    severity: str
    code: str
    stage: str
    message: str
    resource_id: str | None = None
    path: str | None = None
    recoverable: bool | None = None
    detail: dict = field(default_factory=dict)

    def to_json(self) -> dict:
        return {
            "seq": self.seq,
            "ts": self.ts,
            "run_id": self.run_id,
            "severity": self.severity,
            "code": self.code,
            "stage": self.stage,
            "resource_id": self.resource_id,
            "path": self.path,
            "recoverable": self.recoverable,
            "message": self.message,
            "detail": redact(self.detail),
        }

    def to_log_line(self) -> str:
        rid = (self.resource_id or "-")
        if rid.startswith("file:sha256:"):
            rid = rid.split(":")[-1][:12]
        parts = [
            self.ts,
            f"{self.severity:<5}",
            f"run={self.run_id}",
            f"stage={self.stage}",
            f"res={rid}",
        ]
        if self.code:
            parts.append(f"code={self.code}")
        line = " ".join(parts) + f"  {self.message}"
        if self.recoverable is not None:
            line += f"  [{'可恢复' if self.recoverable else '不可恢复'}]"
        return line


class EventSink:
    """把事件同时写入 events.jsonl 与 run.log；未配置目录时只在内存中保留。"""

    def __init__(
        self,
        run_id: str,
        output_dir: Path | None = None,
        *,
        keep_in_memory: bool = True,
        min_log_severity: str = "INFO",
    ):
        self.run_id = run_id
        self.output_dir = Path(output_dir) if output_dir else None
        self.keep_in_memory = keep_in_memory
        self.min_log_severity = min_log_severity
        self.events: list[Event] = []
        self._seq = 0
        self._jsonl: TextIO | None = None
        self._log: TextIO | None = None
        if self.output_dir:
            self.output_dir.mkdir(parents=True, exist_ok=True)
            self._jsonl = open(self.output_dir / "events.jsonl", "w", encoding="utf-8", newline="\n")
            self._log = open(self.output_dir / "run.log", "w", encoding="utf-8", newline="\n")

    # ------------------------------------------------------------------ 写入
    def emit(
        self,
        code: str,
        message: str,
        *,
        stage: str = "-",
        severity: str = "INFO",
        resource_id: str | None = None,
        path: str | None = None,
        recoverable: bool | None = None,
        detail: dict | None = None,
    ) -> Event:
        if severity not in SEVERITIES:
            raise ValueError(f"未知严重级别：{severity}")
        self._seq += 1
        ev = Event(
            seq=self._seq,
            ts=now_iso(),
            run_id=self.run_id,
            severity=severity,
            code=code,
            stage=stage,
            message=message,
            resource_id=resource_id,
            path=path,
            recoverable=recoverable,
            detail=detail or {},
        )
        if self.keep_in_memory:
            self.events.append(ev)
        if self._jsonl:
            # 行原子：单次 write + flush，便于中断后对账（规格 10.3）
            self._jsonl.write(json.dumps(ev.to_json(), ensure_ascii=False, sort_keys=True) + "\n")
            self._jsonl.flush()
        if self._log and SEVERITIES.index(severity) >= SEVERITIES.index(self.min_log_severity):
            self._log.write(ev.to_log_line() + "\n")
            self._log.flush()
        return ev

    def info(self, code: str, message: str, **kw) -> Event:
        return self.emit(code, message, severity="INFO", **kw)

    def warn(self, code: str, message: str, **kw) -> Event:
        return self.emit(code, message, severity="WARN", **kw)

    def error(self, code: str, message: str, **kw) -> Event:
        return self.emit(code, message, severity="ERROR", **kw)

    # ------------------------------------------------------------------ 生命周期
    def counts_by_severity(self) -> dict[str, int]:
        out = {s: 0 for s in SEVERITIES}
        for ev in self.events:
            out[ev.severity] += 1
        return {k: v for k, v in out.items() if v}

    def close(self) -> None:
        for fh in (self._jsonl, self._log):
            if fh:
                try:
                    fh.flush()
                    os.fsync(fh.fileno())
                except OSError:  # pragma: no cover
                    pass
                fh.close()
        self._jsonl = None
        self._log = None

    def __enter__(self) -> "EventSink":
        return self

    def __exit__(self, *exc: Any) -> bool:
        self.close()
        return False
