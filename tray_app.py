"""AI Monitor 托盘程序：常驻任务栏通知区域，右键菜单切换检测项、打开设置 / 记录 / 日志目录。

源码运行：.venv\\Scripts\\pythonw.exe tray_app.py（无控制台窗口）。
打包后的 AIMonitor.exe 也从这里进入，另外支持两个内部参数：
    --mitmdump ...   以 mitmdump 方式运行（托盘启动的监控子进程）
    --cleanup        卸载时恢复系统代理 / 环境变量、取消开机启动、删除根证书
"""
from __future__ import annotations

import ctypes
import functools
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
import traceback
from collections import Counter
from datetime import datetime
from pathlib import Path
from tkinter import font as tkfont
from tkinter import messagebox, simpledialog

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import pystray  # noqa: E402
from PIL import Image, ImageDraw, ImageFont  # noqa: E402
from PIL import IcoImagePlugin  # noqa: E402,F401  pystray 存 ICO 时，避免 PIL 为找格式加载全部插件（含 AVIF/WebP 原生库）

from aimon import service as svc  # noqa: E402
from aimon.config import APP_DIR, DATA_DIR, DEFAULT_CONFIG_PATH, FROZEN, load_config  # noqa: E402
from aimon.logtail import LogTail  # noqa: E402
from aimon.notifier import Notifier, toast  # noqa: E402
from aimon.ui import CertGuideWindow, RecordsWindow, SettingsWindow, _raise, open_path  # noqa: E402

APP = "AI Monitor"
ICON_FILE = APP_DIR / "assets" / "aimon.ico"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_NAME = "AIMonitor"
COLORS = {"ok": (34, 160, 90), "alert": (217, 48, 37), "warn": (232, 137, 12), "off": (138, 138, 138)}
WM_QUERYENDSESSION, WM_ENDSESSION = 0x0011, 0x0016


# ------------------------------------------------------------------ 图标 / 自启 / 快捷方式

@functools.lru_cache(maxsize=None)
def make_image(state: str, size: int = 64) -> Image.Image:
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((2, 2, size - 3, size - 3), radius=size // 5, fill=COLORS[state] + (255,))
    text = "!" if state == "alert" else "AI"
    try:
        f = ImageFont.truetype("segoeuib.ttf", int(size * (0.62 if text == "!" else 0.46)))
    except OSError:
        f = ImageFont.load_default(int(size * 0.46))
    box = d.textbbox((0, 0), text, font=f)
    w, h = box[2] - box[0], box[3] - box[1]
    d.text(((size - w) / 2 - box[0], (size - h) / 2 - box[1]), text, font=f, fill=(255, 255, 255, 255))
    return img


def ensure_icon_file() -> Path:
    if not ICON_FILE.exists():
        ICON_FILE.parent.mkdir(parents=True, exist_ok=True)
        make_image("ok", 256).save(ICON_FILE, sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (256, 256)])
    return ICON_FILE


def pythonw() -> Path:
    p = Path(sys.executable).with_name("pythonw.exe")
    return p if p.exists() else Path(sys.executable)


def launcher() -> tuple[Path, str]:
    """启动托盘程序的可执行文件和参数（开机启动、桌面快捷方式共用）。"""
    if FROZEN:
        return Path(sys.executable), ""
    return pythonw(), f'"{ROOT / "tray_app.py"}"'


def autostart_cmd() -> str:
    exe, args = launcher()
    return f'"{exe}" {args}'.rstrip()


def autostart_enabled() -> bool:
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            return winreg.QueryValueEx(k, RUN_NAME)[0] == autostart_cmd()
    except FileNotFoundError:
        return False


def set_autostart(on: bool) -> None:
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if on:
            winreg.SetValueEx(k, RUN_NAME, 0, winreg.REG_SZ, autostart_cmd())
        else:
            try:
                winreg.DeleteValue(k, RUN_NAME)
            except FileNotFoundError:
                pass


def create_shortcut(lnk: Path) -> None:
    ps = (
        "$s=(New-Object -ComObject WScript.Shell).CreateShortcut($env:LNK);"
        "$s.TargetPath=$env:TGT;$s.Arguments=$env:ARGS;$s.WorkingDirectory=$env:WD;"
        "$s.IconLocation=$env:ICO;$s.Description='AI 模型请求/回复一致性监控';$s.Save()"
    )
    exe, args = launcher()
    env = dict(__import__("os").environ, LNK=str(lnk), TGT=str(exe), ARGS=args,
               WD=str(exe.parent if FROZEN else ROOT), ICO=str(ensure_icon_file()))
    subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps], env=env,
                   check=True, creationflags=svc.CREATE_NO_WINDOW)


def desktop_dir() -> Path:
    buf = ctypes.create_unicode_buffer(260)
    ctypes.windll.shell32.SHGetFolderPathW(None, 0x0010, None, 0, buf)   # CSIDL_DESKTOPDIRECTORY
    return Path(buf.value)


# ------------------------------------------------------------------ 托盘程序

class TrayApp:
    def __init__(self, config_path: Path = DEFAULT_CONFIG_PATH) -> None:
        self.config_path = Path(config_path)
        self.root = tk.Tk()
        self.root.withdraw()
        for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont"):
            try:
                tkfont.nametofont(name).configure(family="Microsoft YaHei UI", size=9)
            except tk.TclError:
                pass
        self.root.report_callback_exception = lambda *a: _log_exc("tk", *a)
        self.ui_q: queue.Queue = queue.Queue()
        self.service = svc.MonitorService(self.config_path, embedded=True,
                                          on_change=self.refresh, on_warning=self._on_warning)
        exe, args = launcher()
        self.service.restore_cmd = f'"{exe}" {args} --restore --config "{self.config_path}"'.replace("  ", " ")
        self.tail = LogTail(self.service.cfg["log_dir"])
        self.counts: Counter = Counter()
        self.unseen = 0
        self.busy: str | None = "正在启动…"
        self.cert_ok = svc.ca_installed(self.service.cfg["cert_dir"])
        self.notifier = self._make_notifier()
        self.icon: pystray.Icon | None = None
        self._icon_ready = threading.Event()
        self.records_win: RecordsWindow | None = None
        self.settings_win: SettingsWindow | None = None
        self.cert_win: CertGuideWindow | None = None
        self._cert_checked = time.monotonic()
        self._quitting = False

    @property
    def cfg(self) -> dict:
        return self.service.cfg

    def _make_notifier(self) -> Notifier:
        n = self.cfg["notify"]
        return Notifier(n.get("toast", True), n.get("popup", False), n.get("dedupe_seconds", 60), sender=self._send_notify)

    # ---- 启动

    def run(self) -> None:
        threading.Thread(target=self._icon_thread, name="tray-icon", daemon=True).start()
        self._icon_ready.wait(10)
        self._bg(self._start_service, label="正在启动…")
        self.root.after(100, self._pump)
        self.root.after(500, self._poll_logs)
        self.root.mainloop()

    def _icon_thread(self) -> None:
        self.icon = pystray.Icon(RUN_NAME, make_image("off"), APP, menu=self._menu())
        # pystray 对未处理的消息返回 0，WM_QUERYENDSESSION 返回 0 会被当作「拒绝关机」，这里显式允许
        self.icon._message_handlers[WM_QUERYENDSESSION] = lambda w, l: 1
        self.icon._message_handlers[WM_ENDSESSION] = self._on_end_session

        def setup(icon):
            icon.visible = True
            self._icon_ready.set()

        self.icon.run(setup=setup)

    def _on_end_session(self, wparam, lparam):
        if wparam:          # 真的要注销 / 关机：立即恢复系统代理和环境变量
            self.service.emergency_restore()
        return 0

    def _start_service(self) -> None:
        self.service.start()
        if not self.cert_ok:
            self._ui(self._show_cert_guide)      # 没装根证书：打开安装引导

    # ---- 菜单

    def _menu(self) -> pystray.Menu:
        I = pystray.MenuItem
        return pystray.Menu(
            I(lambda i: self._status_text(), None, enabled=False),
            I(lambda i: self._count_text(), self._open_records, default=True),
            pystray.Menu.SEPARATOR,
            I("检测浏览器 / 桌面应用（系统代理）", self._toggle("set_system_proxy"),
              checked=lambda i: bool(self.cfg["set_system_proxy"])),
            I("检测命令行工具（环境变量）", self._toggle("cli_env"), checked=lambda i: bool(self.cfg["cli_env"])),
            I("模型不一致时通知", self._toggle_notify, checked=lambda i: bool(self.cfg["notify"]["toast"])),
            pystray.Menu.SEPARATOR,
            I("查看记录…", self._open_records),
            I("添加中转站域名…", self._add_host),
            I("设置…", self._open_settings),
            I("打开日志目录", self._open_log_dir),
            I(lambda i: "根证书已安装（查看说明）" if self.cert_ok else "⚠ 安装根证书（必需）", self._install_cert),
            I("开机自动启动", self._toggle_autostart, checked=lambda i: autostart_enabled()),
            pystray.Menu.SEPARATOR,
            I(lambda i: "暂停监控" if self.service.running else "开始监控", self._toggle_pause,
              enabled=lambda i: self.busy is None),
            I("退出", self._quit),
        )

    def _status_text(self) -> str:
        s = self.service.status()
        if self.busy:
            return f"● {self.busy}"
        if not s["running"]:
            err = s["last_error"]
            return f"● 已停止{'：' + err[:40] if err else ''}"
        parts = []
        parts.append("浏览器" if s["sysproxy_active"] else None)
        parts.append("命令行" if s["cli_env_active"] else None)
        scope = "、".join(p for p in parts if p) or "仅显式指向本代理的程序"
        up = (s['upstream'] or '直连').split('://')[-1]
        if s.get("upstream_fallback"):
            up = f"直连（{s['upstream_fallback'].split('://')[-1]} 连不上，临时）"
        txt = f"● 监控中（{scope}）· 上游 {up}"
        if s["gave_up"]:
            txt += " · 系统代理被抢回"
        return txt

    def _count_text(self) -> str:
        c = self.counts
        return f"今日：一致 {c['match']} · 不一致 {c['mismatch']} · 其他 {sum(c.values()) - c['match'] - c['mismatch']}"

    def _state(self) -> str:
        s = self.service.status()
        if self.busy or not s["running"]:
            return "off"
        if self.unseen:
            return "alert"
        if s["gave_up"] or not self.cert_ok:
            return "warn"
        return "ok"

    def refresh(self) -> None:
        if not self.icon:
            return
        try:
            state = self._state()
            if getattr(self, "_last_state", None) != state:
                self.icon.icon = make_image(state)
                self._last_state = state
            title = f"{APP} · {self._status_text()[2:]}\n{self._count_text()}"
            if self.unseen:
                title += f"\n有 {self.unseen} 条新的不一致，点击查看"
            self.icon.title = title[:127]
            self.icon.update_menu()
        except Exception:  # noqa: BLE001
            _log_exc("refresh", *sys.exc_info())

    # ---- 通知

    def _send_notify(self, title: str, body: str) -> None:
        try:
            if self.icon and self.icon.visible:
                self.icon.notify(body, title)
                return
        except Exception:  # noqa: BLE001
            pass
        toast(title, body)

    def _on_warning(self, msg: str) -> None:
        self._send_notify(f"{APP} 警告", msg)
        self.refresh()

    # ---- 后台任务 / UI 线程调度

    def _bg(self, fn, label: str | None = None) -> None:
        """在后台线程执行可能耗时的操作（启动 / 重启 mitmdump、改系统设置），出错时通知。"""
        def run():
            self.busy = label
            self.refresh()
            try:
                fn()
            except Exception as e:  # noqa: BLE001
                _log_exc("bg", *sys.exc_info())
                self.service.last_error = str(e)
                self._send_notify(f"{APP} 出错", str(e))
            finally:
                self.busy = None
                self.refresh()
        threading.Thread(target=run, daemon=True).start()

    def _ui(self, fn) -> None:
        self.ui_q.put(fn)

    def _pump(self) -> None:
        while True:
            try:
                fn = self.ui_q.get_nowait()
            except queue.Empty:
                break
            try:
                fn()
            except Exception:  # noqa: BLE001
                _log_exc("ui", *sys.exc_info())
        if not self._quitting:
            self.root.after(100, self._pump)

    def _poll_logs(self) -> None:
        recs, kind = self.tail.poll()
        if kind == "rollover":
            self.counts.clear()
        changed = bool(recs) or kind == "rollover"
        for r in recs:
            self.counts[r.get("status", "?")] += 1
            if kind != "backlog" and r.get("alert"):
                self.unseen += 1
                self._alert(r)
        if changed:
            self.refresh()
        # 枚举系统根证书有一定开销：没装时每 10 秒查一次（装好后图标能及时变绿），装好后每分钟查一次
        if time.monotonic() - self._cert_checked > (60 if self.cert_ok else 10):
            self._cert_checked = time.monotonic()
            self._set_cert_ok(svc.ca_installed(self.cfg["cert_dir"]))
        if not self._quitting:
            self.root.after(1000, self._poll_logs)

    def _alert(self, r: dict) -> None:
        models = ", ".join(r.get("response_models") or []) or "（无）"
        title = "AI 模型不一致" if r.get("status") == "mismatch" else "AI 回复缺少模型字段"
        body = f"{r.get('host')}\n请求 {r.get('request_model')} → 回复 {models}"
        if r.get("client"):
            body += f"\n来源 {r['client']}"
        self.notifier.notify(title, body, f"{r.get('host')}|{r.get('request_model')}|{models}")

    # ---- 菜单动作（在托盘线程里被调用）

    def _toggle(self, key: str):
        def action(icon, item):
            self._bg(lambda: self.service.apply({key: not bool(self.cfg[key])}), label="正在应用设置…")
        return action

    def _toggle_notify(self, icon, item) -> None:
        def run():
            self.service.apply({"notify": {"toast": not self.cfg["notify"]["toast"]}})
            self.notifier = self._make_notifier()
        self._bg(run)

    def _toggle_autostart(self, icon, item) -> None:
        set_autostart(not autostart_enabled())
        self.refresh()

    def _toggle_pause(self, icon, item) -> None:
        if self.service.running:
            self._bg(self.service.stop, label="正在停止…")
        else:
            self._bg(self.service.start, label="正在启动…")

    def _install_cert(self, icon=None, item=None) -> None:
        self._ui(self._show_cert_guide)

    def _show_cert_guide(self) -> None:
        if self.cert_win is not None and self.cert_win.winfo_exists():
            self.cert_win.recheck()
            _raise(self.cert_win)
            return
        pem, cer, _ = svc.ca_files(self.cfg["cert_dir"])
        self.cert_win = CertGuideWindow(
            self.root, cer, svc.install_command(self.cfg["cert_dir"]),
            is_installed=lambda: svc.ca_installed(self.cfg["cert_dir"]),
            install=lambda: svc.install_ca(self.cfg["cert_dir"]),
            on_change=self._set_cert_ok,
        )

    def _set_cert_ok(self, ok: bool) -> None:
        if ok != self.cert_ok:
            self.cert_ok = ok
            self.refresh()

    def _open_log_dir(self, icon=None, item=None) -> None:
        open_path(self.cfg["log_dir"])

    def _open_records(self, icon=None, item=None) -> None:
        self.unseen = 0
        self.refresh()

        def show():
            if self.records_win is not None and self.records_win.winfo_exists():
                self.records_win.reload()
                _raise(self.records_win)
                return
            self.records_win = RecordsWindow(self.root, self.cfg["log_dir"], self._open_log_dir)
            _raise(self.records_win)
        self._ui(show)

    def _open_settings(self, icon=None, item=None) -> None:
        def show():
            if self.settings_win is not None and self.settings_win.winfo_exists():
                _raise(self.settings_win)
                return
            self.settings_win = SettingsWindow(
                self.root, load_config(self.config_path),
                on_save=self._save_settings,
                autostart=(autostart_enabled, set_autostart),
                cert=(lambda: svc.ca_installed(self.cfg["cert_dir"]), self._install_cert_sync, self._uninstall_cert_sync),
                on_shortcut=self._make_desktop_shortcut,
                on_open_dir=self._open_log_dir,
            )
        self._ui(show)

    def _install_cert_sync(self) -> None:
        self._show_cert_guide()

    def _uninstall_cert_sync(self) -> None:
        svc.uninstall_ca(self.cfg["cert_dir"])
        self.cert_ok = svc.ca_installed(self.cfg["cert_dir"])
        self.refresh()

    def _save_settings(self, changes: dict) -> None:
        def run():
            self.service.apply(changes)
            self.notifier = self._make_notifier()
            self.tail = LogTail(self.cfg["log_dir"]) if Path(self.cfg["log_dir"]) != self.tail.dir else self.tail
        self._bg(run, label="正在应用设置…")

    def _make_desktop_shortcut(self) -> None:
        try:
            lnk = desktop_dir() / f"{APP}.lnk"
            create_shortcut(lnk)
            messagebox.showinfo(APP, f"已创建：{lnk}", parent=self.settings_win)
        except Exception as e:  # noqa: BLE001
            messagebox.showerror(APP, f"创建失败：{e}", parent=self.settings_win)

    def _add_host(self, icon=None, item=None) -> None:
        def ask():
            text = simpledialog.askstring(APP, "中转站域名或接口地址（如 https://api.example.com/v1）：", parent=self.root)
            if not text:
                return
            h = svc.normalize_host_entry(text)
            if not h:
                messagebox.showwarning(APP, "无法识别的域名")
                return
            hosts = list(self.cfg["intercept_hosts"])
            if h in hosts:
                self._send_notify(APP, f"{h} 已在监控列表中")
                return
            self._bg(lambda: self.service.apply({"intercept_hosts": hosts + [h]}), label="正在应用设置…")
            self._send_notify(APP, f"已添加监控域名 {h}")
        self._ui(ask)

    def _quit(self, icon=None, item=None) -> None:
        def run():
            self.busy = "正在退出…"
            self.refresh()
            try:
                self.service.stop()
            finally:
                if self.icon:
                    self.icon.stop()
                self._ui(self._destroy)
        threading.Thread(target=run, daemon=True).start()

    def _destroy(self) -> None:
        self._quitting = True
        self.root.destroy()


# ------------------------------------------------------------------ 入口

def _log_exc(where: str, etype, value, tb) -> None:
    try:
        d = DATA_DIR / "logs"
        d.mkdir(parents=True, exist_ok=True)
        with open(d / "tray_error.log", "a", encoding="utf-8") as f:
            f.write(f"--- {datetime.now():%Y-%m-%d %H:%M:%S} [{where}]\n")
            f.write("".join(traceback.format_exception(etype, value, tb)))
    except OSError:
        pass


def _single_instance() -> bool:
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateMutexW.restype = ctypes.c_void_p
    _single_instance.handle = k.CreateMutexW(None, False, "Local\\AIMonitorTray")
    return ctypes.get_last_error() != 183      # ERROR_ALREADY_EXISTS


def _tray_running() -> bool:
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenMutexW.restype = ctypes.c_void_p
    h = k.OpenMutexW(0x00100000, False, "Local\\AIMonitorTray")      # SYNCHRONIZE
    if h:
        k.CloseHandle(ctypes.c_void_p(h))
    return bool(h)


def run_mitmdump(args: list[str]) -> int:
    """打包后的监控子进程：和 .venv\\Scripts\\mitmdump.exe 等价。"""
    import os
    if sys.stdout is None:          # 无控制台且没有重定向输出时，mitmproxy 写日志会出错
        sys.stdout = sys.stderr = open(os.devnull, "w", encoding="utf-8")
    from mitmproxy.tools.main import mitmdump
    return mitmdump(args) or 0


def _clear_runonce() -> None:
    try:
        svc._set_runonce(None)
    except OSError:
        pass


def restore(config_path: Path) -> int:
    """断电 / 蓝屏 / 进程被强制结束后，下次登录由 Windows（RunOnce）调用：系统代理若还指向本工具则恢复。
    托盘程序已经在运行（它会自己接管和恢复）时什么也不做。"""
    if _tray_running():
        return 0
    cfg = load_config(config_path)
    svc.restore_from_backup(Path(cfg["_config_path"]).parent / "state", (cfg["listen_host"], int(cfg["listen_port"])))
    _clear_runonce()
    return 0


def cleanup(config_path: Path) -> int:
    """卸载程序调用：恢复系统代理和环境变量、取消开机启动、删除本工具的根证书。"""
    cfg = load_config(config_path)
    svc.restore_from_backup(Path(cfg["_config_path"]).parent / "state", (cfg["listen_host"], int(cfg["listen_port"])))
    _clear_runonce()
    try:
        if autostart_enabled():         # 只删指向本 exe 的启动项
            set_autostart(False)
    except OSError:
        pass
    if svc.ca_installed(cfg["cert_dir"]):
        svc.uninstall_ca(cfg["cert_dir"])
    return 0


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] == "--mitmdump":
        return run_mitmdump(sys.argv[2:])
    sys.excepthook = lambda *a: _log_exc("main", *a)
    threading.excepthook = lambda a: _log_exc(f"thread {a.thread.name if a.thread else ''}", a.exc_type, a.exc_value, a.exc_traceback)
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (AttributeError, OSError):
        pass
    # 窗口获得焦点时，输入法（如搜狗）会把自己的模块和皮肤加载进本进程，常驻占用 30 MB 以上。
    # 本程序的输入框只填域名、端口、模型名，不需要输入法，整个进程禁用。
    try:
        ctypes.windll.imm32.ImmDisableIME(ctypes.c_uint32(0xFFFFFFFF))      # -1：本进程所有线程
    except (AttributeError, OSError):
        pass
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=str(DEFAULT_CONFIG_PATH))
    ap.add_argument("--cleanup", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--restore", action="store_true", help=argparse.SUPPRESS)
    args = ap.parse_args()
    if args.cleanup:
        return cleanup(Path(args.config))
    if args.restore:
        return restore(Path(args.config))
    if not _single_instance():
        ctypes.windll.user32.MessageBoxW(None, "AI Monitor 已经在运行，请在任务栏右下角的通知区域找到它。", APP, 0x40)
        return 0
    ensure_icon_file()
    TrayApp(Path(args.config)).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
