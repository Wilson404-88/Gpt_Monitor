"""读取 logs\\YYYYMMDD.jsonl：托盘程序增量读取新记录，记录窗口读取最近的记录。"""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path


class LogTail:
    """增量读取当天的日志文件。poll() 返回 (新记录, 类型)，类型：backlog=启动时已有的、new=新增、rollover=跨天后的新文件。"""

    def __init__(self, log_dir: str | Path):
        self.dir = Path(log_dir)
        self.path: Path | None = None
        self.pos = 0
        self.buf = b""

    def poll(self) -> tuple[list[dict], str]:
        path = self.dir / f"{date.today():%Y%m%d}.jsonl"
        kind = "new"
        if path != self.path:
            kind = "backlog" if self.path is None else "rollover"
            self.path, self.pos, self.buf = path, 0, b""
        if not path.exists():
            return [], kind
        try:
            size = path.stat().st_size
            if size < self.pos:
                self.pos, self.buf = 0, b""
            with open(path, "rb") as f:
                f.seek(self.pos)
                data = f.read()
        except OSError:
            return [], kind
        self.pos += len(data)
        lines = (self.buf + data).split(b"\n")
        self.buf = lines.pop()
        out = []
        for line in lines:
            if line.strip():
                try:
                    out.append(json.loads(line))
                except ValueError:
                    pass
        return out, kind


def load_recent(log_dir: str | Path, limit: int = 500) -> list[dict]:
    """最近 limit 条记录，最新的在前。"""
    files = sorted((p for p in Path(log_dir).glob("*.jsonl") if p.stem.isdigit()), reverse=True)
    out: list[dict] = []
    for f in files:
        try:
            lines = f.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in reversed(lines):
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
            if len(out) >= limit:
                return out
    return out
