"""托盘程序进程内测试：真实的托盘图标、mitmdump、tk 窗口；系统代理 / 用户环境变量 / 开机自启用模拟，不改系统。

    .venv\\Scripts\\python.exe tests\\e2e_tray_test.py [截图输出目录]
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
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import tray_app  # noqa: E402
from aimon import sysproxy, userenv  # noqa: E402
from demo_ui import print_window  # noqa: E402
from e2e_test import Client, FakeOpenAI, free_port, make_server_cert  # noqa: E402

failures: list[str] = []


def check(cond, msg):
    print(("  通过 " if cond else "  失败 ") + msg, flush=True)
    if not cond:
        failures.append(msg)


def wait_for(cond, timeout, what=""):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if cond():
                return True
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.2)
    if what:
        print(f"  超时：{what}")
    return False


def main() -> int:
    ctypes.windll.shcore.SetProcessDpiAwareness(1)
    shots = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(tempfile.mkdtemp(prefix="aimon_tray_shots_"))
    shots.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="aimon_tray_"))
    cert, key, test_ca = make_server_cert(tmp / "servca")
    sp = free_port()
    srv = ThreadingHTTPServer(("127.0.0.1", sp), FakeOpenAI)
    sctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    sctx.load_cert_chain(cert, key)
    srv.socket = sctx.wrap_socket(srv.socket, server_side=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    pp = free_port()
    cfg_path = tmp / "config.json"
    cfg_path.write_text(json.dumps({
        "_说明": "测试", "listen_port": pp, "intercept_hosts": ["localhost"], "set_system_proxy": True, "cli_env": False,
        "upstream_proxy": "auto", "log_dir": str(tmp / "logs"), "cert_dir": str(tmp / "certs"),
        "notify": {"toast": True, "dedupe_seconds": 0},
    }, ensure_ascii=False), encoding="utf-8")

    # ---- 模拟系统设置
    reg = {"s": sysproxy.ProxySettings(1, "127.0.0.1:7890", "localhost;127.*", "")}
    env = {"PATH": ("x", 2)}
    autostart = {"on": False}
    runonce: dict = {"cmd": None}
    notes: list[tuple[str, str]] = []

    def fake_set_env(values):
        for k, v in values.items():
            if v is None:
                env.pop(k, None)
            else:
                env[k] = tuple(v)

    def fake_notify(self, title, body, opens_records=False):
        self._toast_opens_records = opens_records
        notes.append((title, body))

    codex_env = tmp / "codex" / ".env"          # 不碰真实的 ~/.codex
    codex_env.parent.mkdir()
    patches = [
        mock.patch.dict(os.environ, {"CODEX_HOME": str(codex_env.parent)}),
        mock.patch.object(sysproxy, "read", side_effect=lambda: sysproxy.ProxySettings(**reg["s"].to_dict())),
        mock.patch.object(sysproxy, "write", side_effect=lambda s: reg.__setitem__("s", sysproxy.ProxySettings(**s.to_dict()))),
        mock.patch.object(userenv, "get", side_effect=lambda n: env.get(n)),
        mock.patch.object(userenv, "set_values", side_effect=fake_set_env),
        mock.patch.object(tray_app, "autostart_enabled", side_effect=lambda: autostart["on"]),
        mock.patch.object(tray_app, "set_autostart", side_effect=lambda on: autostart.__setitem__("on", on)),
        mock.patch.object(tray_app.TrayApp, "_send_notify", fake_notify),
        # 用本测试自己的事件名：不影响正在运行的正式实例，也不会被它抢走事件
        mock.patch.object(tray_app, "QUIT_EVENT", f"Local\\AIMonitorTestQuit{pp}"),
        mock.patch.object(tray_app, "SHOW_EVENT", f"Local\\AIMonitorTestShow{pp}"),
        mock.patch.object(tray_app.svc, "_set_runonce", side_effect=lambda cmd: runonce.__setitem__("cmd", cmd)),
    ]
    for p in patches:
        p.start()

    tray_log = ROOT / "logs" / "debug" / "tray.log"
    tray_log_size = tray_log.stat().st_size if tray_log.exists() else 0
    tray_app.ensure_icon_file()
    app = tray_app.TrayApp(cfg_path)
    app.service.extra_args = ["--set", f"ssl_verify_upstream_trusted_ca={test_ca}"]
    ours = lambda: sysproxy.points_to(reg["s"], "127.0.0.1", pp)  # noqa: E731
    idle = lambda: app.busy is None  # noqa: E731

    def on_ui(fn, timeout=10):
        box, ev = {}, threading.Event()

        def run():
            try:
                box["v"] = fn()
            except Exception as e:  # noqa: BLE001
                box["e"] = e
            ev.set()
        app._ui(run)
        ev.wait(timeout)
        if "e" in box:
            raise box["e"]
        return box.get("v")

    def grab(win, name):
        time.sleep(0.3)
        on_ui(lambda: print_window(win, shots / name))
        print(f"  截图 {shots / name}")

    def driver():
        try:
            print("启动：")
            check(wait_for(lambda: app.service.running and idle(), 45, "服务启动"), "托盘启动后监控服务运行")
            check(app.icon is not None and app.icon.visible, "托盘图标已显示")
            check(ours(), "系统代理指向本工具")
            check("--restore" in (runonce["cmd"] or ""), f"接管期间登记了登录时恢复项：{runonce['cmd']}")
            check(wait_for(lambda: app.cert_win is not None and app.cert_win.winfo_exists(), 10, "证书引导窗口"),
                  "根证书未安装时自动弹出安装引导")
            grab(app.cert_win, "cert_guide.png")
            # 模拟用户在 Windows 安全警告里点了「否」
            with mock.patch.object(tray_app.svc, "install_ca", return_value=(False, "你在 Windows 安全警告里点了「否」，证书没有安装")):
                on_ui(lambda: app.cert_win._install())
                check(wait_for(lambda: "安装失败" in on_ui(lambda: app.cert_win.status.cget("text")), 5),
                      "安装失败时在引导窗口里说明原因")
            grab(app.cert_win, "cert_guide_failed.png")
            # 模拟安装成功：检测结果变为已安装，托盘菜单随之变化
            with mock.patch.object(tray_app.svc, "install_ca", return_value=(True, "根证书已安装")), \
                 mock.patch.object(tray_app.svc, "ca_installed", return_value=True):
                on_ui(lambda: app.cert_win._install())
                check(wait_for(lambda: app.cert_ok, 5), "安装成功后托盘状态更新为已安装")
                check(any("根证书已安装" in str(i.text) for i in app.icon.menu.items), "菜单显示「根证书已安装」")
            on_ui(lambda: app.cert_win.destroy())
            app.cert_ok = False
            print("菜单内容：")
            for item in app.icon.menu.items:
                if item.text:
                    print(f"    {'[√] ' if item.checked else '    '}{item.text}{'' if item.enabled else '（灰）'}")

            print("检测与通知：")
            c = Client(pp, sp, tmp / "certs" / "mitmproxy-ca-cert.pem")
            c.post("/v1/chat/completions", {"model": "gpt-4o"})
            c.post("/v1/chat/completions", {"model": "gpt-4o", "stream": True}, {"x-reply-model": "gpt-4o-mini"})
            check(wait_for(lambda: app.unseen == 1, 6, "托盘读到不一致"), "托盘读到 1 条不一致")
            check(any(t == "AI 模型不一致" and "gpt-4o-mini" in b for t, b in notes), f"发出不一致通知：{notes[-1] if notes else None}")
            check(app._state() == "alert", f"图标变为红色提醒状态（{app._state()}）")
            check(app.counts["match"] == 1 and app.counts["mismatch"] == 1, f"今日计数：{dict(app.counts)}")
            app.icon.icon.save(shots / "icon_alert.png")
            check("不一致 1" in app._count_text(), app._count_text())

            print("菜单开关：")
            app._toggle("cli_env")(None, None)
            check(wait_for(lambda: idle() and env.get("HTTPS_PROXY", ("",))[0] == f"http://127.0.0.1:{pp}", 15),
                  "开启「检测命令行工具」写入 HTTPS_PROXY")
            check(codex_env.exists() and f'HTTPS_PROXY="http://127.0.0.1:{pp}"' in codex_env.read_text(encoding="utf-8"),
                  "同时写入 Codex 的 .env（VS Code 的 Codex 扩展）")
            check(json.loads(cfg_path.read_text(encoding="utf-8"))["cli_env"] is True, "配置文件已保存 cli_env=true")
            app._toggle("cli_env")(None, None)
            check(wait_for(lambda: idle() and env == {"PATH": ("x", 2)}, 15), "关闭后环境变量恢复原样")
            check(not codex_env.exists(), "关闭后 Codex 的 .env 已删除")
            app._toggle("set_system_proxy")(None, None)
            check(wait_for(lambda: idle() and not ours() and reg["s"].server == "127.0.0.1:7890", 15), "关闭「检测浏览器」恢复系统代理")
            app._toggle("set_system_proxy")(None, None)
            check(wait_for(lambda: idle() and ours(), 15), "重新开启后再次接管")
            app._toggle_notify(None, None)
            check(wait_for(lambda: idle() and app.cfg["notify"]["toast"] is False, 10), "关闭通知")
            n0 = len(notes)
            c.post("/v1/chat/completions", {"model": "gpt-5"}, {"x-reply-model": "gpt-4.1"})
            check(wait_for(lambda: app.unseen == 2, 6, "第二条不一致"), "关闭通知后仍计数、图标仍提醒")
            check(len(notes) == n0, "关闭通知后不再发通知")
            app._toggle_notify(None, None)
            wait_for(idle, 10)
            app._toggle_autostart(None, None)
            check(autostart["on"], "开机自动启动开关")

            print("主窗口：")
            user32 = ctypes.windll.user32
            hwnd = app.icon._hwnd
            page = lambda name: app.main_win.pages[name]  # noqa: E731
            opened = lambda name: app._window_open() and app.main_win.current == name  # noqa: E731
            user32.PostMessageW(hwnd, tray_app.WM_TRAY_NOTIFY, 0, tray_app.NIN_BALLOONUSERCLICK)       # 与 Windows 发来的消息相同
            check(wait_for(lambda: opened("records"), 10), "点「不一致」通知打开记录页")
            wait_for(lambda: app.unseen == 0, 5)
            check(app.unseen == 0 and app._state() in ("ok", "warn"), f"打开记录后清除提醒（{app._state()}）")
            tree = lambda: on_ui(lambda: len(page("records").tree.get_children()))  # noqa: E731
            check(tree() == 2, f"只列出不一致的 2 条（{tree()}）")
            on_ui(lambda: (page("records").c_status.set("全部"), page("records").refill()))
            check(tree() == 3, f"去掉筛选后显示 3 条（{tree()}）")
            sel = on_ui(lambda: (page("records").tree.selection_set(page("records").tree.get_children()[1]),
                                 page("records").tree.selection()[0])[1])
            c.post("/v1/chat/completions", {"model": "gpt-4.1"})
            check(wait_for(lambda: tree() == 4, 6), "新记录自动出现在表格里")
            check(on_ui(lambda: page("records").tree.selection()) == (sel,), "新记录插入后选中的行不变")
            check(on_ui(lambda: page("records").tree.index(sel)) == 2, "新记录排在最前面")
            check("gpt-4o-mini" in on_ui(lambda: page("records").detail.get("1.0", "end")), "详情显示选中记录的内容")
            grab(app.main_win, "records.png")
            on_ui(lambda: page("records").v_text.set("gpt-4o mini"))
            check(wait_for(lambda: tree() == 1, 3), "搜索「gpt-4o mini」剩 1 条")
            on_ui(lambda: page("records").export_to(str(tmp / "out.csv")))
            check((tmp / "out.csv").read_text(encoding="utf-8-sig").count("\n") == 2, "导出 CSV：表头 + 1 条")
            on_ui(lambda: page("records").v_text.set(""))
            wait_for(lambda: tree() == 4, 3)
            on_ui(lambda: page("records").sort_by("request_model"))
            order = on_ui(lambda: [page("records").tree.set(i, "request_model") for i in page("records").tree.get_children()])
            check(order == sorted(order), f"点表头排序：{order}")

            on_ui(lambda: app.main_win.goto("overview"))
            check(wait_for(lambda: on_ui(lambda: page("overview").tiles["total"].cget("text")) == "4", 6), "概览显示检查 4 次")
            tiles = on_ui(lambda: {k: v.cget("text") for k, v in page("overview").tiles.items()})
            check((tiles["mismatch"], tiles["rate"], tiles["other"]) == ("2", "50.0%", "0"), f"概览统计：{tiles}")
            check(len(on_ui(lambda: page("overview").pairs.get_children())) == 2, "列出 2 组不一致的对应关系")
            check("根证书" in str(on_ui(lambda: page("overview")._banner)), "未装证书时概览有醒目提示")
            grab(app.main_win, "overview.png")
            on_ui(lambda: page("overview").switches[1].invoke())
            check(wait_for(lambda: idle() and "HTTPS_PROXY" in env, 15), "概览页的开关写入环境变量")
            on_ui(lambda: page("overview").switches[1].invoke())
            check(wait_for(lambda: idle() and "HTTPS_PROXY" not in env, 15), "再点一次恢复")
            on_ui(lambda: page("overview").pause_btn.invoke())
            check(wait_for(lambda: idle() and not app.service.running and not ours(), 20), "暂停监控：代理停止、系统代理恢复")
            wait_for(lambda: "已停止" in on_ui(lambda: page("overview").state.cget("text")), 5)
            check("已停止" in on_ui(lambda: page("overview").state.cget("text")), "概览显示已停止")
            on_ui(lambda: page("overview").pause_btn.invoke())
            check(wait_for(lambda: idle() and app.service.running and ours(), 45), "重新开始监控")

            on_ui(lambda: app.main_win.goto("health"))
            check(wait_for(lambda: not on_ui(lambda: page("health").running), 40, "自检完成"), "连接自检跑完")
            got = {k.title: k.level for k in on_ui(lambda: page("health").checks)}
            check((got.get("监控服务"), got.get("根证书"), got.get("系统代理"), got.get("日志目录")) == ("ok", "fail", "ok", "ok"),
                  f"自检结论：{got}")
            grab(app.main_win, "health.png")

            app._add_host()
            check(wait_for(lambda: opened("settings") and on_ui(lambda: page("settings").tab.get()) == 1, 10), "「添加中转站」打开监控域名设置")
            for i, name in enumerate(("general", "hosts", "rules", "notify", "about")):
                on_ui(lambda i=i: (page("settings").tab.set(i), page("settings").show_tab()))
                grab(app.main_win, f"settings_{name}.png")
            old_pid = app.service.child.pid

            def edit_and_save():
                w = page("settings")
                w.s["newhost"].set("https://Relay.Example.com/v1/")
                w.host_add()
                w.t_alias.insert("1.0", "gpt-5 = gpt-4.1\n")
                w.c_theme.set("深色")
                assert w.dirty()
                return w.save()
            check(on_ui(edit_and_save), "设置通过校验并保存")
            check(wait_for(lambda: idle() and app.service.child and app.service.child.pid != old_pid, 30, "保存后重启"),
                  "保存设置后监控代理已按新域名重启")
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            check(raw["intercept_hosts"] == ["localhost", "relay.example.com"], f"域名已保存：{raw['intercept_hosts']}")
            check(raw["rules"] == {"aliases": {"gpt-5": ["gpt-4.1"]}} and raw["_说明"] == "测试", "只写入改过的项，注释键保留")
            check(wait_for(lambda: app.theme.p.dark, 5), "主题切换为深色")
            check(not on_ui(lambda: page("settings").dirty()), "保存后没有未保存的改动")
            grab(app.main_win, "settings_dark.png")
            check(ours(), "重启后系统代理仍指向本工具")

            def bad_input(key, value):
                w = page("settings")
                old = w.s[key].get()
                w.s[key].set(value)
                with mock.patch("aimon.ui.settings.messagebox.showwarning") as warn:
                    ok = w.save()
                w.s[key].set(old)
                return ok is False and warn.call_count == 1
            check(on_ui(lambda: bad_input("port", "99999") and bad_input("pat", "(") and bad_input("keep_days", "x")), "填错时提示并且不保存")
            check(json.loads(cfg_path.read_text(encoding="utf-8")) == raw, "配置文件没有被错误输入改动")

            c.post("/v1/chat/completions", {"model": "gpt-5"}, {"x-reply-model": "gpt-4.1"})
            last = lambda: [json.loads(l) for f in (tmp / "logs").glob("2*.jsonl")  # noqa: E731
                            for l in f.read_text(encoding="utf-8").splitlines()][-1]
            check(wait_for(lambda: last()["request_model"] == "gpt-5" and last()["status"] == "match", 6), "新规则 gpt-5=gpt-4.1 即时生效")

            def allow():
                app.main_win.goto("records", status="mismatch", text="gpt-4o-mini", days=1)
                w = page("records")
                w.tree.selection_set(w.tree.get_children()[0])
                with mock.patch("aimon.ui.records.messagebox.askyesno", return_value=True):
                    w.allow_pair()
            on_ui(allow)
            wait_for(lambda: idle() and "gpt-4o" in json.loads(cfg_path.read_text(encoding="utf-8"))["rules"]["aliases"], 10)
            check(json.loads(cfg_path.read_text(encoding="utf-8"))["rules"]["aliases"] == {"gpt-5": ["gpt-4.1"], "gpt-4o": ["gpt-4o-mini"]},
                  "「以后视为一致」加进规则，原有规则保留")
            time.sleep(1.5)
            c.post("/v1/chat/completions", {"model": "gpt-4o"}, {"x-reply-model": "gpt-4o-mini"})
            check(wait_for(lambda: last()["request_model"] == "gpt-4o" and last()["status"] == "match", 6), "之后同样的回复判为一致")

            on_ui(lambda: app.main_win.close())
            check(not app._window_open(), "关闭主窗口后托盘继续运行")
            # 另一个进程再次启动程序：不再弹提示框，而是让已在运行的实例显示主窗口
            r = subprocess.run([sys.executable, "-c",
                                f"import sys; sys.path.insert(0, {str(ROOT)!r}); import tray_app as t; t.SHOW_EVENT = {tray_app.SHOW_EVENT!r}; "
                                "sys.exit(0 if t.show_running_instance() else 1)"], timeout=30)
            check(r.returncode == 0 and wait_for(lambda: opened("overview"), 5), "再次启动程序时显示已在运行的主窗口")
            r = subprocess.run([sys.executable, "-c",
                                f"import sys; sys.path.insert(0, {str(ROOT)!r}); import tray_app as t; t.SHOW_EVENT = 'Local\\\\AIMonitorNone{pp}'; "
                                "sys.exit(0 if t.show_running_instance() else 1)"], timeout=30)
            check(r.returncode == 1, "没有实例在运行时返回 False")
            wait_for(lambda: on_ui(lambda: page("overview").tiles["total"].cget("text")) != "–", 5)
            grab(app.main_win, "overview_dark.png")
            app.icon.icon.save(shots / "icon_now.png")
        except Exception as e:  # noqa: BLE001
            import traceback
            traceback.print_exc()
            failures.append(f"驱动线程异常：{e}")
        finally:
            # 用 taskkill /PID（不带 /F）同样的方式退出：给托盘窗口发 WM_CLOSE，应当照常恢复系统代理
            hwnd = getattr(app.icon, "_hwnd", None)
            print(f"退出：给托盘窗口 {hwnd} 发 WM_CLOSE")
            if not hwnd or not ctypes.windll.user32.PostMessageW(hwnd, 0x0010, 0, 0):
                failures.append("没能给托盘窗口发 WM_CLOSE")
                app._quit()

    threading.Thread(target=driver, daemon=True).start()
    app.run()           # 主线程跑 tk，直到 _quit
    check(not app.service.running, "退出后服务已停止")
    check(not ours() and reg["s"].server == "127.0.0.1:7890" and reg["s"].flags == 1, "退出后系统代理恢复原样")
    check(runonce["cmd"] is None, "正常退出后删除了登录时恢复项")
    check(app.service.child is None, "mitmdump 已结束")
    now = tray_log.stat().st_size if tray_log.exists() else 0
    check(now == tray_log_size, f"没有未处理异常（{tray_log}）")
    # monitor.log：托盘写的行和子进程（插件）写的行都在，且没有被互相覆盖的残行
    mon = (tmp / "logs" / "monitor.log").read_text(encoding="utf-8").splitlines()
    check(any("系统代理已指向本工具" in l for l in mon) and any("已看到 localhost 的连接经过本工具" in l for l in mon)
          and any("不一致" in l for l in mon), f"monitor.log 同时有托盘和插件写的行（{len(mon)} 行）")
    bad = [l for l in mon if l.strip() and not l.startswith("[")]
    check(not bad, f"monitor.log 每行都完整、以时间开头：{bad[:3]}")
    raw = tmp / "logs" / "debug" / "mitmdump.log"
    check(raw.exists() and "启动 mitmdump" in raw.read_text(encoding="utf-8", errors="replace"),
          "子进程原始输出写进了 debug\\mitmdump.log")
    check((tmp / "logs" / "debug" / "service.log").exists() and (tmp / "logs" / "debug" / "traffic.log").exists(),
          "service.log 和 traffic.log 已生成")
    for p in patches:
        p.stop()
    srv.shutdown()
    print(f"截图目录：{shots}")
    print("全部通过" if not failures else f"{len(failures)} 项失败")
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
