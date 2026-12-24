"""端到端测试：本工具 → 真实的 Clash 内核 → 假 OpenAI 服务器（不修改系统代理）。

    .venv\\Scripts\\python.exe tests\\e2e_clash_test.py <clash 或 mihomo 内核 exe 的路径>

Clash 用临时目录里的最小配置（mode: direct、随机端口）单独启动，不读也不改你的 Clash 配置。
覆盖：经 Clash 的普通 / 流式请求、Clash 被结束后提醒「上游连不上」、Clash 重新启动后自动恢复。
"""
from __future__ import annotations

import json
import http.client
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
sys.path.insert(0, str(ROOT / "tests"))

from e2e_test import Client, FakeOpenAI, free_port, make_server_cert  # noqa: E402


def wait_for(cond, timeout, what):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.2)
    print(f"  超时：{what}")
    return False


class Clash:
    def __init__(self, exe: Path, home: Path, port: int):
        self.exe, self.home, self.port = exe, home, port
        self.lines: list[str] = []
        self.proc: subprocess.Popen | None = None
        home.mkdir(parents=True, exist_ok=True)
        (home / "config.yaml").write_text(
            f"mixed-port: {port}\nallow-lan: false\nmode: direct\nlog-level: debug\nipv6: false\n", encoding="utf-8")

    def start(self) -> bool:
        self.proc = subprocess.Popen([str(self.exe), "-d", str(self.home), "-f", str(self.home / "config.yaml")],
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     creationflags=subprocess.CREATE_NO_WINDOW)
        threading.Thread(target=lambda: [self.lines.append(l.decode("utf-8", "replace").rstrip())
                                         for l in self.proc.stdout], daemon=True).start()
        ok = wait_for(lambda: any("listening" in l.lower() for l in self.lines) or self.proc.poll() is not None,
                      15, "Clash 启动") and self.proc.poll() is None
        if not ok:
            self.kill()
        return ok

    def kill(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(10)

    def saw(self, host_port: str) -> bool:
        return any(host_port in l for l in self.lines)


def main() -> int:
    exe = Path(sys.argv[1] if len(sys.argv) > 1 else os.environ.get("AIMON_CLASH_CORE", ""))
    if not exe.is_file():
        print("用法：e2e_clash_test.py <clash/mihomo 内核 exe>")
        return 2
    tmp = Path(tempfile.mkdtemp(prefix="aimon_clash_"))
    cert, key, test_ca = make_server_cert(tmp / "servca")
    sp = free_port()
    srv = ThreadingHTTPServer(("127.0.0.1", sp), FakeOpenAI)
    sctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    sctx.load_cert_chain(cert, key)
    srv.socket = sctx.wrap_socket(srv.socket, server_side=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    failures: list[str] = []

    def check(cond, msg):
        print(("  通过 " if cond else "  失败 ") + msg)
        if not cond:
            failures.append(msg)

    cp = free_port()
    clash = Clash(exe, tmp / "clash", cp)
    if not clash.start():
        print("\n".join(clash.lines))
        print("Clash 内核启动失败")
        return 1
    print(f"Clash 内核已启动：{clash.lines[0] if clash.lines else ''}")

    pp = free_port()
    cfg = {"listen_port": pp, "intercept_hosts": ["localhost"], "set_system_proxy": False,
           "upstream_proxy": f"http://127.0.0.1:{cp}", "log_dir": str(tmp / "logs"), "cert_dir": str(tmp / "certs"),
           "notify": {"toast": False}}
    cfg_path = tmp / "config.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if "proxy" not in k.lower()}
    env["PYTHONIOENCODING"] = "utf-8"
    out: list[str] = []
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "run_monitor.py"), "--config", str(cfg_path),
         "--mitm-arg=--set", f"--mitm-arg=ssl_verify_upstream_trusted_ca={test_ca}"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env, creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)
    threading.Thread(target=lambda: [out.append(l.decode("utf-8", "replace").rstrip()) for l in proc.stdout],
                     daemon=True).start()
    try:
        check(wait_for(lambda: any("按 Ctrl+C 退出" in l for l in out), 40, "启动"), "监控启动")
        check(any(f"上游代理：http://127.0.0.1:{cp}" in l for l in out), "上游为 Clash")
        c = Client(pp, sp, tmp / "certs" / "mitmproxy-ca-cert.pem")
        st, data, _, _ = c.post("/v1/chat/completions", {"model": "gpt-4o"})
        check(st == 200 and b"gpt-4o" in data, f"经 Clash 的普通请求：{st}")
        check(wait_for(lambda: clash.saw(f"localhost:{sp}") or clash.saw(f"127.0.0.1:{sp}"), 5, "Clash 日志"),
              "Clash 日志里有这条连接（流量确实经过 Clash）")
        st, data, first, total = c.post("/v1/chat/completions", {"model": "gpt-4o", "stream": True}, {"x-mode": "slow"})
        check(st == 200 and first is not None and first < total - 0.5,
              f"经 Clash 的流式回复逐段到达：首段 {first and round(first, 2)} s / 共 {round(total, 2)} s")
        dead = Client(pp, free_port(), tmp / "certs" / "mitmproxy-ca-cert.pem")
        try:
            st, _, _, _ = dead.post("/v1/chat/completions", {"model": "gpt-4o"})
        except OSError as e:
            st = type(e).__name__
        print(f"  经 Clash 连一个没人监听的目标：{st}")

        print("结束 Clash 内核 …")
        clash.kill()
        check(wait_for(lambda: any("连不上" in l for l in out), 25, "提醒上游连不上"), "提醒「上游代理连不上」")
        print("重新启动 Clash 内核 …")
        check(clash.start(), "Clash 重新启动")
        check(wait_for(lambda: any("已恢复" in l for l in out), 25, "上游恢复"), "检测到上游已恢复")
        st, data, _, _ = c.post("/v1/chat/completions", {"model": "gpt-4o"}, {"x-reply-model": "gpt-4o-mini"})
        check(st == 200, f"Clash 恢复后请求正常：{st}")
        # 不信任本工具根证书的程序（如 Codex）：第一次失败后，之后的连接经 Clash 直接放行
        untrusting = Client(pp, sp, test_ca)
        try:
            untrusting.post("/v1/chat/completions", {"model": "gpt-4o"})
            first_failed = False
        except ssl.SSLError:
            first_failed = True
        try:
            st, data, _, _ = untrusting.post("/v1/chat/completions", {"model": "gpt-4o"})
        except (OSError, http.client.HTTPException) as e:
            st, data = type(e).__name__, b""
        check(first_failed and st == 200 and b"gpt-4o" in data, f"不信任根证书的程序重试时经 Clash 直接放行：{st}")
    finally:
        proc.send_signal(signal.CTRL_BREAK_EVENT)
        try:
            proc.wait(20)
        except subprocess.TimeoutExpired:
            proc.kill()
            failures.append("启动器没有退出")
        clash.kill()
        srv.shutdown()

    logs = []
    for f in (tmp / "logs").glob("*.jsonl"):
        logs += [json.loads(l) for l in f.read_text(encoding="utf-8").splitlines()]
    check([r["status"] for r in logs] == ["match", "match", "error", "mismatch"], f"日志：{[r['status'] for r in logs]}")
    err = [r for r in logs if r["status"] == "error"]
    check(bool(err) and "经上游代理" in err[0].get("reason", ""), f"目标连不上时提示与上游代理有关：{err and err[0].get('reason')}")
    print("---- 启动器输出 ----")
    print("\n".join(out))
    print("全部通过" if not failures else f"{len(failures)} 项失败")
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
