"""连接自检页。"""
from __future__ import annotations

import threading
from tkinter import ttk

from .. import health
from .theme import get
from .widgets import Para, card

LOOK = {health.OK: ("ok", "good_text"), health.WARN: ("warn", "warn_text"), health.FAIL: ("fail", "bad_text"),
        health.INFO: ("info", "muted")}


class HealthPage(ttk.Frame):
    def __init__(self, master, app, goto):
        px = get().px
        super().__init__(master, padding=(px(22), px(16), px(22), px(16)))
        self.app, self.goto = app, goto
        self.checks: list[health.Check] = []
        self.running = False
        self._run_id = 0
        self._marks: list[tuple[ttk.Label, str]] = []

        top = ttk.Frame(self)
        top.pack(fill="x")
        ttk.Label(top, text="连接自检", style="Title.TLabel").pack(side="left")
        self.summary = ttk.Label(top, style="Muted.TLabel")
        self.summary.pack(side="left", padx=(px(14), 0), pady=(px(4), 0))
        self.b_run = ttk.Button(top, text="重新检测", style="Accent.TButton", command=self.run)
        self.b_run.pack(side="right")
        ttk.Button(top, text="导出诊断包", command=app.export_diag).pack(side="right", padx=px(8))
        Para(self, style="Muted.TLabel", width=640,
             text="聊天后没有记录、网页打不开时，先在这里看是哪一步出了问题。检测会经本工具访问一次 api.openai.com（不带密钥，不产生费用）。"
                  ).pack(fill="x", pady=(px(6), px(12)))
        self.list = card(self)
        self.list.pack(fill="x")

    def on_show(self) -> None:
        if not self.checks and not self.running:
            self.run()

    def tick(self) -> None:
        pass

    def run(self) -> None:
        if self.running:
            return
        self.running = True
        self._run_id += 1
        self.checks = []
        self._marks = []
        for w in self.list.winfo_children():
            w.destroy()
        self.b_run.state(["disabled"])
        self.summary.configure(text="正在检测…")
        cfg, status, me = dict(self.app.cfg), self.app.service.status(), self._run_id

        def work():
            for c in health.run_all(cfg, status):
                self.app.ui(lambda c=c: self._add(me, c))
            self.app.ui(lambda: self._done(me))
        threading.Thread(target=work, name="health", daemon=True).start()

    def _add(self, run_id: int, c: health.Check) -> None:
        if not self.winfo_exists() or run_id != self._run_id:
            return
        t, px = get(), get().px
        if self.checks:
            ttk.Frame(self.list, style="Line.TFrame", height=1).pack(fill="x", pady=px(8))
        self.checks.append(c)
        row = ttk.Frame(self.list, style="Card.TFrame")
        row.pack(fill="x")
        icon, color = LOOK[c.level]
        mark = ttk.Label(row, image=t.icon(icon, color, 15), style="Card.TLabel")
        mark.pack(side="left", anchor="n", padx=(0, px(12)), pady=(px(2), 0))
        self._marks.append((mark, c.level))
        btn = {"cert": ("安装根证书", self.app.show_cert_guide), "start": ("开始监控", self._start),
               "settings": ("打开设置", lambda: self.goto("settings"))}.get(c.action)
        if btn:
            ttk.Button(row, text=btn[0], style="Card.TButton", command=btn[1]).pack(side="right", padx=(px(12), 0))
        ttk.Label(row, text=c.title, style="Card.Head.TLabel", width=12).pack(side="left", anchor="n")
        box = ttk.Frame(row, style="Card.TFrame")
        box.pack(side="left", fill="x", expand=True)
        Para(box, c.detail, 440, style="Card.TLabel").pack(fill="x")
        if c.fix:
            Para(box, "处理：" + c.fix, 440, style="Card.Muted.TLabel").pack(fill="x", pady=(px(2), 0))

    def _start(self) -> None:
        if not self.app.service.running and self.app.busy is None:
            self.app.toggle_pause()

    def _done(self, run_id: int) -> None:
        if not self.winfo_exists() or run_id != self._run_id:
            return
        self.running = False
        self.b_run.state(["!disabled"])
        bad = sum(c.level == health.FAIL for c in self.checks)
        warn = sum(c.level == health.WARN for c in self.checks)
        self.summary.configure(text="没有发现问题" if not bad + warn else "、".join(
            x for x in (f"{bad} 项异常" if bad else "", f"{warn} 项需要注意" if warn else "") if x))

    def retheme(self) -> None:
        for mark, level in self._marks:
            icon, color = LOOK[level]
            mark.configure(image=get().icon(icon, color, 15))
