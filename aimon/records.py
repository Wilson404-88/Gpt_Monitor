"""判定记录（日志目录下的 YYYYMMDD.jsonl）的增量读取、筛选、统计、导出和清理。不依赖界面，便于单独测试。"""
from __future__ import annotations

import csv
import json
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Iterable

STATUS_TEXT = {"match": "一致", "mismatch": "不一致", "unverifiable": "未比对",
               "no_response_model": "回复无模型", "error": "请求失败", "incomplete": "未完成"}
_DAY_FILE = re.compile(r"^(\d{8})\.jsonl$")
_DUMP_FILE = re.compile(r"^(\d{8})_\d{6}_.+\.json$")


def _parse_day(text: str) -> date | None:
    try:
        return datetime.strptime(text, "%Y%m%d").date()
    except ValueError:
        return None


def day_files(log_dir: str | Path) -> list[tuple[date, Path]]:
    """所有按天的记录文件，最新的在前。"""
    out = []
    try:
        for p in Path(log_dir).iterdir():
            m = _DAY_FILE.match(p.name)
            if m and (d := _parse_day(m.group(1))):
                out.append((d, p))
    except OSError:
        return []
    return sorted(out, reverse=True)


class _FileCursor:
    """记住读到哪里，每次只读新增的整行。文件变短（被清空或替换）时从头重读。"""

    def __init__(self, path: Path):
        self.path, self.pos, self.buf, self.count = path, 0, b"", 0

    def read_new(self) -> tuple[list[tuple[int, dict]], bool]:
        """返回 ([(行号, 记录)], 是否从头重读)。"""
        reset = False
        try:
            size = self.path.stat().st_size
            if size < self.pos:
                self.pos, self.buf, self.count, reset = 0, b"", 0, True
            if size == self.pos:
                return [], reset
            with open(self.path, "rb") as f:
                f.seek(self.pos)
                data = f.read()
        except OSError:
            return [], reset
        self.pos += len(data)
        lines = (self.buf + data).split(b"\n")
        self.buf = lines.pop()
        out = []
        for line in lines:
            self.count += 1
            if line.strip():
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if isinstance(rec, dict):
                    out.append((self.count, rec))
        return out, reset


# ---------------------------------------------------------------- 记录列表

class RecordStore:
    """最近的记录，最新的在前。每条带一个稳定的编号（日期:行号），界面据此只插入新增的行，保留选中和滚动位置。"""

    def __init__(self, log_dir: str | Path, limit: int = 5000):
        self.dir, self.limit = Path(log_dir), limit
        self.items: list[tuple[str, dict]] = []
        self._cursors: dict[Path, _FileCursor] = {}
        self._loaded = False

    def poll(self) -> bool:
        """读取新增的记录，有变化时返回 True。"""
        files = day_files(self.dir)
        if not self._loaded:
            self._loaded = True
            for d, p in files:
                cur = self._cursors[p] = _FileCursor(p)
                recs, _ = cur.read_new()
                self.items += [(f"{d:%Y%m%d}:{n}", r) for n, r in reversed(recs)]
                if len(self.items) >= self.limit:
                    del self.items[self.limit:]
                    break
            return bool(self.items)
        changed = False
        newest = max((c.path.name for c in self._cursors.values()), default="")
        for d, p in reversed(files):           # 旧的在前，这样新记录依次插到最前面
            if p not in self._cursors:
                if p.name < newest:
                    continue                   # 比已加载范围更早的文件：超出条数上限，不读
                self._cursors[p] = _FileCursor(p)
            recs, reset = self._cursors[p].read_new()
            prefix = f"{d:%Y%m%d}:"
            if reset:
                self.items = [x for x in self.items if not x[0].startswith(prefix)]
                changed = True
            if recs:
                self.items[:0] = [(f"{prefix}{n}", r) for n, r in reversed(recs)]
                changed = True
        if len(self.items) > self.limit:
            del self.items[self.limit:]
        return changed

    def hosts(self) -> list[str]:
        return [h for h, _ in Counter(r.get("host") or "" for _, r in self.items).most_common() if h]


def matches(rec: dict, *, status: str | None = None, host: str | None = None, text: str = "",
            since: date | None = None) -> bool:
    """记录是否符合筛选条件。text 里空格分开的每个词都要出现在站点、模型、来源、路径或说明中。"""
    if status and rec.get("status") != status:
        return False
    if host and rec.get("host") != host:
        return False
    if since and (rec.get("time") or "")[:10] < since.isoformat():
        return False
    if text.strip():
        hay = " ".join(str(x) for x in (rec.get("host"), rec.get("path"), rec.get("request_model"), rec.get("client"),
                                        rec.get("kind"), rec.get("reason"), *(rec.get("response_models") or [])) if x).lower()
        return all(w in hay for w in text.lower().split())
    return True


# ---------------------------------------------------------------- 统计

@dataclass
class Aggregate:
    status: Counter = field(default_factory=Counter)
    hosts: dict[str, Counter] = field(default_factory=dict)
    pairs: Counter = field(default_factory=Counter)          # 不一致的 (请求模型, 回复模型) → 次数
    hours: dict[int, Counter] = field(default_factory=dict)

    def add(self, rec: dict) -> None:
        st = rec.get("status") or "?"
        self.status[st] += 1
        self.hosts.setdefault(rec.get("host") or "?", Counter())[st] += 1
        if st == "mismatch":
            self.pairs[(rec.get("request_model") or "?", ", ".join(rec.get("response_models") or []) or "?")] += 1
        try:
            hour = int((rec.get("time") or "")[11:13])
        except ValueError:
            return
        self.hours.setdefault(hour, Counter())[st] += 1

    def merge(self, other: "Aggregate") -> None:
        self.status.update(other.status)
        self.pairs.update(other.pairs)
        for h, c in other.hosts.items():
            self.hosts.setdefault(h, Counter()).update(c)

    @property
    def total(self) -> int:
        return sum(self.status.values())

    @property
    def match_rate(self) -> float | None:
        """一致 / (一致 + 不一致)。没有可比对的记录时返回 None，不能显示成 0% 或 100%。"""
        n = self.status["match"] + self.status["mismatch"]
        return self.status["match"] / n if n else None


def split_counts(c: Counter) -> tuple[int, int, int]:
    """(不一致, 一致, 其他)。"""
    return c["mismatch"], c["match"], sum(c.values()) - c["mismatch"] - c["match"]


class StatsStore:
    """按天汇总。每个文件只解析新增部分，过去的日期不会重复读。"""

    def __init__(self, log_dir: str | Path):
        self.dir = Path(log_dir)
        self._days: dict[date, tuple[_FileCursor, Aggregate]] = {}

    def refresh(self, days: int, today: date | None = None) -> bool:
        today = today or date.today()
        since, changed = today - timedelta(days=days - 1), False
        for d, p in day_files(self.dir):
            if d < since:
                break
            cur, agg = self._days.get(d) or (_FileCursor(p), Aggregate())
            recs, reset = cur.read_new()
            if reset:
                agg = Aggregate()
            for _, r in recs:
                agg.add(r)
            self._days[d] = (cur, agg)
            changed = changed or reset or bool(recs)
        return changed

    def day(self, d: date) -> Aggregate:
        return self._days[d][1] if d in self._days else Aggregate()

    def series(self, days: int, today: date | None = None) -> list[tuple[str, Counter]]:
        """趋势图数据：1 天时按小时（24 项），否则按天。没有记录的时段也要有一项（值为 0）。"""
        today = today or date.today()
        if days == 1:
            hours = self.day(today).hours
            return [(f"{h:02d}:00", hours.get(h, Counter())) for h in range(24)]
        return [(f"{d:%m-%d}", self.day(d).status)
                for d in (today - timedelta(days=i) for i in range(days - 1, -1, -1))]

    def summary(self, days: int, today: date | None = None) -> Aggregate:
        today, out = today or date.today(), Aggregate()
        for i in range(days):
            out.merge(self.day(today - timedelta(days=i)))
        return out


# ---------------------------------------------------------------- 导出与清理

CSV_COLUMNS = (("time", "时间"), ("status", "结果"), ("host", "站点"), ("path", "路径"), ("kind", "接口"),
               ("request_model", "请求模型"), ("response_models", "回复模型"), ("client", "来源"),
               ("http_status", "HTTP 状态"), ("streamed", "流式"), ("duration_ms", "用时（毫秒）"), ("reason", "说明"))


def _cell(key: str, v) -> str:
    if v is None:
        return ""
    if key == "status":
        v = STATUS_TEXT.get(v, v)
    elif isinstance(v, list):
        v = ", ".join(map(str, v))
    elif isinstance(v, bool):
        v = "是" if v else "否"
    s = str(v)
    # 模型名由中转站返回，不可信：Excel 会把 = + - @ 开头的单元格当公式执行，前面加单引号变成文本
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s


def export_csv(records: Iterable[dict], path: str | Path) -> int:
    """导出为 CSV（带 BOM，Excel 直接打开中文不乱码），返回条数。"""
    n = 0
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow([title for _, title in CSV_COLUMNS])
        for r in records:
            w.writerow([_cell(k, r.get(k)) for k, _ in CSV_COLUMNS])
            n += 1
    return n


def purge(log_dir: str | Path, keep_days: int, today: date | None = None) -> list[str]:
    """删除超过 keep_days 天的记录文件和 dumps 原文，返回删掉的文件名。keep_days <= 0 表示永久保留。

    只认本工具自己的文件名格式，目录里的其他文件一律不碰。
    """
    if keep_days <= 0:
        return []
    oldest = (today or date.today()) - timedelta(days=keep_days - 1)
    removed = []
    for folder, rx in ((Path(log_dir), _DAY_FILE), (Path(log_dir) / "dumps", _DUMP_FILE)):
        if not folder.is_dir():
            continue
        for p in folder.iterdir():
            m = rx.match(p.name)
            d = _parse_day(m.group(1)) if m else None
            if d is None or d >= oldest:
                continue
            try:
                p.unlink()
                removed.append(p.name)
            except OSError:
                pass            # 正被占用：下次再删
    return removed
