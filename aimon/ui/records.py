"""记录页：搜索、筛选、排序、详情、导出、把一个对应关系设为允许。"""
from __future__ import annotations

import json
import tkinter as tk
from datetime import date, timedelta
from tkinter import filedialog, messagebox, ttk

from ..records import STATUS_TEXT, RecordStore, export_csv, matches
from .theme import STATUS_TAGS, get
from .widgets import Combo, ThemedText, card

ALL = "全部"
RANGE_DAYS = {"今天": 1, "近 7 天": 7, "近 30 天": 30, "全部时间": 0}
SHOW_LIMIT = 2000


class RecordsPage(ttk.Frame):
    COLS = (("time", "时间", 112), ("status", "结果", 78), ("host", "站点", 130), ("request_model", "请求模型", 115),
            ("response_models", "回复模型", 135))

    def __init__(self, master, app, goto):
        px = get().px
        super().__init__(master, padding=(px(22), px(16), px(22), px(16)))
        self.app = app
        self.store = RecordStore(app.cfg["log_dir"])
        self._recs: dict[str, dict] = {}
        self._sort: tuple[str, bool] | None = None      # (列, 是否倒序)；None 为默认的时间倒序
        self._search_job: str | None = None
        self._host_values: list[str] = []

        top = ttk.Frame(self)
        top.pack(fill="x")
        ttk.Label(top, text="记录", style="Title.TLabel").pack(side="left")
        self.summary = ttk.Label(top, style="Muted.TLabel")
        self.summary.pack(side="left", padx=(px(14), 0), pady=(px(4), 0))
        ttk.Button(top, text="打开日志目录", command=app.open_log_dir).pack(side="right")
        ttk.Button(top, text="导出 CSV", command=self.export).pack(side="right", padx=px(8))

        bar = ttk.Frame(self)
        bar.pack(fill="x", pady=(px(12), px(10)))
        self.search_icon = ttk.Label(bar)
        self.search_icon.pack(side="left", padx=(0, px(6)))
        self.v_text = tk.StringVar(self)
        self.search = ttk.Entry(bar, textvariable=self.v_text, width=16)
        self.search.pack(side="left", fill="x", expand=True)
        self.hint = ttk.Label(self.search, text="搜索模型、站点、来源", style="Field.TLabel", cursor="xterm")
        self.hint.bind("<Button-1>", lambda _e: self.search.focus_set())
        self._show_hint()
        self.v_text.trace_add("write", self._search_changed)
        self.c_status = Combo(bar, values=[ALL, *STATUS_TEXT.values()], width=11)
        self.c_host = Combo(bar, values=[ALL], width=17)
        self.c_range = Combo(bar, values=list(RANGE_DAYS), width=9)
        for name, c, init in (("结果", self.c_status, ALL), ("站点", self.c_host, ALL), ("时间", self.c_range, "近 7 天")):
            ttk.Label(bar, text=name, style="Muted.TLabel").pack(side="left", padx=(px(14), px(6)))
            c.set(init)
            c.pack(side="left")
            c.bind("<<ComboboxSelected>>", lambda _e: self.refill(), add="+")

        body = ttk.Frame(self)
        body.pack(fill="both", expand=True)
        self.side = card(body, "详情")
        self.side.pack(side="right", fill="y", padx=(px(10), 0))
        self.detail = ThemedText(self.side, field=False, width=28, wrap="word", cursor="arrow", spacing1=px(1))
        btns = ttk.Frame(self.side, style="Card.TFrame")
        btns.pack(side="bottom", fill="x", pady=(px(8), 0))
        self.b_allow = ttk.Button(btns, text="以后视为一致", style="Card.TButton", command=self.allow_pair)
        self.b_allow.pack(side="left")
        self.b_copy = ttk.Button(btns, text="复制 JSON", style="Card.TButton", command=self.copy_json)
        self.b_copy.pack(side="right")
        self.detail.pack(fill="both", expand=True)

        left = card(body, pad=8)
        left.pack(side="left", fill="both", expand=True)
        self.tree = ttk.Treeview(left, columns=[c[0] for c in self.COLS], show="headings", selectmode="browse")
        for key, text, w in self.COLS:
            self.tree.heading(key, text=text, anchor="w", command=lambda k=key: self.sort_by(k))
            self.tree.column(key, width=px(w), minwidth=px(50), anchor="w")
        sb = ttk.Scrollbar(left, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)
        self.tree.bind("<Configure>", self._fit_columns)
        self.tree.bind("<<TreeviewSelect>>", lambda _e: self._show_detail())
        self.menu = tk.Menu(self, tearoff=False)
        self.menu.add_command(label="以后视为一致", command=self.allow_pair)
        self.menu.add_command(label="复制 JSON", command=self.copy_json)
        self.menu.add_command(label="只看这个站点", command=self._only_host)
        self.tree.bind("<Button-3>", self._popup)
        self.retheme()
        self._show_detail()

    def _fit_columns(self, e) -> None:
        """时间和结果两列宽度固定，其余列按比例分剩下的宽度，窗口变窄时也不会有列被挤出去。"""
        px = get().px
        fixed = {"time": px(104), "status": px(80)}
        rest = max(px(200), e.width - sum(fixed.values()))
        total = sum(w for key, _, w in self.COLS if key not in fixed)
        for key, _, w in self.COLS:
            self.tree.column(key, width=fixed.get(key) or int(rest * w / total))

    # ---- 数据

    def on_show(self, status: str | None = None, host: str | None = None, text: str | None = None, days: int | None = None) -> None:
        self.store.poll()
        self._update_hosts()
        if (status, host, text, days) != (None, None, None, None):      # 从概览或通知跳过来：按给定条件重新筛选
            self.c_status.set(STATUS_TEXT.get(status or "", ALL))
            self.c_host.set(host or ALL)
            self.v_text.set(text or "")
            self.c_range.set(next((k for k, v in RANGE_DAYS.items() if v == days), "近 7 天"))
        self.refill()

    def tick(self) -> None:
        if self.store.poll():
            self._update_hosts()
            self.refill()

    def _update_hosts(self) -> None:
        vals = [ALL, *self.store.hosts()]
        if vals != self._host_values:
            self._host_values = vals
            self.c_host.configure(values=vals)

    def visible(self) -> list[tuple[str, dict]]:
        """符合当前筛选条件的记录，按当前排序。"""
        name, host, days = self.c_status.get(), self.c_host.get(), RANGE_DAYS[self.c_range.get()]
        status = next((k for k, v in STATUS_TEXT.items() if v == name), None)
        since = date.today() - timedelta(days=days - 1) if days else None
        rows = [x for x in self.store.items
                if matches(x[1], status=status, host=None if host == ALL else host, text=self.v_text.get(), since=since)]
        if self._sort:
            key, desc = self._sort
            rows.sort(key=lambda x: self._cell(key, x[1]).lower(), reverse=desc)
        return rows

    @staticmethod
    def _cell(key: str, r: dict) -> str:
        if key == "time":
            return (r.get("time") or "")[5:].replace("T", " ")
        if key == "status":
            return STATUS_TEXT.get(r.get("status"), r.get("status") or "")
        if key == "response_models":
            return ", ".join(r.get("response_models") or []) or "–"
        return str(r.get(key) or "–")

    def refill(self) -> None:
        """让表格与筛选结果一致。只在最前面多了新记录时直接插入，保留选中的行和滚动位置。"""
        rows = self.visible()
        total, bad = len(rows), sum(r.get("status") == "mismatch" for _, r in rows)
        rows = rows[:SHOW_LIMIT]
        want, have = [i for i, _ in rows], list(self.tree.get_children())
        new = len(want) - len(have)
        if have and new >= 0 and want[new:] == have:
            insert = list(reversed(rows[:new]))
            pos: int | str = 0
        else:
            sel, y = self.tree.selection(), self.tree.yview()[0]
            self.tree.delete(*have)
            insert, pos = rows, "end"
        self._recs = dict(rows)
        for iid, r in insert:
            self.tree.insert("", pos, iid=iid, tags=(r.get("status") or "",), values=[self._cell(c[0], r) for c in self.COLS])
        if pos == "end":
            if sel and sel[0] in self._recs:
                self.tree.selection_set(sel)
                self.tree.yview_moveto(y)
            else:
                self._show_detail()
        extra = f"，只显示前 {SHOW_LIMIT:,} 条" if total > SHOW_LIMIT else ""
        self.summary.configure(text=f"共 {total:,} 条，不一致 {bad:,} 条{extra}")

    def _show_hint(self) -> None:
        if self.v_text.get():
            self.hint.place_forget()
        else:
            self.hint.place(x=get().px(10), rely=0.5, anchor="w")

    def _search_changed(self, *_a) -> None:
        self._show_hint()
        if self._search_job:
            self.after_cancel(self._search_job)
        self._search_job = self.after(200, self._search_now)        # 停止输入 0.2 秒后再筛选

    def _search_now(self) -> None:
        self._search_job = None
        self.refill()

    def sort_by(self, key: str) -> None:
        if self._sort and self._sort[0] == key:
            self._sort = (key, True) if not self._sort[1] else None     # 升序 → 倒序 → 恢复默认
        else:
            self._sort = (key, False)
        for k, text, _ in self.COLS:
            mark = (" ▼" if self._sort[1] else " ▲") if self._sort and self._sort[0] == k else ""
            self.tree.heading(k, text=text + mark)
        self.refill()

    # ---- 详情与操作

    def selected(self) -> dict | None:
        sel = self.tree.selection()
        return self._recs.get(sel[0]) if sel else None

    def _show_detail(self) -> None:
        r, d = self.selected(), self.detail
        d.configure(state="normal")
        d.delete("1.0", "end")
        if r is None:
            d.insert("end", "选中一条记录查看详情", "label")
        else:
            ms = r.get("duration_ms")
            for name, value, tag in (
                    ("结果", self._cell("status", r), r.get("status")), ("说明", r.get("reason"), None),
                    ("请求模型", r.get("request_model") or "–", None), ("回复模型", self._cell("response_models", r), None),
                    ("时间", (r.get("time") or "").replace("T", " "), None), ("站点", r.get("host"), None), ("路径", r.get("path"), None),
                    ("接口", r.get("kind"), None), ("来源", r.get("client"), None), ("HTTP 状态", r.get("http_status"), None),
                    ("用时", f"{ms / 1000:.1f} 秒" + ("（流式）" if r.get("streamed") else "") if isinstance(ms, (int, float)) else None, None)):
                if value:
                    d.insert("end", name + "\n", "label")
                    d.insert("end", f"{value}\n", ("value", f"st_{tag}"))
        d.configure(state="disabled")
        self.b_copy.state(["!disabled" if r else "disabled"])
        self.b_allow.state(["!disabled" if r and r.get("status") == "mismatch" else "disabled"])

    def copy_json(self) -> None:
        if r := self.selected():
            self.clipboard_clear()
            self.clipboard_append(json.dumps(r, ensure_ascii=False, indent=2))

    def allow_pair(self) -> None:
        r = self.selected()
        if not r or r.get("status") != "mismatch":
            return
        req, resp = r["request_model"], [m for m in r["response_models"] if m != r["request_model"]]
        if messagebox.askyesno("AI Monitor", f"以后请求 {req}、回复 {', '.join(resp)} 时判为「一致」，不再通知。\n\n"
                                             "已有的记录不变。可以在「设置 → 判定规则」里撤销。要继续吗？", parent=self):
            self.app.allow_pair(req, resp)

    def _only_host(self) -> None:
        if r := self.selected():
            self.c_host.set(r.get("host") or ALL)
            self.refill()

    def _popup(self, e) -> None:
        if iid := self.tree.identify_row(e.y):
            self.tree.selection_set(iid)
            self.tree.update_idletasks()
            r = self._recs.get(iid) or {}
            self.menu.entryconfigure(0, state="normal" if r.get("status") == "mismatch" else "disabled")
            self.menu.tk_popup(e.x_root, e.y_root)

    def export(self) -> None:
        rows = self.visible()
        if not rows:
            messagebox.showinfo("AI Monitor", "当前筛选条件下没有记录", parent=self)
            return
        path = filedialog.asksaveasfilename(parent=self, defaultextension=".csv", filetypes=[("CSV 表格", "*.csv")],
                                            initialfile=f"AIMonitor_{date.today():%Y%m%d}.csv")
        if path:
            self.export_to(path)

    def export_to(self, path: str) -> None:
        try:
            n = export_csv((r for _, r in self.visible()), path)
        except OSError as e:
            messagebox.showerror("AI Monitor", f"导出失败：{e}", parent=self)
            return
        self.summary.configure(text=f"已导出 {n:,} 条到 {path}")

    def retheme(self) -> None:
        t = get()
        p = t.p
        self.search_icon.configure(image=t.icon("search", "muted", 14))
        for st, (fg, bg) in STATUS_TAGS.items():
            self.tree.tag_configure(st, foreground=getattr(p, fg), background=getattr(p, bg) if bg else p.card)
        self.detail.tag_configure("label", foreground=p.muted, font="AMSmall", spacing1=t.px(5))
        self.detail.tag_configure("value", foreground=p.text)
        for st, color in (("mismatch", p.bad_text), ("match", p.good_text), ("no_response_model", p.warn_text)):
            self.detail.tag_configure(f"st_{st}", foreground=color, font="AMHead")
        self.menu.configure(background=p.card, foreground=p.text, activebackground=p.select, activeforeground=p.text,
                            disabledforeground=p.other, borderwidth=0)
