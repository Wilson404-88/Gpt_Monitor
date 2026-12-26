"""用假数据渲染主窗口的各个页面并截图：检查界面、生成 README 配图。不启动代理，不读写系统设置。

    .venv\\Scripts\\python.exe tests\\demo_ui.py <截图输出目录> [light|dark]
"""
from __future__ import annotations

import ctypes
import json
import queue
import random
import sys
import tempfile
import tkinter as tk
from ctypes import wintypes
from datetime import datetime, timedelta
from pathlib import Path
from tkinter import font as tkfont
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from PIL import Image  # noqa: E402

from aimon import health  # noqa: E402
from aimon.config import load_config  # noqa: E402
from aimon.ui import CertGuideWindow, MainWindow, theme  # noqa: E402


def print_window(win: tk.Misc, path: Path) -> Image.Image:
    win.update_idletasks()
    win.update()
    ctypes.windll.user32.GetParent.restype = ctypes.c_void_p
    return capture(ctypes.windll.user32.GetParent(ctypes.c_void_p(win.winfo_id())), path)


def capture(hwnd: int, path: Path) -> Image.Image:
    """按窗口句柄截图（PrintWindow），不会拍到屏幕上的其他内容，窗口被遮住也能截。"""
    u, g = ctypes.windll.user32, ctypes.windll.gdi32
    for fn in (u.GetWindowDC, g.CreateCompatibleDC, g.CreateCompatibleBitmap, g.SelectObject):
        fn.restype = ctypes.c_void_p
    hwnd = ctypes.c_void_p(hwnd)
    r = wintypes.RECT()
    u.GetWindowRect(hwnd, ctypes.byref(r))
    w, h = r.right - r.left, r.bottom - r.top
    dc = ctypes.c_void_p(u.GetWindowDC(hwnd))
    mem = ctypes.c_void_p(g.CreateCompatibleDC(dc))
    bmp = ctypes.c_void_p(g.CreateCompatibleBitmap(dc, w, h))
    g.SelectObject(mem, bmp)
    u.PrintWindow(hwnd, mem, 2)                 # PW_RENDERFULLCONTENT
    head = (ctypes.c_uint32 * 10)(40, w, ctypes.c_uint32(-h).value, 1 | 32 << 16)
    buf = ctypes.create_string_buffer(w * h * 4)
    g.GetDIBits(mem, bmp, 0, h, buf, head, 0)
    g.DeleteObject(bmp)
    g.DeleteDC(mem)
    u.ReleaseDC(hwnd, dc)
    img = Image.frombuffer("RGB", (w, h), buf, "raw", "BGRX", 0, 1).copy()
    # 去掉窗口四周不可见的边框（Windows 10 / 11 左右下各约 7 像素，截出来是黑边）和描边
    v = wintypes.RECT()
    if ctypes.windll.dwmapi.DwmGetWindowAttribute(hwnd, 9, ctypes.byref(v), ctypes.sizeof(v)) == 0:
        img = img.crop((v.left - r.left + 2, v.top - r.top + 1, v.right - r.left - 2, v.bottom - r.top - 2))
    img.save(path)
    return img


def fake_logs(d: Path, days: int = 30) -> None:
    rnd, now = random.Random(7), datetime.now()
    hosts = [("chatgpt.com", "chatgpt.conversation", "/backend-api/f/conversation", "msedge.exe(10432)", 5),
             ("api.openai.com", "responses", "/v1/responses", "codex.exe(21876)", 4),
             ("api.example.com", "chat.completions", "/v1/chat/completions", "python.exe(7788)", 4)]
    models = ["gpt-5", "gpt-5-mini", "gpt-4o", "gpt-4.1"]
    d.mkdir(parents=True, exist_ok=True)
    for back in range(days):
        day, recs = now - timedelta(days=back), []
        for _ in range(rnd.randint(14, 60)):
            t = day.replace(hour=rnd.randint(8, 23), minute=rnd.randint(0, 59), second=rnd.randint(0, 59))
            if t > now:
                t = now - timedelta(minutes=rnd.randint(1, 300))
                if t.date() != now.date():
                    continue
            host, kind, path, client, _ = rnd.choices(hosts, [h[4] for h in hosts])[0]
            req = rnd.choice(models)
            st, resp, reason, code = "match", [req], "", 200
            x = rnd.random()
            if host == "api.example.com" and x < 0.22:
                st, resp = "mismatch", ["gpt-4o-mini" if req != "gpt-5" else "gpt-4.1"]
                reason = f"请求 {req}，回复 {resp[0]}"
            elif x > 0.97:
                st, resp, reason, code = "error", [], "HTTP 429", 429
            elif x > 0.94:
                st, resp, reason = "no_response_model", [], "回复里没有找到模型字段"
            elif host == "chatgpt.com" and x > 0.85:
                st, req, reason = "unverifiable", "auto", "请求模型为 auto，由服务端自动选择"
            recs.append({"time": t.isoformat(timespec="seconds"), "status": st, "host": host, "path": path, "kind": kind,
                         "client": client, "request_model": req, "response_models": resp, "http_status": code, "streamed": True,
                         "duration_ms": rnd.randint(900, 24000), "reason": reason, "alert": st == "mismatch", "notified": False})
        recs.sort(key=lambda r: r["time"])
        (d / f"{day:%Y%m%d}.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in recs), encoding="utf-8")


class DemoApp:
    """提供页面用到的接口，状态是写死的。"""

    def __init__(self, root: tk.Tk, cfg: dict):
        self.root, self.cfg = root, cfg
        self._q: queue.Queue = queue.Queue()
        self._pump()
        self.busy, self.cert_ok = None, True
        self.service = mock.Mock(running=True, upstream="http://127.0.0.1:7890")
        self.state = {"running": True, "listen": "127.0.0.1:8899", "upstream": "http://127.0.0.1:7890", "upstream_fallback": None,
                      "sysproxy_active": True, "cli_env_active": False, "upstream_down": False, "gave_up": False, "last_error": None}
        self.service.status.side_effect = lambda: dict(self.state)
        self.calls: list = []
        self.autostart_get = lambda: True
        self.autostart_set = lambda on: self.calls.append(("autostart", on))
        last = sorted(Path(cfg["log_dir"]).glob("*.jsonl"))
        self.last_record = json.loads(last[-1].read_text(encoding="utf-8").splitlines()[-1]) if last else None

    def ui(self, fn):               # 与托盘程序一样经队列交回界面线程
        self._q.put(fn)

    def _pump(self):
        while not self._q.empty():
            self._q.get()()
        self.root.after(30, self._pump)

    def apply_setting(self, changes):
        self.calls.append(changes)

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        return lambda *a, **k: self.calls.append((name, a))


def pump(root: tk.Tk, seconds: float) -> None:
    done = tk.BooleanVar(root, False)
    root.after(int(seconds * 1000), lambda: done.set(True))
    root.wait_variable(done)


def main() -> int:
    ctypes.windll.shcore.SetProcessDpiAwareness(1)
    out = Path(sys.argv[1])
    out.mkdir(parents=True, exist_ok=True)
    mode = sys.argv[2] if len(sys.argv) > 2 else "light"
    tmp = Path(tempfile.mkdtemp(prefix="aimon_demo_"))
    fake_logs(tmp / "logs")
    (tmp / "config.json").write_text(json.dumps({
        "theme": mode, "intercept_hosts": ["api.openai.com", "chatgpt.com", "chat.openai.com", "*.openai.azure.com", "api.example.com"],
        "rules": {"aliases": {"gpt-5": ["gpt-5-thinking*"]}}}), encoding="utf-8")
    root = tk.Tk()
    root.withdraw()
    for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont"):
        tkfont.nametofont(name).configure(family="Microsoft YaHei UI", size=9)
    root.iconbitmap(default=str(ROOT / "assets" / "aimon.ico"))
    errors: list = []
    root.report_callback_exception = lambda *a: errors.append(a)
    theme.get(root, mode)
    app = DemoApp(root, load_config(tmp / "config.json"))
    w = MainWindow(root, app)
    w.goto("overview")
    w.show()
    w.pages["overview"].days.set(30)
    w.pages["overview"].reload()
    pump(root, 1.2)
    chart = w.pages["overview"].chart
    chart._set_hover(24)
    print_window(w, out / f"overview_{mode}.png")
    w.goto("records", status="mismatch", days=7)
    pump(root, 0.3)
    page = w.pages["records"]
    page.c_status.set("全部")
    page.refill()
    bad = [i for i, r in page.visible() if r["status"] == "mismatch"]
    page.tree.selection_set(bad[0])
    page.tree.see(bad[0])
    pump(root, 0.3)
    print_window(w, out / f"records_{mode}.png")
    C = health.Check
    fake = [C("ok", "监控服务", "正在监听 127.0.0.1:8899"), C("ok", "根证书", "已安装到受信任的根证书颁发机构"),
            C("ok", "系统代理", "已指向本工具，浏览器和桌面应用的流量会经过监控"), C("ok", "上游代理", "http://127.0.0.1:7890 可以连接"),
            C("info", "命令行工具", "没有打开「检测命令行工具」：Codex 命令行、VS Code 的 Codex 扩展和 ChatGPT 桌面端里的 Codex 对话不会被检测"),
            C("ok", "日志目录", r"C:\AIMonitor\logs 可以写入"), C("ok", "今天的记录", "已有 32 条"),
            C("fail", "访问 OpenAI", "经上游代理 http://127.0.0.1:7890 能连上，但当前出口所在地区不受 OpenAI 支持",
              "在代理软件里换一个能访问 OpenAI 的节点")]
    with mock.patch.object(health, "run_all", lambda *a, **k: iter(fake)):
        w.goto("health")
        pump(root, 0.6)
    print_window(w, out / f"health_{mode}.png")
    app.cfg["log_dir"] = r"C:\AIMonitor\logs"           # 截图里不出现本机路径
    w.goto("settings")
    s = w.pages["settings"]
    for i, name in enumerate(("general", "hosts", "rules", "notify", "about")):
        s.tab.set(i)
        s.show_tab()
        pump(root, 0.2)
        print_window(w, out / f"settings_{name}_{mode}.png")
    assert not s.dirty(), "刚载入的设置不应显示为有改动"
    w.goto("overview")
    app.cert_ok = False
    app.state.update(running=False)
    w.tick()
    w.geometry(f"{w.minsize()[0]}x{w.minsize()[1]}")
    pump(root, 0.8)
    print_window(w, out / f"overview_min_{mode}.png")
    g = CertGuideWindow(root, Path(r"C:\AIMonitor\certs\mitmproxy-ca-cert.cer"), 'certutil -user -addstore Root "C:\\AIMonitor\\certs\\mitmproxy-ca-cert.cer"',
                        is_installed=lambda: False, install=lambda: (True, ""), on_change=lambda ok: None)
    pump(root, 0.5)
    print_window(g, out / f"cert_{mode}.png")
    # 运行中切换主题：所有页面都要能重画，不报错
    theme.get().set_mode("dark" if mode == "light" else "light")
    w.goto("records")
    pump(root, 0.3)
    print_window(w, out / f"switched_from_{mode}.png")
    root.destroy()
    for e in errors:
        import traceback
        traceback.print_exception(*e)
    print(f"截图目录：{out}；界面回调异常 {len(errors)} 个")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
