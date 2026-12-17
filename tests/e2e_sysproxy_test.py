"""端到端测试（会真实修改 Windows 系统代理约 20 秒，结束时写回原设置）：

    .venv\\Scripts\\python.exe tests\\e2e_sysproxy_test.py

覆盖：启动接管系统代理 → 模拟 Clash 打开系统代理（改成另一个上游）→ 工具跟随新上游并重新接管 → 退出时恢复；
再启动一次 → 模拟 Clash 被强制结束（没来得及关系统代理）→ 临时改直连、请求仍成功 → 退出时不把系统代理恢复到死端口（浏览器仍能上网）。
"""
from __future__ import annotations

import json
import os
import signal
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from aimon import sysproxy  # noqa: E402
from e2e_test import Client, FakeOpenAI, UpstreamProxy, free_port, make_server_cert  # noqa: E402


def wait_for(cond, timeout, what):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.2)
    print(f"  超时：{what}")
    return False


def main() -> int:
    orig = sysproxy.read()
    backup = Path(tempfile.gettempdir()) / "aimon_sysproxy_test_backup.json"
    backup.write_text(json.dumps(orig.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"原系统代理已备份到 {backup}")

    tmp = Path(tempfile.mkdtemp(prefix="aimon_sys_"))
    cert, key, test_ca = make_server_cert(tmp / "servca")
    sp = free_port()
    srv = ThreadingHTTPServer(("127.0.0.1", sp), FakeOpenAI)
    sctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    sctx.load_cert_chain(cert, key)
    srv.socket = sctx.wrap_socket(srv.socket, server_side=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    up_port = free_port()
    up = UpstreamProxy(("127.0.0.1", up_port))
    threading.Thread(target=up.serve_forever, daemon=True).start()

    pp = free_port()
    cfg = {"listen_port": pp, "intercept_hosts": ["localhost"], "set_system_proxy": True, "keep_system_proxy": True,
           "upstream_proxy": "auto", "log_dir": str(tmp / "logs"), "cert_dir": str(tmp / "certs"),
           "notify": {"toast": False}}
    cfg_path = tmp / "config.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if "proxy" not in k.lower()}
    env["PYTHONIOENCODING"] = "utf-8"

    out: list[str] = []
    failures: list[str] = []

    def check(cond, msg):
        print(("  通过 " if cond else "  失败 ") + msg)
        if not cond:
            failures.append(msg)

    ours = lambda: sysproxy.points_to(sysproxy.read(), "127.0.0.1", pp)  # noqa: E731
    clash = sysproxy.ProxySettings(sysproxy.PROXY_TYPE_DIRECT | sysproxy.PROXY_TYPE_PROXY, f"127.0.0.1:{up_port}",
                                   orig.bypass or sysproxy.DEFAULT_BYPASS, orig.autoconfig)
    def launch(lines):
        p = subprocess.Popen(
            [sys.executable, str(ROOT / "run_monitor.py"), "--config", str(cfg_path),
             "--mitm-arg=--set", f"--mitm-arg=ssl_verify_upstream_trusted_ca={test_ca}"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env, creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)
        threading.Thread(target=lambda: [lines.append(l.decode("utf-8", "replace").rstrip()) for l in p.stdout],
                         daemon=True).start()
        return p

    def finish(p):
        p.send_signal(signal.CTRL_BREAK_EVENT)
        try:
            p.wait(20)
        except subprocess.TimeoutExpired:
            p.kill()
            failures.append("启动器没有退出")

    out2: list[str] = []
    proc = None
    try:
        # 从「系统代理关闭」开始（例如测试时开着 Clash 的系统代理）；结束时写回原设置
        sysproxy.write(sysproxy.ProxySettings(sysproxy.PROXY_TYPE_DIRECT, orig.server, orig.bypass, ""))
        proc = launch(out)
        check(wait_for(lambda: any("按 Ctrl+C 退出" in l for l in out), 40, "启动"), "启动")
        s = sysproxy.read()
        check(ours(), f"启动后系统代理指向本工具：{s.server}")
        check("localhost" not in s.bypass.split(";"), "监控域名已从绕过列表移除")
        check(any("上游代理：直连" in l for l in out), "原系统代理关闭 → 上游直连")

        c = Client(pp, sp, tmp / "certs" / "mitmproxy-ca-cert.pem")
        c.post("/v1/chat/completions", {"model": "gpt-4o"})
        check(not up.connects, "直连阶段没有经过上游代理")

        print("模拟 Clash 打开系统代理 …")
        sysproxy.write(clash)
        check(wait_for(lambda: any(f"→ http://127.0.0.1:{up_port}" in l for l in out), 10, "跟随新上游"), "检测到代理变化并切换上游")
        check(wait_for(ours, 10, "重新接管"), "系统代理重新指向本工具")
        check(wait_for(lambda: any(f"上游代理：http://127.0.0.1:{up_port}" in l for l in out), 30, "子进程重启"), "监控代理已按新上游重启")
        c.post("/v1/chat/completions", {"model": "gpt-4o"}, {"x-reply-model": "gpt-4o-mini"})
        check(f"localhost:{sp}" in up.connects, f"切换后流量经过新上游：{up.connects}")
    finally:
        if proc:
            finish(proc)
        after = sysproxy.read()
        check(after.to_dict() == clash.to_dict(), "退出后恢复成「用户最后的设置」（即模拟的 Clash 设置）")
        if after.to_dict() == clash.to_dict():
            print("再次启动，随后模拟 Clash 被强制结束 …")
            proc = launch(out2)
            try:
                check(wait_for(lambda: any("按 Ctrl+C 退出" in l for l in out2), 40, "启动"), "第二次启动")
                check(ours() and any(f"上游代理：http://127.0.0.1:{up_port}" in l for l in out2), "接管系统代理，上游为模拟的 Clash")
                up.shutdown()
                up.server_close()              # 端口不再有人监听
                check(wait_for(lambda: any("已临时改为直连" in l for l in out2), 25, "提醒"),
                      "提醒「上游代理连不上，已临时改为直连」")
                check(wait_for(lambda: any("上游代理：直连" in l for l in out2), 30, "改直连"), "监控代理已改为直连")
                st, _, _, _ = c.post("/v1/chat/completions", {"model": "gpt-4o"})
                check(st == 200, f"Clash 死掉后经过本工具的请求仍然成功（直连）：{st}")
                check(ours(), "系统代理仍指向本工具（继续监控）")
            finally:
                finish(proc)
            after = sysproxy.read()
            check(not after.proxy_enabled and after.server == clash.server,
                  f"退出后没有恢复到已失效的 Clash 端口（代理开关关闭、地址保留）：flags={after.flags} server={after.server}")
            check(sysproxy.dead_local_proxy(after) is None, "退出后系统代理不指向任何失效的本机端口（浏览器能直接上网）")
        sysproxy.write(orig)
        restored = sysproxy.read()
        check(restored.to_dict() == orig.to_dict(), "测试结束：系统代理已写回测试前的原始设置")
        if restored.to_dict() == orig.to_dict():
            backup.unlink(missing_ok=True)

    logs = []
    for f in (tmp / "logs").glob("*.jsonl"):
        logs += [json.loads(l) for l in f.read_text(encoding="utf-8").splitlines()]
    check([r["status"] for r in logs] == ["match", "mismatch", "match"], f"日志：{[r['status'] for r in logs]}")
    check(not (tmp / "state" / "proxy_backup.json").exists(), "正常退出后删除了代理备份文件")
    print("---- 启动器输出 ----")
    print("\n".join(out))
    print("---- 第二次启动的输出 ----")
    print("\n".join(out2))
    print("全部通过" if not failures else f"{len(failures)} 项失败")
    srv.shutdown()
    up.shutdown()
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
