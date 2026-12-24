"""设置页。检测范围和通知的开关在概览页；这里改完要点「保存」才生效。"""
from __future__ import annotations

import copy
import re
import threading
import tkinter as tk
import webbrowser
from tkinter import messagebox, ttk

from .. import __version__, updater
from ..config import DEFAULTS
from ..service import normalize_host_entry
from .theme import get
from .widgets import Combo, Para, ThemedList, ThemedText, card, switch_row

THEMES = {"system": "跟随系统", "light": "浅色", "dark": "深色"}


class InvalidInput(ValueError):
    pass


def diff(old: dict, new: dict) -> dict:
    """new 相对 old 改动过的键（嵌套字典逐层比较）。只保存改过的项，避免把别处刚改的设置写回旧值。"""
    out = {}
    for k, v in new.items():
        if isinstance(v, dict) and isinstance(old.get(k), dict) and k != "aliases":
            if d := diff(old[k], v):
                out[k] = d
        elif old.get(k) != v:
            out[k] = v
    return out


def parse_aliases(text: str) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for i, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        if "=" not in line:
            raise InvalidInput(f"对应关系第 {i} 行缺少 =")
        k, v = line.split("=", 1)
        vals = [x.strip() for x in v.split(",") if x.strip()]
        if not k.strip() or not vals:
            raise InvalidInput(f"对应关系第 {i} 行的 = 两边都要填写模型名")
        out[k.strip()] = vals
    return out


def _int(text: str, name: str, low: int, high: int) -> int:
    try:
        v = int(text.strip())
    except ValueError:
        v = low - 1
    if not low <= v <= high:
        raise InvalidInput(f"{name}应为 {low}–{high} 的整数")
    return v


class SettingsPage(ttk.Frame):
    TABS = ("常规", "监控域名", "判定规则", "通知与日志", "外观与关于")

    def __init__(self, master, app, goto):
        px = get().px
        super().__init__(master, padding=(px(22), px(16), px(22), px(16)))
        self.app = app
        self.loaded: dict = {}
        top = ttk.Frame(self)
        top.pack(fill="x")
        ttk.Label(top, text="设置", style="Title.TLabel").pack(side="left")
        self.b_save = ttk.Button(top, text="保存", style="Accent.TButton", command=self.save)
        self.b_save.pack(side="right")
        self.b_undo = ttk.Button(top, text="放弃改动", command=self.load)
        self.b_undo.pack(side="right", padx=px(8))
        self.note = ttk.Label(top, style="Muted.TLabel")
        self.note.pack(side="right", padx=px(6))

        bar = ttk.Frame(self)
        bar.pack(fill="x", pady=(px(10), px(12)))
        self.tab = tk.IntVar(self, 0)
        for i, name in enumerate(self.TABS):
            ttk.Radiobutton(bar, text=name, value=i, variable=self.tab, style="Seg.Toolbutton",
                            command=self.show_tab).pack(side="left", padx=(0, px(4)))
        self.v = {k: tk.BooleanVar(self) for k in ("keep", "auto", "snap", "claude", "popup", "missing", "dump", "debug")}
        self.s = {k: tk.StringVar(self) for k in ("up", "auth", "port", "newhost", "unv", "pat", "dedupe", "keep_days")}
        self.v_mode = tk.StringVar(self)
        self.pages = [f() for f in (self._general, self._hosts, self._rules, self._notify, self._about)]
        self.show_tab()

    def show_tab(self) -> None:
        for i, p in enumerate(self.pages):
            p.pack_forget() if i != self.tab.get() else p.pack(fill="both", expand=True)

    # ---- 各分页

    def _page(self) -> ttk.Frame:
        return ttk.Frame(self)

    def _general(self) -> ttk.Frame:
        px, f = get().px, self._page()
        c = card(f, "启动与接管")
        c.pack(fill="x")
        switch_row(c, "开机自动启动", "登录 Windows 后在后台运行，图标在任务栏右下角", self.v["auto"])
        switch_row(c, "系统代理被改掉后自动重新接管", "在 Clash 里开关系统代理时，自动跟随新的上游并继续监控", self.v["keep"])
        c = card(f, "上游代理")
        c.pack(fill="x", pady=(px(10), 0))
        ttk.Label(c, text="本工具自己上网时走哪里", style="Card.Small.TLabel").pack(anchor="w", pady=(0, px(4)))
        for value, text in (("auto", "自动：跟随系统代理（如 Clash），其次是 HTTPS_PROXY 环境变量"), ("none", "直连"), ("custom", "指定代理")):
            ttk.Radiobutton(c, text=text, value=value, variable=self.v_mode, style="Card.TRadiobutton").pack(anchor="w", pady=px(1))
        row = ttk.Frame(c, style="Card.TFrame")
        row.pack(fill="x", pady=(px(6), 0))
        ttk.Label(row, text="地址", style="Card.Muted.TLabel").pack(side="left", padx=(px(24), px(8)))
        self.e_up = ttk.Entry(row, textvariable=self.s["up"], width=28)
        self.e_up.pack(side="left")
        ttk.Label(row, text="账号:密码（可不填）", style="Card.Muted.TLabel").pack(side="left", padx=(px(18), px(8)))
        self.e_auth = ttk.Entry(row, textvariable=self.s["auth"], width=22, show="•")
        self.e_auth.pack(side="left")
        self.v_mode.trace_add("write", lambda *_a: self.e_up.state(["!disabled" if self.v_mode.get() == "custom" else "disabled"]))
        c = card(f, "监听端口与根证书")
        c.pack(fill="x", pady=(px(10), 0))
        row = ttk.Frame(c, style="Card.TFrame")
        row.pack(fill="x")
        ttk.Label(row, text="监听端口", style="Card.TLabel").pack(side="left", padx=(0, px(10)))
        ttk.Entry(row, textvariable=self.s["port"], width=8).pack(side="left")
        ttk.Button(row, text="卸载证书", style="Card.TButton", command=self._uninstall_cert).pack(side="right")
        ttk.Button(row, text="安装 / 查看说明", style="Card.TButton", command=self.app.show_cert_guide).pack(side="right", padx=px(8))
        self.cert_label = ttk.Label(row, style="Card.TLabel")
        self.cert_label.pack(side="right", padx=px(8))
        return f

    def _hosts(self) -> ttk.Frame:
        px, f = get().px, self._page()
        c = card(f, "监控域名")
        c.pack(fill="both", expand=True)
        Para(c, style="Card.Muted.TLabel", width=600,
             text="只解密检查这些域名的 HTTPS 流量。用第三方中转站时把它的域名加进来，可以直接粘贴接口地址，例如 https://api.example.com/v1；"
                  "*.example.com 表示所有子域名。").pack(fill="x", pady=(0, px(8)))
        add = ttk.Frame(c, style="Card.TFrame")
        add.pack(fill="x")
        self.e_host = ttk.Entry(add, textvariable=self.s["newhost"])
        self.e_host.pack(side="left", fill="x", expand=True)
        self.e_host.bind("<Return>", lambda _e: self.host_add())
        ttk.Button(add, text="添加", style="Card.TButton", command=self.host_add).pack(side="left", padx=(px(8), 0))
        side = ttk.Frame(c, style="Card.TFrame")
        side.pack(side="bottom", fill="x", pady=(px(8), 0))
        ttk.Button(side, text="删除选中", style="Card.TButton", command=self._host_del).pack(side="left")
        ttk.Button(side, text="恢复默认", style="Card.TButton", command=lambda: self._set_hosts(DEFAULTS["intercept_hosts"])).pack(side="left", padx=px(8))
        self.hosts = ThemedList(c, height=8, selectmode="extended")
        self.hosts.pack(fill="both", expand=True, pady=(px(8), 0))
        return f

    def _rules(self) -> ttk.Frame:
        px, f = get().px, self._page()
        c = card(f, "检查哪些模型")
        c.pack(fill="x")
        switch_row(c, "同时检查 Claude 模型", "Anthropic Messages 接口（/v1/messages）和兼容接口里的 claude-*。官方接口需要把 api.anthropic.com 加进监控域名",
                   self.v["claude"], wrap=640)
        ttk.Label(c, text="视为 GPT 模型的名称（正则表达式）", style="Card.TLabel").pack(anchor="w", pady=(px(6), px(3)))
        ttk.Entry(c, textvariable=self.s["pat"]).pack(fill="x")
        c = card(f, "怎样算一致")
        c.pack(fill="both", expand=True, pady=(px(10), 0))
        switch_row(c, "回复带日期后缀视为一致", "例如请求 gpt-4o，回复 gpt-4o-2024-08-06", self.v["snap"])
        ttk.Label(c, text="不做比对的请求模型（由服务端自动选择，逗号分隔）", style="Card.TLabel").pack(anchor="w", pady=(px(6), px(3)))
        ttk.Entry(c, textvariable=self.s["unv"]).pack(fill="x")
        ttk.Label(c, text="额外允许的对应关系，每行一条，支持 * 通配。例如 gpt-5 = gpt-5-thinking*, gpt-5-chat",
                  style="Card.TLabel").pack(anchor="w", pady=(px(10), px(3)))
        self.t_alias = ThemedText(c, height=5, font=("Consolas", 10), padx=px(8), pady=px(6))
        self.t_alias.pack(fill="both", expand=True)
        return f

    def _notify(self) -> ttk.Frame:
        px, f = get().px, self._page()
        c = card(f, "通知")
        c.pack(fill="x")
        switch_row(c, "同时弹出需要点击确认的对话框", "系统通知之外再弹一个窗口，不会错过", self.v["popup"])
        switch_row(c, "回复里找不到模型字段时也通知", "", self.v["missing"])
        self._number(c, "同一站点、同一组模型的提醒间隔", "dedupe", "秒")
        c = card(f, "日志")
        c.pack(fill="x", pady=(px(10), 0))
        self._number(c, "判定记录保留", "keep_days", "天，0 表示永久保留。超期的记录和原文会被删除")
        switch_row(c, "保存有问题的请求与回复原文", "不一致或回复无模型时写入日志目录下的 dumps，内容包含你的对话，排查完请关闭", self.v["dump"], wrap=640)
        switch_row(c, "写调试日志", "用于排查问题，不含对话内容，每个文件最多约 6 MB", self.v["debug"])
        row = ttk.Frame(c, style="Card.TFrame")
        row.pack(fill="x", pady=(px(6), 0))
        ttk.Button(row, text="打开日志目录", style="Card.TButton", command=self.app.open_log_dir).pack(side="right")
        self.log_dir = Para(row, width=460, style="Card.Muted.TLabel")
        self.log_dir.pack(side="left", fill="x", expand=True)
        return f

    def _number(self, c, before: str, key: str, after: str) -> None:
        px = get().px
        row = ttk.Frame(c, style="Card.TFrame")
        row.pack(fill="x", pady=px(4))
        ttk.Label(row, text=before, style="Card.TLabel").pack(side="left")
        ttk.Entry(row, textvariable=self.s[key], width=6).pack(side="left", padx=px(8))
        ttk.Label(row, text=after, style="Card.Muted.TLabel").pack(side="left")

    def _about(self) -> ttk.Frame:
        px, f = get().px, self._page()
        c = card(f, "外观")
        c.pack(fill="x")
        row = ttk.Frame(c, style="Card.TFrame")
        row.pack(fill="x")
        ttk.Label(row, text="颜色主题", style="Card.TLabel").pack(side="left", padx=(0, px(10)))
        self.c_theme = Combo(row, values=list(THEMES.values()), width=10)
        self.c_theme.pack(side="left")
        c = card(f, "关于")
        c.pack(fill="x", pady=(px(10), 0))
        ttk.Label(c, text=f"AI Monitor {__version__}", style="Card.TLabel").pack(anchor="w")
        self.update_label = Para(c, "只在点「检查更新」时访问 GitHub，不会自动下载或安装。", 600, style="Card.Muted.TLabel")
        self.update_label.pack(fill="x", pady=(px(4), px(8)))
        row = ttk.Frame(c, style="Card.TFrame")
        row.pack(fill="x")
        self.b_update = ttk.Button(row, text="检查更新", style="Card.TButton", command=self.check_update)
        self.b_update.pack(side="left")
        self.b_page = ttk.Button(row, text="打开发布页", style="Card.TButton", command=lambda: webbrowser.open(self.page_url))
        self.b_page.pack(side="left", padx=px(8))
        ttk.Button(row, text="在桌面创建快捷方式", style="Card.TButton", command=self.app.make_desktop_shortcut).pack(side="left")
        self.page_url = updater.RELEASES_URL
        return f

    # ---- 域名

    def _set_hosts(self, hosts) -> None:
        self.hosts.delete(0, "end")
        for h in hosts:
            self.hosts.insert("end", h)

    def host_add(self) -> None:
        h = normalize_host_entry(self.s["newhost"].get())
        if not h:
            messagebox.showwarning("AI Monitor", "无法识别的域名", parent=self)
            return
        if h not in self.hosts.get(0, "end"):
            self.hosts.insert("end", h)
        self.s["newhost"].set("")

    def _host_del(self) -> None:
        for i in reversed(self.hosts.curselection()):
            self.hosts.delete(i)

    # ---- 载入 / 保存

    def on_show(self) -> None:
        if not self.loaded or not self.dirty():
            self.load()

    def tick(self) -> None:
        dirty = self.dirty()
        for b in (self.b_save, self.b_undo):
            b.state(["!disabled" if dirty else "disabled"])
        self.note.configure(text="有改动还没保存" if dirty else "")
        self._cert_refresh()

    def load(self) -> None:
        c = self.app.cfg
        n, r = c["notify"], c["rules"]
        for k, val in (("keep", c["keep_system_proxy"]), ("auto", self.app.autostart_get()), ("snap", r["allow_snapshot_suffix"]),
                       ("claude", c["check_claude"]), ("popup", n["popup"]), ("missing", n["on_missing_response_model"]),
                       ("dump", c["debug_dump"]), ("debug", c["debug_log"])):
            self.v[k].set(bool(val))
        up = str(c["upstream_proxy"] or "none")
        mode = {"auto": "auto", "none": "none", "direct": "none"}.get(up.lower(), "custom")
        self.s["up"].set(up if mode == "custom" else "http://127.0.0.1:7890")
        self.v_mode.set(mode)
        for k, val in (("auth", c["upstream_auth"]), ("port", c["listen_port"]), ("newhost", ""), ("pat", c["gpt_model_pattern"]),
                       ("unv", ", ".join(r["unverifiable_request_models"])), ("dedupe", n["dedupe_seconds"]),
                       ("keep_days", c["log_retention_days"])):
            self.s[k].set(str(val))
        self._set_hosts(c["intercept_hosts"])
        self.t_alias.delete("1.0", "end")
        self.t_alias.insert("1.0", "\n".join(f"{k} = {', '.join(v)}" for k, v in (r.get("aliases") or {}).items()))
        self.c_theme.set(THEMES.get(c["theme"], THEMES["system"]))
        self.log_dir.configure(text=f"日志目录：{c['log_dir']}")
        self.loaded = {"raw": self._raw(), "cfg": copy.deepcopy(c)}
        self.tick()

    def _raw(self) -> tuple:
        """界面上当前填的内容，用来判断有没有改动（不做校验）。"""
        return ({k: v.get() for k, v in self.v.items()}, {k: v.get() for k, v in self.s.items() if k != "newhost"}, self.v_mode.get(),
                self.hosts.get(0, "end"), self.t_alias.get("1.0", "end").rstrip(), self.c_theme.get())

    def dirty(self) -> bool:
        return bool(self.loaded) and self._raw() != self.loaded["raw"]

    def collect(self) -> dict:
        """校验并整理成配置。输入有误时抛 InvalidInput。"""
        v, s = self.v, self.s
        mode = self.v_mode.get()
        upstream = mode if mode != "custom" else s["up"].get().strip()
        if mode == "custom":
            if not upstream:
                raise InvalidInput("请填写上游代理的地址")
            if "://" not in upstream:
                upstream = "http://" + upstream
            if upstream.lower().startswith("socks"):
                raise InvalidInput("上游只支持 HTTP 代理（Clash 的 mixed 端口可以）")
        try:
            re.compile(s["pat"].get())
        except re.error as e:
            raise InvalidInput(f"GPT 模型的正则表达式有误：{e}") from e
        hosts = list(self.hosts.get(0, "end"))
        if not hosts:
            raise InvalidInput("监控域名不能为空")
        return {
            "keep_system_proxy": v["keep"].get(), "upstream_proxy": upstream, "upstream_auth": s["auth"].get().strip(),
            "listen_port": _int(s["port"].get(), "监听端口", 1, 65535), "intercept_hosts": hosts,
            "gpt_model_pattern": s["pat"].get(), "check_claude": v["claude"].get(),
            "rules": {"allow_snapshot_suffix": v["snap"].get(),
                      "unverifiable_request_models": [x.strip() for x in s["unv"].get().split(",") if x.strip()],
                      "aliases": parse_aliases(self.t_alias.get("1.0", "end"))},
            "notify": {"popup": v["popup"].get(), "on_missing_response_model": v["missing"].get(),
                       "dedupe_seconds": _int(s["dedupe"].get(), "提醒间隔", 0, 86400)},
            "log_retention_days": _int(s["keep_days"].get(), "记录保留天数", 0, 3650),
            "debug_dump": v["dump"].get(), "debug_log": v["debug"].get(),
            "theme": next(k for k, name in THEMES.items() if name == self.c_theme.get()),
        }

    def save(self) -> bool:
        try:
            new = self.collect()
        except InvalidInput as e:
            messagebox.showwarning("AI Monitor", str(e), parent=self)
            return False
        changes = diff(self.loaded["cfg"], new)
        keep = changes.get("log_retention_days")
        if keep and not messagebox.askyesno("AI Monitor", f"保存后会删除 {keep} 天以前的判定记录和原文，不能恢复。要继续吗？", parent=self):
            return False
        if self.v["auto"].get() != self.app.autostart_get():
            self.app.autostart_set(self.v["auto"].get())
        self.loaded = {"raw": self._raw(), "cfg": {**self.loaded["cfg"], **new}}
        if changes:
            self.app.apply_setting(changes)
        self.tick()
        return True

    # ---- 证书、更新

    def _cert_refresh(self) -> None:
        ok = self.app.cert_ok
        self.cert_label.configure(text="根证书已安装" if ok else "根证书未安装", style="Card.Good.TLabel" if ok else "Card.Bad.TLabel")

    def _uninstall_cert(self) -> None:
        if messagebox.askyesno("AI Monitor", "卸载后，监控运行期间浏览器访问 ChatGPT 会报证书错误。要继续吗？", parent=self):
            self.app.uninstall_cert()

    def check_update(self) -> None:
        self.b_update.state(["disabled"])
        self.update_label.configure(text="正在检查…")
        proxy = self.app.service.upstream if self.app.service.running else None

        def work():
            try:
                found = updater.latest(proxy)
                if found is None:
                    msg, url = "GitHub 上还没有已发布的版本。", updater.RELEASES_URL
                elif updater.is_newer(found[0], __version__):
                    msg, url = f"有新版本 {found[0]}，点「打开发布页」下载。", found[1]
                else:
                    msg, url = f"已是最新版本（GitHub 上最新为 {found[0]}）。", found[1]
            except (OSError, ValueError) as e:
                msg, url = f"检查失败：{e}", updater.RELEASES_URL
            self.app.ui(lambda: self._update_done(msg, url))
        threading.Thread(target=work, name="update", daemon=True).start()

    def _update_done(self, msg: str, url: str) -> None:
        if self.winfo_exists():
            self.page_url = url
            self.update_label.configure(text=msg)
            self.b_update.state(["!disabled"])

    def retheme(self) -> None:
        self._cert_refresh()
