"""概览页：运行状态、检测范围开关、统计数字、趋势图、不一致的对应关系、按站点汇总。"""
from __future__ import annotations

import threading
import tkinter as tk
from tkinter import ttk

from ..records import StatsStore
from .theme import get
from .widgets import Legend, Para, TrendChart, card, switch_row, table

RANGES = ((1, "今天"), (7, "7 天"), (30, "30 天"))


class OverviewPage(ttk.Frame):
    def __init__(self, master, app, goto):
        px = get().px
        super().__init__(master, padding=(px(22), px(16), px(22), px(16)))
        self.app, self.goto = app, goto
        self.stats = StatsStore(app.cfg["log_dir"])
        self._lock = threading.Lock()
        self._loading = False
        self._shown: tuple | None = None
        self.days = tk.IntVar(self, 1)

        top = ttk.Frame(self)
        top.pack(fill="x")
        ttk.Label(top, text="概览", style="Title.TLabel").pack(side="left")
        self.pause_btn = ttk.Button(top, compound="left", command=app.toggle_pause)
        self.pause_btn.pack(side="right")
        self.state_icon = ttk.Label(top)
        self.state_icon.pack(side="left", padx=(px(16), px(5)))
        self.state = ttk.Label(top, style="Muted.TLabel")
        self.state.pack(side="left")

        self.banner_box = ttk.Frame(self)           # 没有横幅时高度为 0
        self.banner_box.pack(fill="x")
        self._banner: tuple | None = None

        row = ttk.Frame(self)
        row.pack(fill="x", pady=(px(12), 0))
        row.columnconfigure((0, 1), weight=1, uniform="a")
        scope = card(row, "检测范围")
        scope.grid(row=0, column=0, sticky="nsew", padx=(0, px(6)))
        self.v = {k: tk.BooleanVar(self) for k in ("set_system_proxy", "cli_env", "toast")}
        self.switches = [
            switch_row(scope, "浏览器和桌面应用", "把系统代理指向本工具，退出时恢复", self.v["set_system_proxy"],
                       lambda: app.apply_setting({"set_system_proxy": self.v["set_system_proxy"].get()}), 330),
            switch_row(scope, "命令行工具（含 Codex、VS Code 扩展）", "之后新开的终端和程序生效，VS Code 需重新加载窗口", self.v["cli_env"],
                       lambda: app.apply_setting({"cli_env": self.v["cli_env"].get()}), 330),
            switch_row(scope, "模型不一致时通知", "", self.v["toast"],
                       lambda: app.apply_setting({"notify": {"toast": self.v["toast"].get()}}), 330)]
        info = card(row, "运行状态")
        info.grid(row=0, column=1, sticky="nsew", padx=(px(6), 0))
        self.info: dict[str, Para] = {}
        grid = ttk.Frame(info, style="Card.TFrame")
        grid.pack(fill="x")
        grid.columnconfigure(1, weight=1)
        for i, (key, name) in enumerate((("listen", "监听地址"), ("upstream", "上游代理"), ("cert", "根证书"), ("hosts", "监控域名"),
                                         ("last", "最近一条"))):
            ttk.Label(grid, text=name, style="Card.Muted.TLabel").grid(row=i, column=0, sticky="nw", pady=px(3.5), padx=(0, px(14)))
            self.info[key] = Para(grid, width=240, style="Card.TLabel")
            self.info[key].grid(row=i, column=1, sticky="ew", pady=px(3.5))

        bar = ttk.Frame(self)
        bar.pack(fill="x", pady=(px(14), px(8)))
        ttk.Label(bar, text="统计", style="Head.TLabel").pack(side="left", padx=(0, px(12)))
        for d, name in RANGES:
            ttk.Radiobutton(bar, text=name, value=d, variable=self.days, style="Seg.Toolbutton",
                            command=self.reload).pack(side="left", padx=(0, px(4)))

        tiles = ttk.Frame(self)
        tiles.pack(fill="x")
        self.tiles: dict[str, ttk.Label] = {}
        for i, (key, name) in enumerate((("total", "检查次数"), ("mismatch", "不一致"), ("rate", "一致率"), ("other", "未比对 / 失败 / 其他"))):
            tiles.columnconfigure(i, weight=1, uniform="t")
            c = card(tiles, pad=11)
            c.grid(row=0, column=i, sticky="nsew", padx=(0 if i == 0 else px(5), 0 if i == 3 else px(5)))
            ttk.Label(c, text=name, style="Card.Small.TLabel").pack(anchor="w")
            self.tiles[key] = ttk.Label(c, text="–", style="Card.Num.TLabel")
            self.tiles[key].pack(anchor="w")

        # 趋势图占用剩余空间；窗口太矮、放不下全部内容时先收起下面两个表格（见 _fit）
        self.chart_card = chart = card(self)
        chart.pack(fill="both", expand=True, pady=(px(10), 0))
        head = ttk.Frame(chart, style="Card.TFrame")
        head.pack(fill="x", pady=(0, px(4)))
        self.chart_title = ttk.Label(head, style="Card.Head.TLabel")
        self.chart_title.pack(side="left")
        Legend(head).pack(side="right")
        self.chart = TrendChart(chart, 90)
        self.chart.pack(fill="both", expand=True)

        self.low = low = ttk.Frame(self)
        low.pack(side="bottom", fill="x", pady=(px(10), 0), before=chart)
        low.columnconfigure((0, 1), weight=1, uniform="b")
        left = card(low, "不一致的对应关系")
        left.grid(row=0, column=0, sticky="nsew", padx=(0, px(6)))
        self.pairs = table(left, [("req", "请求模型", 150, "w"), ("resp", "回复模型", 170, "w"), ("n", "次数", 60, "e")], 4)
        self.pairs.pack(fill="x")
        right = card(low, "按站点")
        right.grid(row=0, column=1, sticky="nsew", padx=(px(6), 0))
        self.hosts = table(right, [("host", "站点", 190, "w"), ("n", "检查", 60, "e"), ("bad", "不一致", 64, "e"), ("rate", "一致率", 70, "e")], 4)
        self.hosts.pack(fill="x")
        self.pairs.bind("<Double-1>", self._open_pair)
        self.hosts.bind("<Double-1>", self._open_host)

        self.bind("<Configure>", lambda _e: self._fit())

    def _fit(self) -> None:
        """窗口高度不够时收起下面的两个表格，保证趋势图完整。"""
        px = get().px
        rest = [w for w in self.pack_slaves() if w is not self.low]
        need = sum(w.winfo_reqheight() for w in rest) + self.low.winfo_reqheight() + px(16 * 2 + 12 + 14 + 8 + 10 + 10)
        show = self.winfo_height() >= need
        if show != self.low.winfo_manager().startswith("pack"):
            if show:
                self.low.pack(side="bottom", fill="x", pady=(px(10), 0), before=self.chart_card)
            else:
                self.low.pack_forget()

    # ---- 更新

    def on_show(self) -> None:
        self.reload()
        self.refresh_status()

    def tick(self) -> None:
        self.reload()
        self.refresh_status()

    def reload(self) -> None:
        """在后台线程读日志（30 天的记录可能很多），读完回到界面线程更新。"""
        if self._loading:
            return
        self._loading = True
        days = self.days.get()

        def work():
            try:
                with self._lock:
                    self.stats.refresh(days)
                    result = self.stats.summary(days), self.stats.series(days)
            except Exception:
                self.app.ui(self._load_failed)
                raise                   # 由线程的异常钩子写进 tray.log
            self.app.ui(lambda: self._loaded(days, *result))
        threading.Thread(target=work, name="stats", daemon=True).start()

    def _load_failed(self) -> None:
        self._loading = False

    def _loaded(self, days: int, agg, series) -> None:
        self._loading = False
        if not self.winfo_exists():
            return
        if days != self.days.get():             # 读取期间换了范围
            self.reload()
            return
        sig = (days, agg.total, series[-1][0], len(series))
        if sig == self._shown:
            return
        self._shown = sig
        bad, rate = agg.status["mismatch"], agg.match_rate
        self.tiles["total"].configure(text=f"{agg.total:,}")
        self.tiles["mismatch"].configure(text=f"{bad:,}")
        self.tiles["rate"].configure(text="–" if rate is None else _pct(rate))
        self.tiles["other"].configure(text=f"{agg.total - bad - agg.status['match']:,}")
        self.chart_title.configure(text="每小时检查次数" if days == 1 else "每天检查次数")
        self.chart.set_data(series)
        self.pairs.delete(*self.pairs.get_children())
        for (req, resp), n in agg.pairs.most_common(20):
            self.pairs.insert("", "end", values=(req, resp, f"{n:,}"))
        self.hosts.delete(*self.hosts.get_children())
        for host, c in sorted(agg.hosts.items(), key=lambda x: (-x[1]["mismatch"], -sum(x[1].values()))):
            n = c["match"] + c["mismatch"]
            self.hosts.insert("", "end", values=(host, f"{sum(c.values()):,}", f"{c['mismatch']:,}", _pct(c["match"] / n) if n else "–"))

    def refresh_status(self) -> None:
        app, t = self.app, get()
        s, cfg = app.service.status(), app.cfg
        busy = app.busy
        state = "busy" if busy else ("ok" if s["running"] else "stop")
        color = {"busy": "muted", "ok": "good_text", "stop": "bad_text"}[state]
        self.state_icon.configure(image=t.icon({"busy": "info", "ok": "ok", "stop": "pause"}[state], color, 13))
        self.state.configure(text=busy or ("正在监控" if s["running"] else "已停止"))
        self.pause_btn.configure(text=" 暂停监控" if s["running"] else " 开始监控", image=t.icon("pause" if s["running"] else "play", "text", 12))
        self.pause_btn.state(["disabled" if busy else "!disabled"])
        for k, v in (("set_system_proxy", cfg["set_system_proxy"]), ("cli_env", cfg["cli_env"]), ("toast", cfg["notify"]["toast"])):
            if not busy and self.v[k].get() != bool(v):
                self.v[k].set(bool(v))
        for w in self.switches:
            w.state(["disabled" if busy else "!disabled"])
        up = s["upstream"] or "直连"
        if s["upstream_fallback"]:
            up = f"临时直连（{s['upstream_fallback'].split('://')[-1]} 连不上）"
        self.info["listen"].configure(text=s["listen"])
        self.info["upstream"].configure(text=up.split("://")[-1] if s["running"] else "–")
        self.info["cert"].configure(text="已安装" if app.cert_ok else "未安装", style="Card.TLabel" if app.cert_ok else "Card.Bad.TLabel")
        hosts = cfg["intercept_hosts"]
        self.info["hosts"].configure(text="、".join(hosts[:2]) + (f" 等 {len(hosts)} 个" if len(hosts) > 2 else ""))
        last = app.last_record
        self.info["last"].configure(text=f"{last['time'][11:16]}  {last.get('request_model') or '–'}（{last.get('host')}）" if last else "今天还没有记录")
        self._set_banner(self._pick_banner(s))

    def _pick_banner(self, s: dict) -> tuple | None:
        app = self.app
        if not app.cert_ok:
            return "Bad", "还没有安装根证书，浏览器访问 ChatGPT 会报证书错误", "安装根证书", app.show_cert_guide
        if app.busy:
            return None
        if not s["running"]:
            return ("Bad", s["last_error"], "连接自检", lambda: self.goto("health")) if s["last_error"] else None
        if s["gave_up"]:
            return ("Warn", "系统代理被其他程序反复改回，浏览器的流量没有经过监控。请关闭代理软件里的「系统代理守卫」", "重新接管",
                    app.retake_sysproxy)
        if s["upstream_fallback"] or s["upstream_down"]:
            return "Warn", f"上游代理 {s['upstream_fallback'] or s['upstream']} 连不上，代理软件可能已经退出", "连接自检", lambda: self.goto("health")
        return None

    def _set_banner(self, b: tuple | None) -> None:
        if (b and b[:3]) == self._banner:
            return
        self._banner = b and b[:3]
        px = get().px
        for w in self.banner_box.winfo_children():
            w.destroy()
        if b is None:
            self.banner_box.configure(height=1)      # 子控件删光后 pack 不会自动收缩
            self.after_idle(self._fit)
            return
        kind, text, btn, cmd = b
        f = ttk.Frame(self.banner_box, style=f"{kind}Banner.TFrame", padding=(px(12), px(8)))
        f.pack(fill="x", pady=(px(12), 0))
        ttk.Label(f, image=get().icon("warn", "bad_text" if kind == "Bad" else "warn_text"), style=f"{kind}Banner.TLabel").pack(side="left", padx=(0, px(8)))
        ttk.Button(f, text=btn, style=f"{kind}Banner.TButton", command=cmd).pack(side="right", padx=(px(12), 0))
        Para(f, text, 420, style=f"{kind}Banner.TLabel").pack(side="left", fill="x", expand=True)
        self.after_idle(self._fit)

    def retheme(self) -> None:
        self._banner = ()           # 图标要按新颜色重画
        self.refresh_status()

    # ---- 跳到记录页

    def _open_pair(self, _e) -> None:
        if sel := self.pairs.selection():
            req, resp, _ = self.pairs.item(sel[0], "values")
            self.goto("records", status="mismatch", text=f"{req} {resp.replace(',', '')}", days=self.days.get())

    def _open_host(self, _e) -> None:
        if sel := self.hosts.selection():
            self.goto("records", host=self.hosts.item(sel[0], "values")[0], days=self.days.get())


def _pct(v: float) -> str:
    """不是全部一致时不能四舍五入成 100%。"""
    if v in (0, 1):
        return f"{v:.0%}"
    return f"{min(v, 0.999):.1%}"
