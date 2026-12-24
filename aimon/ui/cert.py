"""根证书安装引导窗口。"""
from __future__ import annotations

import os
import threading
import tkinter as tk
from pathlib import Path
from tkinter import ttk
from typing import Callable

from .theme import dress_window, get
from .widgets import Para, card, raise_window


class CertGuideWindow(tk.Toplevel):
    """检测到根证书未安装时弹出：说明原因，并给出一键安装 / 手动安装 / 命令行三种方法。"""

    def __init__(self, master: tk.Misc, cert_file: Path, command: str, *,
                 is_installed: Callable[[], bool], install: Callable[[], tuple[bool, str]],
                 on_change: Callable[[bool], None]):
        super().__init__(master)
        self.withdraw()
        self.title("AI Monitor - 安装根证书")
        self.resizable(False, False)
        self.cert_file, self.is_installed, self.install, self.on_change = cert_file, is_installed, install, on_change
        px = get().px

        f = ttk.Frame(self, padding=px(18))
        f.pack(fill="both", expand=True)
        self.head = ttk.Label(f, style="Title.TLabel")
        self.head.pack(anchor="w")
        Para(f, width=600, style="Muted.TLabel", text=(
            "AI Monitor 要解密发往 OpenAI 和中转站的 HTTPS 流量才能读到模型名，所以浏览器和命令行工具必须信任它的根证书，"
            "否则访问 chatgpt.com 等网站会提示证书错误。证书只在本机生成和使用，装在当前用户名下，不需要管理员权限。"
        )).pack(anchor="w", pady=(px(4), px(12)))

        m = card(f, "方法一（推荐）：一键安装")
        m.pack(fill="x")
        Para(m, width=570, style="Card.TLabel", text=(
            "点按钮后 Windows 会弹出「安全警告」，提示要安装名为 mitmproxy 的证书，点「是」。没看到弹窗时，看一下任务栏，它可能在其他窗口后面。"
        )).pack(anchor="w")
        self.btn = ttk.Button(m, text="一键安装", style="Card.Accent.TButton", command=self._install)
        self.btn.pack(anchor="w", pady=(px(8), 0))

        m = card(f, "方法二：手动安装")
        m.pack(fill="x", pady=(px(10), 0))
        Para(m, width=570, style="Card.TLabel", text=(
            "1. 点「打开证书文件」，在证书窗口里点「安装证书…」\n"
            "2. 存储位置选「当前用户」，下一步\n"
            "3. 选「将所有的证书都放入下列存储」→ 浏览 →「受信任的根证书颁发机构」→ 确定，下一步 → 完成\n"
            "4. 在安全警告里点「是」")).pack(anchor="w")
        row = ttk.Frame(m, style="Card.TFrame")
        row.pack(anchor="w", pady=(px(8), 0))
        ttk.Button(row, text="打开证书文件", style="Card.TButton", command=lambda: os.startfile(str(cert_file))).pack(side="left")
        ttk.Button(row, text="打开所在目录", style="Card.TButton", command=lambda: os.startfile(str(cert_file.parent))).pack(side="left", padx=px(8))

        m = card(f, "方法三：命令行（普通 PowerShell 即可）")
        m.pack(fill="x", pady=(px(10), 0))
        row = ttk.Frame(m, style="Card.TFrame")
        row.pack(fill="x")
        self._cmd = tk.StringVar(self, value=command)      # 必须保留引用，否则变量被回收、输入框变空
        ttk.Button(row, text="复制", style="Card.TButton",
                   command=lambda: (self.clipboard_clear(), self.clipboard_append(command))).pack(side="right", padx=(px(8), 0))
        ttk.Entry(row, textvariable=self._cmd, state="readonly").pack(side="left", fill="x", expand=True)

        Para(f, width=600, style="Muted.TLabel", text=(
            "装好后完全退出并重新打开浏览器（Edge / Chrome 要关掉所有窗口）。Firefox 仍提示证书错误时，"
            "在 about:config 里把 security.enterprise_roots.enabled 设为 true。")).pack(anchor="w", pady=(px(12), 0))

        bottom = ttk.Frame(f)
        bottom.pack(fill="x", pady=(px(12), 0))
        ttk.Button(bottom, text="关闭", command=self.destroy).pack(side="right")
        ttk.Button(bottom, text="重新检测", command=self.recheck).pack(side="right", padx=px(8))
        self.status = Para(bottom, width=400)
        self.status.pack(side="left", fill="x", expand=True)
        self.recheck()
        dress_window(self)
        raise_window(self)

    def recheck(self) -> bool:
        ok = self.is_installed()
        self.head.configure(text="根证书已安装" if ok else "还没有安装 AI Monitor 的根证书")
        self.status.configure(text="检测结果：已安装" if ok else "检测结果：未安装", style="Good.TLabel" if ok else "Bad.TLabel")
        self.on_change(ok)
        return ok

    def _install(self) -> None:
        self.btn.state(["disabled"])
        self.status.configure(text="正在安装，请在 Windows 弹出的安全警告里点「是」…", style="Muted.TLabel")
        box: dict = {}

        def work():
            try:
                box["r"] = self.install()
            except Exception as e:  # noqa: BLE001  任何异常都要让按钮恢复可用，并把原因告诉用户
                box["r"] = (False, f"{type(e).__name__}: {e}")
        threading.Thread(target=work, name="install-cert", daemon=True).start()

        def poll():
            if not self.winfo_exists():
                return
            if "r" not in box:
                self.after(200, poll)
                return
            ok, msg = box["r"]
            self.btn.state(["!disabled"])
            self.recheck()
            if ok:
                self.status.configure(text="安装成功。请完全退出并重新打开浏览器。", style="Good.TLabel")
            else:
                self.status.configure(text=f"安装失败：{msg}。\n可以改用方法二或方法三。", style="Bad.TLabel")
        poll()
