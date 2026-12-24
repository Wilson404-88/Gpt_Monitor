"""主窗口：左侧导航，右侧是概览 / 记录 / 连接自检 / 设置四个页面。"""
from __future__ import annotations

import tkinter as tk
from tkinter import messagebox, ttk

from .. import __version__
from .health import HealthPage
from .overview import OverviewPage
from .records import RecordsPage
from .settings import SettingsPage
from .theme import dress_window, get
from .widgets import raise_window

PAGES = (("overview", "概览", OverviewPage), ("records", "记录", RecordsPage), ("health", "连接自检", HealthPage),
         ("settings", "设置", SettingsPage))


class MainWindow(tk.Toplevel):
    """app 是托盘程序（TrayApp），页面通过它读状态、改设置。页面在第一次打开时才创建。"""

    TICK_MS = 1500

    def __init__(self, master: tk.Misc, app):
        super().__init__(master)
        self.withdraw()
        self.app = app
        self.title("AI Monitor")
        t = get()
        px = t.px
        w = min(px(1080), int(self.winfo_screenwidth() * 0.95))
        h = min(px(820), int(self.winfo_screenheight() * 0.88))
        self.geometry(f"{w}x{h}+{(self.winfo_screenwidth() - w) // 2}+{(self.winfo_screenheight() - h) // 3}")
        self.minsize(min(px(960), w), min(px(620), h))

        side = ttk.Frame(self, style="Side.TFrame", padding=(px(10), px(16)))
        side.pack(side="left", fill="y")
        ttk.Label(side, text="AI Monitor", style="Side.Head.TLabel").pack(anchor="w", padx=px(10), pady=(0, px(12)))
        self.page = tk.StringVar(self, "")
        self.nav: dict[str, ttk.Radiobutton] = {}
        for key, name, _cls in PAGES:
            b = ttk.Radiobutton(side, text="  " + name, value=key, variable=self.page, style="Nav.Toolbutton", compound="left",
                                width=11, command=lambda k=key: self.goto(k))
            b.pack(fill="x", pady=px(2))
            self.nav[key] = b
        ttk.Label(side, text=f"版本 {__version__}", style="Side.Small.TLabel").pack(side="bottom", anchor="w", padx=px(10))
        self.body = ttk.Frame(self)
        self.body.pack(side="left", fill="both", expand=True)
        self.pages: dict[str, ttk.Frame] = {}
        self.current: str | None = None

        self._paint_nav()
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.bind("<<ThemeChanged>>", lambda e: self.retheme() if e.widget is self else None)
        self.bind("<F5>", lambda _e: self.tick())
        self._tick_loop()

    def goto(self, key: str, **kw) -> None:
        cls = next(c for k, _, c in PAGES if k == key)
        if key not in self.pages:
            self.pages[key] = cls(self.body, self.app, self.goto)
        if self.current and self.current != key:
            self.pages[self.current].pack_forget()
        self.current = key
        self.page.set(key)
        self.pages[key].pack(fill="both", expand=True)
        self.pages[key].on_show(**kw)
        self._paint_nav()

    def tick(self) -> None:
        if self.current:
            self.pages[self.current].tick()

    def _tick_loop(self) -> None:
        if not self.winfo_exists():
            return
        try:
            if self.state() != "iconic":        # 最小化时不刷新
                self.tick()
        finally:
            self.after(self.TICK_MS, self._tick_loop)

    def _paint_nav(self) -> None:
        t = get()
        for k, b in self.nav.items():
            b.configure(image=t.icon(k, "accent" if k == self.current else "muted", 16))

    def retheme(self) -> None:
        self._paint_nav()
        for p in self.pages.values():
            p.retheme()

    def close(self) -> None:
        s = self.pages.get("settings")
        if s is not None and s.dirty():
            ans = messagebox.askyesnocancel("AI Monitor", "设置有改动还没保存，要保存吗？", parent=self)
            if ans is None or (ans and not s.save()):
                return
        self.destroy()

    def show(self) -> None:
        dress_window(self)
        raise_window(self)
