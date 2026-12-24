"""打包产物测试：真实启动 dist\\AIMonitor\\AIMonitor.exe（托盘 + 内置 mitmdump 子进程），不改系统代理和环境变量。

    .venv\\Scripts\\python.exe tests\\e2e_frozen_test.py [exe 路径]

先运行 build.ps1 生成 exe；测试期间不要开着另一个 AI Monitor（单实例）。
"""
from __future__ import annotations

import ctypes
import json
import os
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from http.server import ThreadingHTTPServer
from ctypes import wintypes
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from aimon import procinfo  # noqa: E402
from demo_ui import capture  # noqa: E402
from e2e_test import Client, FakeOpenAI, free_port, make_server_cert  # noqa: E402

failures: list[str] = []
TRAY_LOG = Path(os.environ["LOCALAPPDATA"]) / "AIMonitor" / "logs" / "debug" / "tray.log"      # 打包版的界面异常固定写在这里


def check(cond, msg):
    print(("  通过 " if cond else "  失败 ") + msg, flush=True)
    if not cond:
        failures.append(msg)


def wait_for(cond, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if cond():
                return True
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.3)
    return False


def ui_errors() -> list[str]:
    return [l for l in TRAY_LOG.read_text("utf-8", "replace").splitlines() if " ERROR " in l] if TRAY_LOG.exists() else []


def window_of(pid: int, title: str) -> int | None:
    """pid 这个进程里标题为 title 的可见窗口句柄。"""
    found: list[int] = []
    u = ctypes.windll.user32

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def each(hwnd, _):
        owner, buf = wintypes.DWORD(), ctypes.create_unicode_buffer(100)
        u.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        u.GetWindowTextW(hwnd, buf, 100)
        if owner.value == pid and buf.value == title and u.IsWindowVisible(hwnd):
            found.append(hwnd)
        return True
    u.EnumWindows(each, 0)
    return found[0] if found else None


def main() -> int:
    exe = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "dist" / "AIMonitor" / "AIMonitor.exe"
    if not exe.exists():
        print(f"找不到 {exe}，先运行 build.ps1")
        return 1
    tmp = Path(tempfile.mkdtemp(prefix="aimon_frozen_"))
    cert, key, test_ca = make_server_cert(tmp / "servca")
    sp = free_port()
    srv = ThreadingHTTPServer(("127.0.0.1", sp), FakeOpenAI)
    sctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    sctx.load_cert_chain(cert, key)
    srv.socket = sctx.wrap_socket(srv.socket, server_side=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    pp = free_port()
    certs = tmp / "certs"
    certs.mkdir()
    # 托盘没有 --mitm-arg，用 mitmproxy 读取 confdir\config.yaml 的机制让它信任测试服务器证书
    (certs / "config.yaml").write_text(f"ssl_verify_upstream_trusted_ca: '{test_ca}'\n", encoding="utf-8")
    cfg_path = tmp / "config.json"
    cfg_path.write_text(json.dumps({
        "listen_port": pp, "intercept_hosts": ["localhost"], "set_system_proxy": False, "cli_env": False,
        "upstream_proxy": "none", "log_dir": str(tmp / "logs"), "cert_dir": str(certs),
        "notify": {"toast": False},
    }), encoding="utf-8")

    n_errors = len(ui_errors())
    print(f"启动 {exe}")
    proc = subprocess.Popen([str(exe), "--config", str(cfg_path)])
    try:
        up = wait_for(lambda: procinfo.listening_pid(pp), 60)
        check(up, "60 秒内开始监听")
        if not up:
            return 1
        child = procinfo.listening_pid(pp)
        path = procinfo.process_path(child) or ""
        check(child != proc.pid and path.lower() == str(exe).lower(),
              f"监听进程是 exe 以 --mitmdump 启动的子进程（PID {child}，{path}）")
        check((certs / "mitmproxy-ca-cert.pem").exists() and (certs / "ca-bundle-with-monitor.pem").exists(),
              "生成了根证书和合并证书包")

        c = Client(pp, sp, certs / "mitmproxy-ca-cert.pem")
        st, _, _, _ = c.post("/v1/chat/completions", {"model": "gpt-4o"})
        check(st == 200, "非流式请求经过代理成功")
        st, data, _, _ = c.post("/v1/responses", {"model": "gpt-4o", "stream": True}, {"x-reply-model": "gpt-4o-mini"})
        check(st == 200 and data.count(b"data:") == 3, "流式请求完整转发")

        logs: list[dict] = []

        def read_logs():
            logs[:] = [json.loads(l) for f in (tmp / "logs").glob("*.jsonl") for l in f.read_text("utf-8").splitlines()]
            return len(logs) >= 2
        wait_for(read_logs, 10)
        got = sorted((r["request_model"], tuple(r["response_models"]), r["status"]) for r in logs)
        check(got == [("gpt-4o", ("gpt-4o",), "match"), ("gpt-4o", ("gpt-4o-mini",), "mismatch")],
              f"日志判定正确：{got}")
        mlog = tmp / "logs" / "monitor.log"
        text = mlog.read_text("utf-8", "replace") if mlog.exists() else ""
        check("gpt-4o-mini" in text and "Traceback" not in text, "子进程输出写进了 monitor.log，且没有异常堆栈")

        check(window_of(proc.pid, "AI Monitor") is None, "启动时不弹出主窗口")
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
        again = subprocess.run([str(exe), "--config", str(cfg_path)], timeout=30)
        check(again.returncode == 0 and wait_for(lambda: window_of(proc.pid, "AI Monitor"), 10), "再次启动 exe：已在运行的实例显示主窗口")
        time.sleep(2)
        shot = tmp / "main_window.png"
        img = capture(window_of(proc.pid, "AI Monitor"), shot)
        check(img.size[0] > 600 and len(set(img.resize((64, 64)).get_flattened_data())) > 20, f"主窗口有内容：{shot}")
        errors = ui_errors()[n_errors:]
        check(not errors, f"界面没有未处理异常（{TRAY_LOG}）：{errors[-1:]}")

        subprocess.run([str(exe), "--quit"], timeout=40)
        check(wait_for(lambda: proc.poll() is not None, 5) and not procinfo.listening_pid(pp), "--quit 正常退出，端口释放")
        proc = subprocess.Popen([str(exe), "--config", str(cfg_path)])
        check(wait_for(lambda: procinfo.listening_pid(pp), 60), "退出后可以再次启动")
    finally:
        proc.kill()             # 模拟强制结束：Job 对象应连带结束 mitmdump 子进程
        proc.wait(10)
    check(wait_for(lambda: not procinfo.listening_pid(pp), 10), "强制结束托盘后子进程也退出、端口释放")
    srv.shutdown()
    print("全部通过" if not failures else f"{len(failures)} 项失败")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
