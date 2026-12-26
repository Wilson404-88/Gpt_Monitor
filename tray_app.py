"""AI Monitor 托盘程序：常驻任务栏通知区域，左键打开主窗口，右键菜单切换检测项。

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
from pathlib import Path
from tkinter import font as tkfont
from tkinter import messagebox

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import pystray  # noqa: E402
from PIL import Image, ImageDraw, ImageFont  # noqa: E402
from PIL import IcoImagePlugin  # noqa: E402,F401  pystray 存 ICO 时，避免 PIL 为找格式加载全部插件（含 AVIF/WebP 原生库）

from aimon import service as svc  # noqa: E402
from aimon.config import APP_DIR, DATA_DIR, DEFAULT_CONFIG_PATH, FROZEN, load_config  # noqa: E402
from aimon.logtail import LogTail  # noqa: E402
from aimon.notifier import Notifier, toast  # noqa: E402
from aimon.ui import CertGuideWindow, MainWindow, open_path, raise_window, theme  # noqa: E402

APP = "AI Monitor"
ICON_FILE = APP_DIR / "assets" / "aimon.ico"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_NAME = "AIMonitor"
COLORS = {"ok": (34, 160, 90), "alert": (217, 48, 37), "warn": (232, 137, 12), "off": (138, 138, 138)}
WM_QUERYENDSESSION, WM_ENDSESSION, WM_CLOSE = 0x0011, 0x0016, 0x0010
WM_TRAY_NOTIFY, NIN_BALLOONUSERCLICK = 0x040B, 0x0405      # pystray 的托盘消息；用户点了气泡通知
QUIT_EVENT = "Local\\AIMonitorQuit"
SHOW_EVENT = "Local\\AIMonitorShow"
QUIT_TIMEOUT = 25           # 退出时停止服务的最长等待（秒），超时就紧急恢复系统设置后直接退出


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


# ------------------------------------------------------------------ 托盘程序

class TrayApp:
    def __init__(self, config_path: Path = DEFAULT_CONFIG_PATH) -> None:
        self.config_path = Path(config_path)
        self.root = tk.Tk()
        self.root.withdraw()
        # taskkill /PID（不带 /F）、安装程序发来的关闭请求：和菜单「退出」一样先恢复系统代理
        self.root.protocol("WM_DELETE_WINDOW", lambda: self._request_quit("主窗口收到 WM_CLOSE"))
        for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont"):
            try:
                tkfont.nametofont(name).configure(family="Microsoft YaHei UI", size=9)
            except tk.TclError:
                pass
        self.root.report_callback_exception = lambda *a: _log_exc("tk", *a)
        try:
            self.root.iconbitmap(default=str(ensure_icon_file()))       # 之后创建的窗口都用这个图标
        except (tk.TclError, OSError):
            pass
        self.ui_q: queue.Queue = queue.Queue()
        self.service = svc.MonitorService(self.config_path, embedded=True,
                                          on_change=self.refresh, on_warning=self._on_warning)
        exe, args = launcher()
        self.service.restore_cmd = f'"{exe}" {args} --restore --config "{self.config_path}"'.replace("  ", " ")
        self.tail = LogTail(self.service.cfg["log_dir"])
        self.last_record: dict | None = None        # 今天最近的一条，概览页显示
        self.counts: Counter = Counter()
        self.unseen = 0
        self.last_alert: str | None = None
        self.busy: str | None = "正在启动…"
        self.cert_ok = svc.ca_installed(self.service.cfg["cert_dir"])
        self.notifier = self._make_notifier()
        self.icon: pystray.Icon | None = None
        self._icon_ready = threading.Event()
        self.main_win: MainWindow | None = None
        self.cert_win: CertGuideWindow | None = None
        self._cert_checked = time.monotonic()
        self._quitting = False
        self._toast_opens_records = False           # 最近一条通知是「不一致」：点它直接打开记录
        self.autostart_get = lambda: autostart_enabled()
        self.autostart_set = lambda on: set_autostart(on)

    @property
    def cfg(self) -> dict:
        return self.service.cfg

    def _make_notifier(self) -> Notifier:
        n = self.cfg["notify"]
        return Notifier(n.get("toast", True), n.get("popup", False), n.get("dedupe_seconds", 60),
                        sender=lambda title, body: self._send_notify(title, body, opens_records=True))

    # ---- 启动

    def run(self) -> None:
        threading.Thread(target=self._watch_events, name="events", daemon=True).start()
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
        self.icon._message_handlers[WM_CLOSE] = self._on_close_message
        tray_notify = self.icon._message_handlers[WM_TRAY_NOTIFY]

        def on_notify(wparam, lparam):
            if lparam == NIN_BALLOONUSERCLICK:
                self._on_toast_click()
                return 0
            return tray_notify(wparam, lparam)
        self.icon._message_handlers[WM_TRAY_NOTIFY] = on_notify

        def setup(icon):
            icon.visible = True
            self._icon_ready.set()

        self.icon.run(setup=setup)

    def _on_close_message(self, wparam, lparam):
        self._request_quit("托盘窗口收到 WM_CLOSE")     # 不交给默认处理（那样会直接销毁托盘窗口、留下没恢复的系统代理）
        return 0

    def _trace(self, msg: str) -> None:
        """退出等生命周期事件写进 logs\\debug\\tray.log，便于排查「点了退出没反应」之类的问题。"""
        from aimon import debuglog
        try:
            debuglog.get("tray", self.cfg["log_dir"], bool(self.cfg.get("debug_log", True))).info(msg)
        except Exception:  # noqa: BLE001  调试日志写不了不影响退出
            pass

    def _watch_events(self) -> None:
        """两个命名事件：AIMonitor.exe --quit 请求本实例正常退出；再次启动 AIMonitor.exe 时让本实例显示主窗口。"""
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateEventW.restype = ctypes.c_void_p
        handles = (ctypes.c_void_p * 2)(k.CreateEventW(None, True, False, QUIT_EVENT),
                                        k.CreateEventW(None, False, False, SHOW_EVENT))     # 后者触发一次后自动复位
        if not all(handles):
            return
        while not getattr(self, "_exiting", False):
            r = k.WaitForMultipleObjects(2, handles, False, 1000)
            if r == 0:
                self._request_quit("收到 --quit 请求")
                return
            if r == 1:
                self._open_main()
            elif r != 0x102:            # WAIT_TIMEOUT 以外的返回值说明句柄有问题，避免空转
                self._trace(f"等待命名事件失败：{r}，错误 {ctypes.get_last_error()}")
                return

    def _on_end_session(self, wparam, lparam):
        if wparam:          # 真的要注销 / 关机：立即恢复系统代理和环境变量
            self.service.emergency_restore()
        return 0

    def _start_service(self) -> None:
        self.service.start()
        if not self.cert_ok:
            self._ui(self.show_cert_guide)      # 没装根证书：打开安装引导

    # ---- 菜单

    def _menu(self) -> pystray.Menu:
        I = pystray.MenuItem
        return pystray.Menu(
            I(lambda i: self._status_text(), None, enabled=False),
            I(lambda i: self._count_text(), self._open_main, default=True),
            pystray.Menu.SEPARATOR,
            I("检测浏览器 / 桌面应用（系统代理）", self._toggle("set_system_proxy"),
              checked=lambda i: bool(self.cfg["set_system_proxy"])),
            I("检测命令行工具（含 Codex、VS Code 扩展）", self._toggle("cli_env"), checked=lambda i: bool(self.cfg["cli_env"])),
            I("模型不一致时通知", self._toggle_notify, checked=lambda i: bool(self.cfg["notify"]["toast"])),
            pystray.Menu.SEPARATOR,
            I("打开主窗口", self._open_main),
            I("查看记录…", self._open_records),
            I("连接自检…", lambda icon, item: self._show_page("health")),
            I("添加中转站域名…", self._add_host),
            I("设置…", lambda icon, item: self._show_page("settings")),
            I("打开日志目录", self.open_log_dir),
            I("导出诊断包（发给开发者排查问题）", self.export_diag),
            I(lambda i: "根证书已安装（查看说明）" if self.cert_ok else "⚠ 安装根证书（必需）", self._install_cert),
            I("开机自动启动", self._toggle_autostart, checked=lambda i: autostart_enabled()),
            pystray.Menu.SEPARATOR,
            I(lambda i: "暂停监控" if self.service.running else "开始监控", self.toggle_pause,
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
        self._ui(self._tick_window)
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

    @functools.cached_property
    def theme(self) -> theme.Theme:
        """界面主题。第一次打开窗口时才创建（会生成一批控件图片），只在界面线程里使用。"""
        return theme.get(self.root, self.cfg["theme"])

    def _tick_window(self) -> None:
        if self._window_open():
            self.main_win.tick()

    def _on_toast_click(self) -> None:
        if self._toast_opens_records:
            self._open_records()
        else:
            self._open_main()

    def _send_notify(self, title: str, body: str, opens_records: bool = False) -> None:
        self._toast_opens_records = opens_records
        try:
            # 正在退出时托盘图标马上会被移除，气泡通知会跟着消失：改用系统通知（留在通知中心）
            if self.icon and self.icon.visible and not getattr(self, "_exiting", False):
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

    ui = _ui            # 各页面的后台线程用它把结果交回界面线程

    def _pump(self) -> None:
        while not self._quitting:           # 退出后根窗口已销毁，队列里剩下的界面更新不再执行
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
            self.last_record = None
        changed = bool(recs) or kind == "rollover"
        if recs:
            self.last_record = recs[-1]
        for r in recs:
            self.counts[r.get("status", "?")] += 1
            if kind != "backlog" and r.get("alert"):
                self.unseen += 1
                self.last_alert = r.get("status")
                self._alert(r)
        if changed:
            self.refresh()
        # 枚举系统根证书有一定开销：没装时每 10 秒查一次（装好后图标能及时变绿），装好后每分钟查一次
        if time.monotonic() - self._cert_checked > (60 if self.cert_ok else 10):
            self._cert_checked = time.monotonic()
            self._set_cert_ok(svc.ca_installed(self.cfg["cert_dir"]))
        if self._window_open() and self.theme.mode == "system":
            self.theme.sync_system()        # Windows 切换了浅色 / 深色
        if not self._quitting:
            self.root.after(1000, self._poll_logs)

    def _alert(self, r: dict) -> None:
        models = ", ".join(r.get("response_models") or []) or "（无）"
        title = "AI 模型不一致" if r.get("status") == "mismatch" else "AI 回复缺少模型字段"
        body = f"{r.get('host')}\n请求 {r.get('request_model')} → 回复 {models}"
        if r.get("client"):
            body += f"\n来源 {r['client']}"
        self.notifier.notify(title, body, f"{r.get('host')}|{r.get('request_model')}|{models}")

    # ---- 菜单和主窗口的动作（可能在托盘线程里被调用）

    def _toggle(self, key: str):
        return lambda icon, item: self.apply_setting({key: not bool(self.cfg[key])})

    def _toggle_notify(self, icon=None, item=None) -> None:
        self.apply_setting({"notify": {"toast": not self.cfg["notify"]["toast"]}})

    def apply_setting(self, changes: dict) -> None:
        def run():
            self.service.apply(changes)
            self.notifier = self._make_notifier()
            if Path(self.cfg["log_dir"]) != self.tail.dir:
                self.tail = LogTail(self.cfg["log_dir"])
            if "theme" in changes:
                self._ui(lambda: self.theme.set_mode(self.cfg["theme"]))
        self._bg(run, label="正在应用设置…")

    def allow_pair(self, request_model: str, response_models: list[str]) -> None:
        """记录页「以后视为一致」：把这组对应关系加进判定规则。"""
        aliases = {k: list(v) for k, v in (self.cfg["rules"].get("aliases") or {}).items()}
        have = aliases.setdefault(request_model, [])
        have += [m for m in response_models if m not in have]
        self.apply_setting({"rules": {"aliases": aliases}})

    def retake_sysproxy(self) -> None:
        """系统代理被反复改回、已停止抢占之后，用户要求重新接管：关掉再打开一次。"""
        def run():
            self.service.apply({"set_system_proxy": False})
            self.service.apply({"set_system_proxy": True})
        self._bg(run, label="正在应用设置…")

    def _toggle_autostart(self, icon, item) -> None:
        set_autostart(not autostart_enabled())
        self.refresh()

    def toggle_pause(self, icon=None, item=None) -> None:
        if self.service.running:
            self._bg(self.service.stop, label="正在停止…")
        else:
            self._bg(self.service.start, label="正在启动…")

    def _install_cert(self, icon=None, item=None) -> None:
        self._ui(self.show_cert_guide)

    def show_cert_guide(self) -> None:
        if self.cert_win is not None and self.cert_win.winfo_exists():
            self.cert_win.recheck()
            raise_window(self.cert_win)
            return
        self.theme.sync_system()
        _, cer, _ = svc.ca_files(self.cfg["cert_dir"])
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

    def export_diag(self, icon=None, item=None) -> None:
        def run():
            from aimon import diag
            out = diag.export(self.cfg, desktop_dir(), self.service.status(), list(self.service.messages))
            subprocess.Popen(["explorer", "/select,", str(out)])
            self._send_notify(f"{APP} 诊断包已导出", f"{out.name}\n已放在桌面，把它发给开发者即可。不包含对话内容和证书私钥。")
        self._bg(run, label="正在导出诊断包…")

    def open_log_dir(self, icon=None, item=None) -> None:
        open_path(self.cfg["log_dir"])

    def _window_open(self) -> bool:
        return self.main_win is not None and self.main_win.winfo_exists()

    def _show_page(self, page: str, **kw) -> None:
        """打开主窗口（已打开就切到前台）并转到指定页面。"""
        def show():
            if not self._window_open():
                self.theme.sync_system()
                self.main_win = MainWindow(self.root, self)
            self.main_win.goto(page, **kw)
            self.main_win.show()
        self._ui(show)

    def _open_main(self, icon=None, item=None) -> None:
        """左键单击图标、再次启动程序：有新的不一致时直接看记录，否则看概览（窗口已打开时留在当前页面）。"""
        if self.unseen:
            self._open_records()
        else:
            self._ui(lambda: self._show_page(self.main_win.current if self._window_open() else "overview"))

    def _open_records(self, icon=None, item=None) -> None:
        unseen, self.unseen = self.unseen, 0
        self.refresh()
        if unseen:
            self._show_page("records", status="mismatch" if self.last_alert == "mismatch" else None, days=1)
        else:
            self._show_page("records")

    def uninstall_cert(self) -> None:
        def run():
            svc.uninstall_ca(self.cfg["cert_dir"])
            self._set_cert_ok(svc.ca_installed(self.cfg["cert_dir"]))
        self._bg(run, label="正在卸载根证书，请在 Windows 弹窗里确认…")

    def make_desktop_shortcut(self) -> None:
        try:
            lnk = desktop_dir() / f"{APP}.lnk"
            create_shortcut(lnk)
            messagebox.showinfo(APP, f"已创建：{lnk}", parent=self.main_win)
        except (OSError, subprocess.CalledProcessError) as e:
            messagebox.showerror(APP, f"创建失败：{e}", parent=self.main_win)

    def _add_host(self, icon=None, item=None) -> None:
        """打开「设置 → 监控域名」，光标放在输入框里。"""
        def focus():
            page = self.main_win.pages["settings"]
            page.tab.set(1)
            page.show_tab()
            page.e_host.focus_set()
        self._show_page("settings")
        self._ui(focus)

    def _quit(self, icon=None, item=None) -> None:
        self._request_quit("菜单「退出」")

    def _request_quit(self, source: str) -> None:
        self._trace(f"退出请求：{source}（已在退出中={getattr(self, '_exiting', False)}）")
        if getattr(self, "_exiting", False):     # 关闭请求可能同时发给托盘窗口和隐藏的主窗口
            return
        self._exiting = True

        def stop():
            self.busy = "正在退出…"
            self.refresh()
            self._trace("停止服务…")
            self.service.stop()
            self._trace("服务已停止")

        def run():
            # 无论停止过程卡在哪里，都要在限定时间内恢复系统代理和环境变量并退出，不能把系统代理留在已经关掉的端口上
            worker = threading.Thread(target=stop, name="quit-stop", daemon=True)
            worker.start()
            worker.join(QUIT_TIMEOUT)
            if worker.is_alive():
                self._trace(f"停止服务超过 {QUIT_TIMEOUT} 秒，改为紧急恢复后退出")
                try:
                    self.service.dump_threads("退出超时")
                    self.service.emergency_restore()
                except Exception:  # noqa: BLE001
                    _log_exc("quit", *sys.exc_info())
            try:
                if self.icon:
                    self.icon.stop()
            finally:
                self._trace("托盘图标已移除，关闭窗口")
                self._ui(self._destroy)
        threading.Thread(target=run, name="quit", daemon=True).start()

    def _destroy(self) -> None:
        self._quitting = True
        self.root.destroy()


# ------------------------------------------------------------------ 入口

def _log_exc(where: str, etype, value, tb) -> None:
    """托盘进程的未处理异常写进 logs\\debug\\tray.log（按大小滚动）。"""
    from aimon import debuglog
    try:
        log_dir = load_config(DEFAULT_CONFIG_PATH)["log_dir"]
    except Exception:  # noqa: BLE001  配置本身坏了也要能记下异常
        log_dir = DATA_DIR / "logs"
    debuglog.get("tray", log_dir).error("[%s] %s", where, "".join(traceback.format_exception(etype, value, tb)))


def desktop_dir() -> Path:
    """当前用户的桌面（可能被 OneDrive 重定向）；取不到就用数据目录。"""
    buf = ctypes.create_unicode_buffer(260)
    if ctypes.windll.shell32.SHGetFolderPathW(None, 0x10, None, 0, buf) == 0 and Path(buf.value).is_dir():
        return Path(buf.value)
    return DATA_DIR


def _single_instance() -> bool:
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateMutexW.restype = ctypes.c_void_p
    _single_instance.handle = k.CreateMutexW(None, False, "Local\\AIMonitorTray")
    return ctypes.get_last_error() != 183      # ERROR_ALREADY_EXISTS


def request_quit(timeout: float = 40) -> int:
    """通知正在运行的托盘实例正常退出，等它退出。返回 0 = 已退出或本来就没在运行，1 = 超时。"""
    k = ctypes.windll.kernel32
    k.OpenEventW.restype = ctypes.c_void_p
    h = k.OpenEventW(0x0002, False, QUIT_EVENT)        # EVENT_MODIFY_STATE
    if not h:
        return 0
    k.SetEvent(ctypes.c_void_p(h))
    k.CloseHandle(ctypes.c_void_p(h))
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if not _tray_running():
            return 0
        time.sleep(0.3)
    return 1


def show_running_instance() -> bool:
    """程序已经在运行时再次启动：让它显示主窗口。通知不到（例如它正在退出）时返回 False。"""
    k = ctypes.windll.kernel32
    k.OpenEventW.restype = ctypes.c_void_p
    h = k.OpenEventW(0x0002, False, SHOW_EVENT)        # EVENT_MODIFY_STATE
    if not h:
        return False
    ctypes.windll.user32.AllowSetForegroundWindow(-1)  # 允许已在运行的实例把窗口切到前台
    ok = bool(k.SetEvent(ctypes.c_void_p(h)))
    k.CloseHandle(ctypes.c_void_p(h))
    return ok


def _tray_running() -> bool:
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenMutexW.restype = ctypes.c_void_p
    h = k.OpenMutexW(0x00100000, False, "Local\\AIMonitorTray")      # SYNCHRONIZE
    if h:
        k.CloseHandle(ctypes.c_void_p(h))
    return bool(h)


def run_mitmdump(args: list[str]) -> int:
    from aimon.child import run_mitmdump as run
    return run(args)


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
    request_quit()                      # 还在运行的托盘实例先正常退出（它会自己恢复系统代理）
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
    ap.add_argument("--quit", action="store_true", help="让正在运行的 AI Monitor 正常退出（恢复系统代理后退出）")
    args = ap.parse_args()
    if args.quit:
        return request_quit()
    if args.cleanup:
        return cleanup(Path(args.config))
    if args.restore:
        return restore(Path(args.config))
    if not _single_instance():
        if not show_running_instance():
            ctypes.windll.user32.MessageBoxW(None, "AI Monitor 已经在运行，请在任务栏右下角的通知区域找到它。", APP, 0x40)
        return 0
    ensure_icon_file()
    TrayApp(Path(args.config)).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
