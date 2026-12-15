"""托盘程序的窗口：记录查看、设置。全部在 tkinter 主线程里创建和操作。"""
from __future__ import annotations

import json
import os
import threading
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk
from typing import Callable

from .config import DEFAULTS
from .logtail import load_recent
from .service import normalize_host_entry

STATUS_TEXT = {"match": "一致", "mismatch": "不一致", "unverifiable": "未比对",
               "no_response_model": "回复无模型", "error": "请求失败", "incomplete": "未完成"}


def _raise(win: tk.Toplevel) -> None:
    win.deiconify()
    win.lift()
    win.attributes("-topmost", True)
    win.after(300, lambda: win.attributes("-topmost", False))
    win.focus_force()


# ------------------------------------------------------------------ 记录窗口

class RecordsWindow(tk.Toplevel):
    COLS = (("time", "时间", 150), ("status", "结果", 80), ("host", "站点", 170), ("request_model", "请求模型", 130),
            ("response_models", "回复模型", 170), ("client", "来源", 150), ("kind", "接口", 140))

    def __init__(self, master: tk.Misc, log_dir: str, on_open_dir: Callable[[], None]):
        super().__init__(master)
        self.title("AI Monitor - 记录")
        scale = self.winfo_fpixels("1i") / 96          # 高 DPI 屏幕下按比例放大
        self.geometry(f"{int(1100 * scale)}x{int(520 * scale)}")
        from tkinter import font as tkfont
        line = tkfont.nametofont("TkDefaultFont").metrics("linespace")
        ttk.Style(self).configure("Records.Treeview", rowheight=int(line * 1.45))
        self.log_dir = log_dir
        self.only_alert = tk.BooleanVar(value=False)
        bar = ttk.Frame(self, padding=(8, 6))
        bar.pack(fill="x")
        ttk.Checkbutton(bar, text="只看不一致 / 回复无模型", variable=self.only_alert, command=self.reload).pack(side="left")
        ttk.Button(bar, text="刷新", command=self.reload).pack(side="left", padx=6)
        ttk.Button(bar, text="打开日志目录", command=on_open_dir).pack(side="left")
        self.summary = ttk.Label(bar, text="")
        self.summary.pack(side="right")

        frame = ttk.Frame(self, padding=(8, 0, 8, 8))
        frame.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(frame, columns=[c[0] for c in self.COLS], show="headings", style="Records.Treeview")
        for key, text, w in self.COLS:
            self.tree.heading(key, text=text)
            self.tree.column(key, width=int(w * scale), minwidth=int(60 * scale), anchor="w")
        sb = ttk.Scrollbar(frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.tree.tag_configure("mismatch", background="#fde2e1")
        self.tree.tag_configure("no_response_model", background="#fff4d6")
        self.tree.tag_configure("error", foreground="#888888")
        self.tree.tag_configure("incomplete", foreground="#888888")
        self.tree.bind("<Double-1>", self._detail)
        self._records: dict[str, dict] = {}
        self._sig = None
        self.reload()
        self._auto()

    def _auto(self) -> None:
        try:
            if self.winfo_exists():
                self.reload(quiet=True)
                self.after(2000, self._auto)
        except tk.TclError:
            pass    # 窗口已关闭

    def reload(self, quiet: bool = False) -> None:
        recs = load_recent(self.log_dir, 1000)
        if self.only_alert.get():
            recs = [r for r in recs if r.get("status") in ("mismatch", "no_response_model")]
        sig = (len(recs), recs[0].get("time") if recs else None, self.only_alert.get())
        if quiet and sig == self._sig:
            return
        self._sig = sig
        self.tree.delete(*self.tree.get_children())
        self._records.clear()
        for i, r in enumerate(recs):
            st = r.get("status", "")
            iid = str(i)
            self._records[iid] = r
            self.tree.insert("", "end", iid=iid, tags=(st,), values=(
                (r.get("time") or "").replace("T", " "), STATUS_TEXT.get(st, st), r.get("host", ""),
                r.get("request_model") or "", ", ".join(r.get("response_models") or []) or "-",
                r.get("client") or "", r.get("kind", "")))
        bad = sum(1 for r in recs if r.get("status") == "mismatch")
        self.summary.configure(text=f"共 {len(recs)} 条，不一致 {bad} 条（双击查看详情）")

    def _detail(self, _event) -> None:
        sel = self.tree.selection()
        if not sel:
            return
        r = self._records.get(sel[0])
        win = tk.Toplevel(self)
        win.title("记录详情")
        win.geometry("640x420")
        txt = tk.Text(win, wrap="word", font=("Consolas", 10))
        txt.insert("1.0", json.dumps(r, ensure_ascii=False, indent=2))
        txt.configure(state="disabled")
        txt.pack(fill="both", expand=True)


# ------------------------------------------------------------------ 设置窗口

class SettingsWindow(tk.Toplevel):
    def __init__(
        self,
        master: tk.Misc,
        cfg: dict,
        *,
        on_save: Callable[[dict], None],
        autostart: tuple[Callable[[], bool], Callable[[bool], None]],
        cert: tuple[Callable[[], bool], Callable[[], None], Callable[[], None]],
        on_shortcut: Callable[[], None],
        on_open_dir: Callable[[], None],
    ):
        super().__init__(master)
        self.title("AI Monitor - 设置")
        self.resizable(False, False)
        self.cfg = cfg
        self.on_save = on_save
        self.autostart_get, self.autostart_set = autostart
        self.cert_get, self.cert_install, self.cert_uninstall = cert

        nb = ttk.Notebook(self)
        nb.pack(fill="both", expand=True, padx=10, pady=(10, 0))
        nb.add(self._tab_general(nb), text="常规")
        nb.add(self._tab_hosts(nb), text="监控域名")
        nb.add(self._tab_rules(nb), text="判定规则")
        nb.add(self._tab_notify(nb, on_shortcut, on_open_dir), text="通知与日志")

        btns = ttk.Frame(self, padding=10)
        btns.pack(fill="x")
        ttk.Button(btns, text="取消", command=self.destroy).pack(side="right")
        ttk.Button(btns, text="保存", command=self._save).pack(side="right", padx=6)
        _raise(self)

    # ---- 常规

    def _tab_general(self, nb) -> ttk.Frame:
        f = ttk.Frame(nb, padding=12)
        c = self.cfg
        self.v_sys = tk.BooleanVar(value=c["set_system_proxy"])
        self.v_cli = tk.BooleanVar(value=c["cli_env"])
        self.v_keep = tk.BooleanVar(value=c["keep_system_proxy"])
        self.v_auto = tk.BooleanVar(value=self.autostart_get())
        ttk.Checkbutton(f, text="检测浏览器 / 桌面应用（把系统代理指向本工具）", variable=self.v_sys).grid(row=0, column=0, columnspan=3, sticky="w")
        ttk.Checkbutton(f, text="检测命令行工具（写入用户环境变量 HTTPS_PROXY 等，对之后新开的终端生效）",
                        variable=self.v_cli).grid(row=1, column=0, columnspan=3, sticky="w", pady=(4, 0))
        ttk.Checkbutton(f, text="系统代理被其他程序改掉后自动跟随并重新接管", variable=self.v_keep).grid(row=2, column=0, columnspan=3, sticky="w", pady=(4, 0))
        ttk.Checkbutton(f, text="开机自动启动", variable=self.v_auto).grid(row=3, column=0, columnspan=3, sticky="w", pady=(4, 10))

        up = str(c["upstream_proxy"] or "auto")
        mode = "auto" if up.lower() == "auto" else ("none" if up.lower() in ("none", "direct", "") else "custom")
        self.v_up_mode = tk.StringVar(value=mode)
        self.v_up = tk.StringVar(value=up if mode == "custom" else "http://127.0.0.1:7890")
        lf = ttk.LabelFrame(f, text="上游代理（本工具自己出网走哪里）", padding=8)
        lf.grid(row=4, column=0, columnspan=3, sticky="we")
        ttk.Radiobutton(lf, text="自动：跟随系统代理（如 Clash），其次是 HTTPS_PROXY 环境变量", value="auto",
                        variable=self.v_up_mode).grid(row=0, column=0, columnspan=2, sticky="w")
        ttk.Radiobutton(lf, text="直连", value="none", variable=self.v_up_mode).grid(row=1, column=0, sticky="w")
        ttk.Radiobutton(lf, text="指定：", value="custom", variable=self.v_up_mode).grid(row=2, column=0, sticky="w")
        ttk.Entry(lf, textvariable=self.v_up, width=36).grid(row=2, column=1, sticky="w")
        ttk.Label(lf, text="认证 user:pass（可空）：").grid(row=3, column=0, sticky="w", pady=(4, 0))
        self.v_auth = tk.StringVar(value=c.get("upstream_auth", ""))
        ttk.Entry(lf, textvariable=self.v_auth, width=36, show="•").grid(row=3, column=1, sticky="w", pady=(4, 0))

        ttk.Label(f, text="监听端口：").grid(row=5, column=0, sticky="w", pady=(10, 0))
        self.v_port = tk.StringVar(value=str(c["listen_port"]))
        ttk.Entry(f, textvariable=self.v_port, width=8).grid(row=5, column=1, sticky="w", pady=(10, 0))

        cf = ttk.LabelFrame(f, text="根证书（解密 HTTPS 必需）", padding=8)
        cf.grid(row=6, column=0, columnspan=3, sticky="we", pady=(10, 0))
        self.cert_label = ttk.Label(cf, text="")
        self.cert_label.pack(side="left")
        ttk.Button(cf, text="卸载", command=lambda: (self.cert_uninstall(), self._cert_refresh())).pack(side="right")
        ttk.Button(cf, text="安装", command=lambda: (self.cert_install(), self._cert_refresh())).pack(side="right", padx=4)
        self._cert_refresh()
        return f

    def _cert_refresh(self) -> None:
        ok = self.cert_get()
        self.cert_label.configure(text="已安装到当前用户的受信任根证书" if ok else "未安装：浏览器和 CLI 会提示证书错误",
                                  foreground="#1a7f37" if ok else "#c0392b")

    # ---- 监控域名

    def _tab_hosts(self, nb) -> ttk.Frame:
        f = ttk.Frame(nb, padding=12)
        ttk.Label(f, text="只有这些域名的 HTTPS 流量会被解密检查；用第三方中转站时把它的域名加进来。\n"
                          "可以直接粘贴接口地址（如 https://api.example.com/v1），会自动取出域名；"
                          "*.example.com 表示所有子域名。", justify="left").pack(anchor="w")
        row = ttk.Frame(f)
        row.pack(fill="both", expand=True, pady=8)
        self.hosts = tk.Listbox(row, height=11, width=48, selectmode="extended")
        for h in self.cfg["intercept_hosts"]:
            self.hosts.insert("end", h)
        self.hosts.pack(side="left", fill="both", expand=True)
        side = ttk.Frame(row)
        side.pack(side="left", fill="y", padx=(8, 0))
        ttk.Button(side, text="删除选中", command=self._host_del).pack(fill="x")
        ttk.Button(side, text="恢复默认", command=self._host_reset).pack(fill="x", pady=4)
        add = ttk.Frame(f)
        add.pack(fill="x")
        self.v_newhost = tk.StringVar()
        e = ttk.Entry(add, textvariable=self.v_newhost, width=40)
        e.pack(side="left", fill="x", expand=True)
        e.bind("<Return>", lambda _e: self._host_add())
        ttk.Button(add, text="添加", command=self._host_add).pack(side="left", padx=(6, 0))
        return f

    def _host_add(self) -> None:
        h = normalize_host_entry(self.v_newhost.get())
        if not h:
            messagebox.showwarning("AI Monitor", "无法识别的域名", parent=self)
            return
        if h not in self.hosts.get(0, "end"):
            self.hosts.insert("end", h)
        self.v_newhost.set("")

    def _host_del(self) -> None:
        for i in reversed(self.hosts.curselection()):
            self.hosts.delete(i)

    def _host_reset(self) -> None:
        self.hosts.delete(0, "end")
        for h in DEFAULTS["intercept_hosts"]:
            self.hosts.insert("end", h)

    # ---- 判定规则

    def _tab_rules(self, nb) -> ttk.Frame:
        f = ttk.Frame(nb, padding=12)
        r = self.cfg["rules"]
        self.v_snap = tk.BooleanVar(value=r["allow_snapshot_suffix"])
        ttk.Checkbutton(f, text="请求别名、回复带日期快照视为一致（gpt-4o → gpt-4o-2024-08-06）",
                        variable=self.v_snap).pack(anchor="w")
        ttk.Label(f, text="由服务端自动选择、不做比对的请求模型（逗号分隔）：").pack(anchor="w", pady=(10, 0))
        self.v_unv = tk.StringVar(value=", ".join(r["unverifiable_request_models"]))
        ttk.Entry(f, textvariable=self.v_unv, width=60).pack(anchor="w")
        ttk.Label(f, text="额外允许的对应关系，每行一条：请求模型 = 允许的回复模型1, 回复模型2（支持 * 通配）").pack(anchor="w", pady=(10, 0))
        self.t_alias = tk.Text(f, height=7, width=64, font=("Consolas", 10))
        self.t_alias.insert("1.0", "\n".join(f"{k} = {', '.join(v)}" for k, v in (r.get("aliases") or {}).items()))
        self.t_alias.pack(anchor="w")
        ttk.Label(f, text="例：gpt-5 = gpt-5-thinking*", foreground="#666").pack(anchor="w")
        ttk.Label(f, text="视为 GPT 模型的名称正则（只检查匹配的请求）：").pack(anchor="w", pady=(10, 0))
        self.v_pat = tk.StringVar(value=self.cfg["gpt_model_pattern"])
        ttk.Entry(f, textvariable=self.v_pat, width=70).pack(anchor="w")
        return f

    # ---- 通知与日志

    def _tab_notify(self, nb, on_shortcut, on_open_dir) -> ttk.Frame:
        f = ttk.Frame(nb, padding=12)
        n = self.cfg["notify"]
        self.v_toast = tk.BooleanVar(value=n["toast"])
        self.v_popup = tk.BooleanVar(value=n["popup"])
        self.v_missing = tk.BooleanVar(value=n["on_missing_response_model"])
        self.v_dedupe = tk.StringVar(value=str(n["dedupe_seconds"]))
        self.v_dump = tk.BooleanVar(value=self.cfg["debug_dump"])
        ttk.Checkbutton(f, text="模型不一致时发系统通知", variable=self.v_toast).pack(anchor="w")
        ttk.Checkbutton(f, text="同时弹出需要点击确认的对话框", variable=self.v_popup).pack(anchor="w", pady=(4, 0))
        ttk.Checkbutton(f, text="回复里找不到模型字段时也通知", variable=self.v_missing).pack(anchor="w", pady=(4, 0))
        row = ttk.Frame(f)
        row.pack(anchor="w", pady=(8, 0))
        ttk.Label(row, text="同一站点、同一组模型的提醒间隔（秒）：").pack(side="left")
        ttk.Entry(row, textvariable=self.v_dedupe, width=6).pack(side="left")
        ttk.Checkbutton(f, text="保存不一致 / 回复无模型的请求与回复原文到 logs\\dumps（包含对话内容，排查完请关闭）",
                        variable=self.v_dump).pack(anchor="w", pady=(12, 0))
        row = ttk.Frame(f)
        row.pack(anchor="w", pady=(12, 0))
        ttk.Label(row, text=f"日志目录：{self.cfg['log_dir']}").pack(side="left")
        ttk.Button(row, text="打开", command=on_open_dir).pack(side="left", padx=6)
        ttk.Button(f, text="在桌面创建快捷方式", command=on_shortcut).pack(anchor="w", pady=(12, 0))
        return f

    # ---- 保存

    def _save(self) -> None:
        try:
            port = int(self.v_port.get())
            assert 1 <= port <= 65535
        except (ValueError, AssertionError):
            messagebox.showwarning("AI Monitor", "监听端口应为 1–65535 的整数", parent=self)
            return
        try:
            dedupe = max(0, int(self.v_dedupe.get()))
        except ValueError:
            messagebox.showwarning("AI Monitor", "提醒间隔应为整数秒", parent=self)
            return
        mode = self.v_up_mode.get()
        upstream = {"auto": "auto", "none": "none"}.get(mode) or self.v_up.get().strip()
        if mode == "custom":
            if "://" not in upstream:
                upstream = "http://" + upstream
            if upstream.lower().startswith("socks"):
                messagebox.showwarning("AI Monitor", "上游只支持 HTTP 代理（Clash 的 mixed 端口可以）", parent=self)
                return
        aliases: dict[str, list[str]] = {}
        for i, line in enumerate(self.t_alias.get("1.0", "end").splitlines(), 1):
            if not line.strip():
                continue
            if "=" not in line:
                messagebox.showwarning("AI Monitor", f"对应关系第 {i} 行缺少 =", parent=self)
                return
            k, v = line.split("=", 1)
            vals = [x.strip() for x in v.split(",") if x.strip()]
            if k.strip() and vals:
                aliases[k.strip()] = vals
        import re
        try:
            re.compile(self.v_pat.get())
        except re.error as e:
            messagebox.showwarning("AI Monitor", f"GPT 模型正则有误：{e}", parent=self)
            return
        hosts = list(self.hosts.get(0, "end"))
        if not hosts:
            messagebox.showwarning("AI Monitor", "监控域名不能为空", parent=self)
            return
        changes = {
            "set_system_proxy": self.v_sys.get(),
            "cli_env": self.v_cli.get(),
            "keep_system_proxy": self.v_keep.get(),
            "upstream_proxy": upstream,
            "upstream_auth": self.v_auth.get().strip(),
            "listen_port": port,
            "intercept_hosts": hosts,
            "gpt_model_pattern": self.v_pat.get(),
            "rules": {
                "allow_snapshot_suffix": self.v_snap.get(),
                "unverifiable_request_models": [x.strip() for x in self.v_unv.get().split(",") if x.strip()],
                "aliases": aliases,
            },
            "notify": {"toast": self.v_toast.get(), "popup": self.v_popup.get(),
                       "on_missing_response_model": self.v_missing.get(), "dedupe_seconds": dedupe},
            "debug_dump": self.v_dump.get(),
        }
        if self.v_auto.get() != self.autostart_get():
            self.autostart_set(self.v_auto.get())
        self.on_save(changes)
        self.destroy()


def open_path(p: str | Path) -> None:
    Path(p).mkdir(parents=True, exist_ok=True)
    os.startfile(str(p))  # noqa: S606

# ------------------------------------------------------------------ 根证书安装引导

class CertGuideWindow(tk.Toplevel):
    """检测到根证书未安装时弹出：说明原因，并给出一键安装 / 手动安装 / 命令行三种方法。"""

    def __init__(self, master: tk.Misc, cert_file: Path, command: str, *,
                 is_installed: Callable[[], bool], install: Callable[[], tuple[bool, str]],
                 on_change: Callable[[bool], None]):
        super().__init__(master)
        self.title("AI Monitor - 安装根证书")
        self.resizable(False, False)
        self.cert_file, self.is_installed, self.install, self.on_change = cert_file, is_installed, install, on_change

        f = ttk.Frame(self, padding=14)
        f.pack(fill="both", expand=True)
        self.head = ttk.Label(f, font=("Microsoft YaHei UI", 12, "bold"))
        self.head.pack(anchor="w")
        ttk.Label(f, justify="left", text=(
            "AI Monitor 需要解密发往 OpenAI / 中转站的 HTTPS 流量才能读到模型名，\n"
            "所以浏览器和 CLI 必须信任它的根证书，否则访问 chatgpt.com 等网站会提示证书错误。\n"
            "证书只在本机生成和使用，装在「当前用户」名下即可，不需要管理员权限。")).pack(anchor="w", pady=(6, 10))

        m1 = ttk.LabelFrame(f, text="方法一（推荐）：一键安装", padding=10)
        m1.pack(fill="x")
        ttk.Label(m1, justify="left", text=(
            "点下面的按钮后，Windows 会弹出「安全警告」：\n"
            "「你即将从一个声称代表如下的证书颁发机构安装证书：mitmproxy」，点「是」。\n"
            "如果没看到弹窗，它可能在其他窗口后面，请看一下任务栏。")).pack(anchor="w")
        self.btn = ttk.Button(m1, text="一键安装", command=self._install)
        self.btn.pack(anchor="w", pady=(6, 0))

        m2 = ttk.LabelFrame(f, text="方法二：手动安装", padding=10)
        m2.pack(fill="x", pady=(10, 0))
        ttk.Label(m2, justify="left", text=(
            "1. 点「打开证书文件」，在弹出的证书窗口里点「安装证书…」\n"
            "2. 存储位置选「当前用户」，下一步\n"
            "3. 选「将所有的证书都放入下列存储」→ 浏览 →「受信任的根证书颁发机构」→ 确定，下一步 → 完成\n"
            "4. 在安全警告里点「是」")).pack(anchor="w")
        row = ttk.Frame(m2)
        row.pack(anchor="w", pady=(6, 0))
        ttk.Button(row, text="打开证书文件", command=lambda: os.startfile(str(cert_file))).pack(side="left")
        ttk.Button(row, text="打开所在目录", command=lambda: os.startfile(str(cert_file.parent))).pack(side="left", padx=6)

        m3 = ttk.LabelFrame(f, text="方法三：命令行（普通 PowerShell 即可，不用管理员）", padding=10)
        m3.pack(fill="x", pady=(10, 0))
        row = ttk.Frame(m3)
        row.pack(fill="x")
        self._cmd = tk.StringVar(value=command)      # 必须保留引用，否则变量被回收、输入框变空
        ttk.Entry(row, textvariable=self._cmd, state="readonly", width=70).pack(side="left", fill="x", expand=True)
        ttk.Button(row, text="复制", command=lambda: (self.clipboard_clear(), self.clipboard_append(command))).pack(side="left", padx=(6, 0))

        ttk.Label(f, justify="left", foreground="#555", text=(
            "装好之后：完全退出并重新打开浏览器（Edge / Chrome 要关掉所有窗口）。\n"
            "Firefox 默认会读取 Windows 证书；如果仍提示证书错误，\n"
            "在 about:config 里把 security.enterprise_roots.enabled 设为 true。")
        ).pack(anchor="w", pady=(10, 0))

        bottom = ttk.Frame(f)
        bottom.pack(fill="x", pady=(12, 0))
        self.status = ttk.Label(bottom, justify="left")
        self.status.pack(side="left")
        ttk.Button(bottom, text="关闭", command=self.destroy).pack(side="right")
        ttk.Button(bottom, text="重新检测", command=self.recheck).pack(side="right", padx=6)
        self.recheck()
        _raise(self)

    def recheck(self) -> bool:
        ok = self.is_installed()
        self.head.configure(text="根证书已安装 ✓" if ok else "还没有安装 AI Monitor 的根证书",
                            foreground="#1a7f37" if ok else "#c0392b")
        self.status.configure(text="检测结果：已安装" if ok else "检测结果：未安装",
                              foreground="#1a7f37" if ok else "#c0392b")
        self.on_change(ok)
        return ok

    def _install(self) -> None:
        self.btn.configure(state="disabled")
        self.status.configure(text="正在安装，请在 Windows 弹出的安全警告里点「是」…", foreground="#555")
        box: dict = {}
        threading.Thread(target=lambda: box.update(r=self.install()), daemon=True).start()

        def poll():
            if "r" not in box:
                self.after(200, poll)
                return
            ok, msg = box["r"]
            self.btn.configure(state="normal")
            self.recheck()
            if not ok:
                self.status.configure(text=f"安装失败：{msg}。\n可以改用方法二或方法三。", foreground="#c0392b")
            else:
                self.status.configure(text="安装成功。请完全退出并重新打开浏览器。", foreground="#1a7f37")
        poll()
