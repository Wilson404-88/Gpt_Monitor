"""内存基准：真实启动打包好的 AIMonitor.exe（或源码版），跑一组固定负载，记录托盘进程和 mitmdump 子进程的内存。

    .venv\\Scripts\\python.exe tests\\bench_memory.py [exe 路径 | --source]

不改系统代理和环境变量。负载：
  1. 空闲：启动后静置
  2. AI 回复：20 次 8 MB 的流式回复 + 200 次小请求
  3. 非 AI 大流量（同一个被解密的域名上）：3 次 100 MB 下载 + 2 次 50 MB 上传
  4. 长连接 WebSocket：一条连接上 20000 条 1 KB 消息，连接保持打开时测量
  5. 打开主窗口
证书用临时目录，没有装进系统，所以全程开着证书安装引导窗口，托盘的「空闲」包含这个窗口。
"""
from __future__ import annotations

import base64
import ctypes
import hashlib
import http.client
import json
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from ctypes import wintypes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from aimon import procinfo  # noqa: E402
from e2e_test import WS_GUID, free_port, make_server_cert, ws_recv  # noqa: E402

MB = 1024 * 1024


# ------------------------------------------------------------------ 进程内存

class PMC(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t),
                ("PrivateUsage", ctypes.c_size_t)]


def mem(pid: int) -> dict:
    k = ctypes.windll.kernel32
    h = k.OpenProcess(0x1000 | 0x0010, False, pid)    # QUERY_LIMITED_INFORMATION | VM_READ
    c = PMC()
    c.cb = ctypes.sizeof(PMC)
    try:
        ctypes.windll.psapi.GetProcessMemoryInfo(h, ctypes.byref(c), c.cb)
    finally:
        k.CloseHandle(h)
    return {"ws": c.WorkingSetSize / MB, "peak": c.PeakWorkingSetSize / MB, "private": c.PrivateUsage / MB}


# ------------------------------------------------------------------ 假服务器

class Server(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _chunk(self, data: bytes) -> None:
        self.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")

    def do_POST(self):
        n = int(self.headers.get("content-length", 0))
        if self.path.startswith("/upload"):
            while n:
                n -= len(self.rfile.read(min(n, MB)))
            body = b"{}"
            self.send_response(200)
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        req = json.loads(self.rfile.read(n) or b"{}")
        model = req.get("model", "gpt-4o")
        if req.get("stream"):
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.send_header("transfer-encoding", "chunked")
            self.end_headers()
            self._chunk(f"data: {json.dumps({'type': 'response.created', 'response': {'model': model}})}\n\n".encode())
            delta = "x" * 16384
            ev = f"data: {json.dumps({'type': 'response.output_text.delta', 'delta': delta})}\n\n".encode()
            for _ in range(int(req.get("size_mb", 1) * MB / len(ev))):
                self._chunk(ev)
            self._chunk(f"data: {json.dumps({'type': 'response.completed', 'response': {'model': model}})}\n\n".encode())
            self._chunk(b"")
            return
        body = json.dumps({"model": model, "choices": [{"message": {"content": "hi"}}]}).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.headers.get("upgrade", "").lower() == "websocket":
            accept = base64.b64encode(hashlib.sha1((self.headers["sec-websocket-key"] + WS_GUID).encode()).digest())
            self.send_response(101)
            self.send_header("upgrade", "websocket")
            self.send_header("connection", "Upgrade")
            self.send_header("sec-websocket-accept", accept.decode())
            self.end_headers()
            self.wfile.flush()
            self.close_connection = True
            while True:
                op, data = ws_recv(self.rfile.read)
                if op == 8:
                    self.wfile.write(b"\x88\x02" + data[:2])
                    self.wfile.flush()
                    return
                if data == b"ping":
                    self.wfile.write(b"\x81\x04pong")
                    self.wfile.flush()
        size = int(self.path.split("mb=")[1]) * MB if "mb=" in self.path else 0
        self.send_response(200)
        self.send_header("content-type", "application/octet-stream")
        self.send_header("content-length", str(size))
        self.end_headers()
        block = b"\0" * MB
        for _ in range(size // MB):
            self.wfile.write(block)


class DualServer(ThreadingHTTPServer):
    # 只监听 127.0.0.1 时，mitmproxy 连 localhost 会先试 ::1，被拒后约 2 秒才回退 IPv4，每个请求都多等 2 秒
    address_family = socket.AF_INET6
    daemon_threads = True


# ------------------------------------------------------------------ 客户端（经代理）

class Client:
    def __init__(self, pp: int, sp: int, ca: Path):
        self.pp, self.sp = pp, sp
        self.ctx = ssl.create_default_context(cafile=str(ca))

    def _conn(self) -> http.client.HTTPSConnection:
        c = http.client.HTTPSConnection("127.0.0.1", self.pp, context=self.ctx, timeout=120)
        c.set_tunnel("localhost", self.sp)
        return c

    def request(self, method: str, path: str, body: bytes | None = None, headers: dict | None = None) -> int:
        c = self._conn()
        c.request(method, path, body, headers or {})
        r = c.getresponse()
        while r.read1(MB):
            pass
        c.close()
        return r.status

    def post_json(self, path: str, obj: dict) -> int:
        return self.request("POST", path, json.dumps(obj).encode(), {"content-type": "application/json"})

    def upload(self, mb: int) -> int:
        c = self._conn()
        c.putrequest("POST", "/upload")
        c.putheader("content-length", str(mb * MB))
        c.putheader("content-type", "application/octet-stream")
        c.endheaders()
        block = b"\0" * MB
        for _ in range(mb):
            c.send(block)
        r = c.getresponse()
        r.read()
        c.close()
        return r.status

    def websocket(self, count: int, size: int):
        raw = socket.create_connection(("127.0.0.1", self.pp), timeout=60)
        raw.sendall(f"CONNECT localhost:{self.sp} HTTP/1.1\r\nHost: localhost:{self.sp}\r\n\r\n".encode())
        resp = b""
        while b"\r\n\r\n" not in resp:
            resp += raw.recv(4096)
        s = self.ctx.wrap_socket(raw, server_hostname="localhost")
        key = base64.b64encode(b"0123456789abcdef").decode()
        s.sendall((f"GET /ws HTTP/1.1\r\nHost: localhost:{self.sp}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                   f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        f = s.makefile("rb")
        assert b"101" in f.readline()
        while f.readline() not in (b"\r\n", b""):
            pass
        # 掩码全 0，异或后不变，省去逐字节计算
        frame = bytes([0x82, 0x80 | 126]) + size.to_bytes(2, "big") + b"\0\0\0\0" + b"m" * size
        for i in range(count):
            s.sendall(frame)
        s.sendall(bytes([0x81, 0x84]) + b"\0\0\0\0" + b"ping")     # 等服务器收完
        assert ws_recv(f.read)[1] == b"pong"
        return s, f


# ------------------------------------------------------------------ 主流程

def main() -> int:
    arg = sys.argv[1] if len(sys.argv) > 1 else str(ROOT / "dist" / "AIMonitor" / "AIMonitor.exe")
    cmd = [str(ROOT / ".venv" / "Scripts" / "pythonw.exe"), str(ROOT / "tray_app.py")] if arg == "--source" else [arg]
    tmp = Path(tempfile.mkdtemp(prefix="aimon_bench_"))
    cert, key, test_ca = make_server_cert(tmp / "servca")
    sp = free_port()
    srv = DualServer(("::1", sp), Server)
    sctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    sctx.load_cert_chain(cert, key)
    srv.socket = sctx.wrap_socket(srv.socket, server_side=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    pp = free_port()
    certs = tmp / "certs"
    certs.mkdir()
    (certs / "config.yaml").write_text(f"ssl_verify_upstream_trusted_ca: '{test_ca}'\n", encoding="utf-8")
    cfg_path = tmp / "config.json"
    cfg_path.write_text(json.dumps({
        "listen_port": pp, "intercept_hosts": ["localhost"], "set_system_proxy": False, "cli_env": False,
        "upstream_proxy": "none", "log_dir": str(tmp / "logs"), "cert_dir": str(certs), "notify": {"toast": False},
    }), encoding="utf-8")

    proc = subprocess.Popen(cmd + ["--config", str(cfg_path)])
    rows: list[tuple[str, dict, dict]] = []
    try:
        deadline = time.monotonic() + 60
        while not procinfo.listening_pid(pp):
            if time.monotonic() > deadline or proc.poll() is not None:
                print("启动失败")
                return 1
            time.sleep(0.3)
        child = procinfo.listening_pid(pp)
        c = Client(pp, sp, certs / "mitmproxy-ca-cert.pem")

        def snap(name: str):
            time.sleep(3)
            rows.append((name, mem(proc.pid), mem(child)))
            t, m = rows[-1][1], rows[-1][2]
            print(f"{name:<22} 托盘 {t['private']:6.1f} MB   子进程 {m['private']:6.1f} MB（工作集 {m['ws']:6.1f}，峰值 {m['peak']:6.1f}）",
                  flush=True)

        time.sleep(5)
        snap("1 空闲")
        t0 = time.monotonic()
        for _ in range(20):
            assert c.post_json("/v1/responses", {"model": "gpt-4o", "stream": True, "size_mb": 8}) == 200
        for _ in range(200):
            assert c.post_json("/v1/chat/completions", {"model": "gpt-4o"}) == 200
        t_ai = time.monotonic() - t0
        snap("2 AI 回复后")
        t0 = time.monotonic()
        for _ in range(3):
            assert c.request("GET", "/big?mb=100") == 200
        for _ in range(2):
            assert c.upload(50) == 200
        t_big = time.monotonic() - t0
        snap("3 非 AI 大流量后")
        s, f = c.websocket(20000, 1024)
        snap("4 WebSocket 保持中")
        s.sendall(bytes([0x88, 0x82]) + b"\0\0\0\0" + b"\x03\xe8")
        ws_recv(f.read)
        s.close()
        snap("5 全部结束后")
        subprocess.run(cmd + ["--config", str(cfg_path)], timeout=30)       # 再次启动：已在运行的实例打开主窗口
        snap("6 打开主窗口")
        n = sum(1 for _ in (tmp / "logs").glob("*.jsonl") for _ in _.open(encoding="utf-8"))
        print(f"耗时：AI 负载 {t_ai:.1f} s，非 AI 大流量 {t_big:.1f} s；日志记录 {n} 条（应为 220）")
        (tmp / "result.json").write_text(json.dumps(rows), encoding="utf-8")
        print(f"结果：{tmp / 'result.json'}")
        return 0 if n == 220 else 1
    finally:
        proc.kill()
        proc.wait(10)
        srv.shutdown()


if __name__ == "__main__":
    sys.exit(main())
