"""端到端测试：假 OpenAI 服务器（HTTPS）+ 假上游代理 + 真实启动 run_monitor.py。

    .venv\\Scripts\\python.exe tests\\e2e_test.py

不修改系统代理、不安装证书、不发通知；所有文件写在临时目录。
"""
from __future__ import annotations

import base64
import gzip
import hashlib
import http.client
import ipaddress
import json
import os
import signal
import socket
import socketserver
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PY = sys.executable
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# ------------------------------------------------------------------ 证书

def make_server_cert(d: Path) -> tuple[Path, Path, Path]:
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    from mitmproxy.certs import CertStore

    store = CertStore.from_store(d, "testca", 2048)
    e = store.get_cert("localhost", [x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))])
    cert, key = d / "server.pem", d / "server.key"
    cert.write_bytes(e.cert.to_pem())
    key.write_bytes(e.privatekey.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                                               serialization.NoEncryption()))
    return cert, key, d / "testca-ca-cert.pem"


# ------------------------------------------------------------------ WebSocket 帧

def ws_send(write, payload: bytes, mask: bool, opcode: int = 1) -> None:
    hdr = bytearray([0x80 | opcode])
    n, mbit = len(payload), (0x80 if mask else 0)
    if n < 126:
        hdr.append(mbit | n)
    elif n < 65536:
        hdr += bytes([mbit | 126]) + n.to_bytes(2, "big")
    else:
        hdr += bytes([mbit | 127]) + n.to_bytes(8, "big")
    if mask:
        key = os.urandom(4)
        hdr += key
        payload = bytes(b ^ key[i % 4] for i, b in enumerate(payload))
    write(bytes(hdr) + payload)


def ws_recv(read) -> tuple[int, bytes]:
    b0, b1 = read(2)
    n = b1 & 0x7F
    if n == 126:
        n = int.from_bytes(read(2), "big")
    elif n == 127:
        n = int.from_bytes(read(8), "big")
    key = read(4) if b1 & 0x80 else None
    data = read(n)
    if key:
        data = bytes(b ^ key[i % 4] for i, b in enumerate(data))
    return b0 & 0x0F, data


# ------------------------------------------------------------------ 假 OpenAI 服务器

class FakeOpenAI(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _chunk(self, data: bytes) -> None:
        self.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
        self.wfile.flush()

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("content-length", 0))) or b"{}")
        reply = self.headers.get("x-reply-model", body.get("model"))
        mode = self.headers.get("x-mode", "")
        if mode == "late":
            time.sleep(3.0)           # 客户端会在回复头到达之前断开
        if mode == "error":
            data = json.dumps({"error": {"message": "rate limited"}}).encode()
            self.send_response(429)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if self.path.endswith("/responses"):
            events = [{"type": "response.created", "response": {"model": reply}},
                      {"type": "response.output_text.delta", "delta": "hi"},
                      {"type": "response.completed", "response": {"model": reply}}]
            sse = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.send_header("transfer-encoding", "chunked")
            if mode == "gzip":
                self.send_header("content-encoding", "gzip")
                sse = gzip.compress(sse)
            self.end_headers()
            self._chunk(sse)
            self._chunk(b"")
            return
        if not body.get("stream"):
            obj = {"id": "chatcmpl-1", "object": "chat.completion", "choices": []}
            if mode != "nomodel":
                obj["model"] = reply
            data = json.dumps(obj).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        self.send_response(200)
        self.send_header("content-type", "application/json" if mode == "sse_as_json" else "text/event-stream")
        self.send_header("transfer-encoding", "chunked")
        self.end_headers()
        for i in range(3):
            if mode in ("slow", "sse_as_json") and i:
                time.sleep(1.0)
            self._chunk(f"data: {json.dumps({'model': reply, 'choices': [{'delta': {'content': str(i)}}]})}\n\n".encode())
        self._chunk(b"data: [DONE]\n\n")
        self._chunk(b"")

    def do_GET(self):
        if self.headers.get("upgrade", "").lower() != "websocket":
            self.send_error(404)
            return
        accept = base64.b64encode(hashlib.sha1((self.headers["sec-websocket-key"] + WS_GUID).encode()).digest()).decode()
        self.send_response(101)
        self.send_header("upgrade", "websocket")
        self.send_header("connection", "Upgrade")
        self.send_header("sec-websocket-accept", accept)
        self.end_headers()
        self.wfile.flush()
        self.close_connection = True
        replies = json.loads(self.headers.get("x-reply-models", "[]"))
        i = 0
        while True:
            op, data = ws_recv(self.rfile.read)
            if op == 8:
                ws_send(self.wfile.write, data, False, 8)
                self.wfile.flush()
                return
            req = json.loads(data)
            reply = replies[i] if i < len(replies) else req.get("model")
            i += 1
            for ev in ({"type": "response.created", "response": {"model": reply}},
                       {"type": "response.output_text.delta", "delta": "x"},
                       {"type": "response.completed", "response": {"model": reply}}):
                ws_send(self.wfile.write, json.dumps(ev).encode(), False)
            self.wfile.flush()


# ------------------------------------------------------------------ 假上游代理（记录 CONNECT 目标）

class UpstreamProxy(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr):
        self.connects: list[str] = []
        super().__init__(addr, UpstreamHandler)


class UpstreamHandler(socketserver.BaseRequestHandler):
    def handle(self):
        c = self.request
        buf = b""
        while b"\r\n\r\n" not in buf:
            d = c.recv(4096)
            if not d:
                return
            buf += d
        head, rest = buf.split(b"\r\n\r\n", 1)
        method, target, _ = head.split(b"\r\n")[0].decode().split(" ")
        if method != "CONNECT":
            c.sendall(b"HTTP/1.1 405 x\r\ncontent-length: 0\r\n\r\n")
            return
        self.server.connects.append(target)
        host, port = target.rsplit(":", 1)
        s = socket.create_connection(("127.0.0.1" if host == "localhost" else host, int(port)))
        c.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
        if rest:
            s.sendall(rest)

        def pipe(a, b):
            try:
                while (d := a.recv(65536)):
                    b.sendall(d)
            except OSError:
                pass
            finally:
                for x in (a, b):
                    try:
                        x.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass

        t = threading.Thread(target=pipe, args=(s, c), daemon=True)
        t.start()
        pipe(c, s)
        t.join()


# ------------------------------------------------------------------ 客户端

class Client:
    def __init__(self, proxy_port: int, server_port: int, ca: Path):
        self.pp, self.sp = proxy_port, server_port
        self.ctx = ssl.create_default_context(cafile=str(ca))

    def post(self, path, body, headers=None, host="localhost", ctx=None):
        conn = http.client.HTTPSConnection("127.0.0.1", self.pp, context=ctx or self.ctx, timeout=20)
        conn.set_tunnel(host, self.sp)
        conn.request("POST", path, json.dumps(body), {"content-type": "application/json", **(headers or {})})
        r = conn.getresponse()
        t0 = time.monotonic()
        first = None
        data = b""
        while (chunk := r.read1(65536)):
            if first is None:
                first = time.monotonic() - t0
            data += chunk
        total = time.monotonic() - t0
        conn.close()
        return r.status, data, first, total

    def post_and_cancel(self, path, body, read_first: bool, wait: float = 0.8):
        """发出流式请求后主动断开：read_first=True 时读到第一个分片（含模型）再断开，否则立刻断开。"""
        conn = http.client.HTTPSConnection("127.0.0.1", self.pp, context=self.ctx, timeout=20)
        conn.set_tunnel("localhost", self.sp)
        conn.request("POST", path, json.dumps(body), {"content-type": "application/json",
                                                       "x-mode": "slow" if read_first else "late"})
        if read_first:
            r = conn.getresponse()
            first = r.read1(65536)
            assert b"data:" in first, first
        else:
            time.sleep(wait)          # 等请求已转发给服务器、正在等回复时再断开（服务器 1.5 秒后才回复）
        conn.sock.close()
        conn.close()

    def websocket(self, models_sent, replies):
        raw = socket.create_connection(("127.0.0.1", self.pp), timeout=20)
        raw.sendall(f"CONNECT localhost:{self.sp} HTTP/1.1\r\nHost: localhost:{self.sp}\r\n\r\n".encode())
        resp = b""
        while b"\r\n\r\n" not in resp:
            resp += raw.recv(4096)
        assert b" 200" in resp.split(b"\r\n")[0], resp
        s = self.ctx.wrap_socket(raw, server_hostname="localhost")
        key = base64.b64encode(os.urandom(16)).decode()
        s.sendall((f"GET /v1/responses HTTP/1.1\r\nHost: localhost:{self.sp}\r\nUpgrade: websocket\r\n"
                   f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n"
                   f"x-reply-models: {json.dumps(replies)}\r\n\r\n").encode())
        f = s.makefile("rb")
        status = f.readline()
        assert b"101" in status, status
        while f.readline() not in (b"\r\n", b""):
            pass
        for m in models_sent:
            ws_send(s.sendall, json.dumps({"type": "response.create", "model": m}).encode(), True)
            for _ in range(3):
                ws_recv(f.read)
        ws_send(s.sendall, b"\x03\xe8", True, 8)
        ws_recv(f.read)
        s.close()


# ------------------------------------------------------------------ 主流程

def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="aimon_e2e_"))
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
    cfg = {
        "listen_port": pp, "intercept_hosts": ["localhost"], "set_system_proxy": False,
        "log_dir": str(tmp / "logs"), "cert_dir": str(tmp / "certs"),
        "notify": {"toast": False},
    }
    cfg_path = tmp / "config.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

    out_lines: list[str] = []
    proc = subprocess.Popen(
        [PY, str(ROOT / "run_monitor.py"), "--config", str(cfg_path), "--no-system-proxy",
         "--upstream", f"http://127.0.0.1:{up_port}",
         "--mitm-arg=--set", f"--mitm-arg=ssl_verify_upstream_trusted_ca={test_ca}"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=dict(os.environ, PYTHONIOENCODING="utf-8"),
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
    )
    threading.Thread(target=lambda: [out_lines.append(l.decode("utf-8", "replace").rstrip()) for l in proc.stdout],
                     daemon=True).start()

    deadline = time.monotonic() + 40
    while not any("按 Ctrl+C 退出" in l for l in out_lines):
        if proc.poll() is not None or time.monotonic() > deadline:
            print("\n".join(out_lines))
            print("启动失败")
            return 1
        time.sleep(0.2)

    failures: list[str] = []

    def check(cond, msg):
        print(("  通过 " if cond else "  失败 ") + msg)
        if not cond:
            failures.append(msg)

    c = Client(pp, sp, tmp / "certs" / "mitmproxy-ca-cert.pem")
    try:
        print("发送测试请求：")
        st, _, _, _ = c.post("/v1/chat/completions", {"model": "gpt-4o"})
        check(st == 200, "a 非流式 gpt-4o → gpt-4o")
        c.post("/v1/chat/completions", {"model": "gpt-4o"}, {"x-reply-model": "gpt-4o-2024-08-06"})
        c.post("/v1/chat/completions", {"model": "gpt-4o", "stream": True}, {"x-reply-model": "gpt-4o-mini"})
        st, data, first, total = c.post("/v1/chat/completions", {"model": "gpt-4.1", "stream": True}, {"x-mode": "slow"})
        check(data.count(b"data:") == 4, f"d 流式内容完整转发（收到 {data.count(b'data:')} 个事件）")
        check(first is not None and first < 0.8 and total > 1.8, f"d 流式实时转发：首块 {first:.2f}s，总计 {total:.2f}s")
        st, data, first, total = c.post("/v1/chat/completions", {"model": "gpt-4.1", "stream": True},
                                        {"x-mode": "sse_as_json"})
        check(first is not None and first < 0.8 and total > 1.8,
              f"k content-type 非 SSE 的流也实时转发：首块 {first:.2f}s，总计 {total:.2f}s")
        st, data, _, _ = c.post("/v1/responses", {"model": "gpt-5", "stream": True},
                                {"x-reply-model": "gpt-4.1", "x-mode": "gzip"})
        check(gzip.decompress(data).count(b"response.completed") >= 1, "e gzip 压缩的流原样转发给客户端")
        c.post("/v1/chat/completions", {"model": "gpt-4o"}, {"x-mode": "nomodel"})
        st, _, _, _ = c.post("/v1/chat/completions", {"model": "gpt-4o"}, {"x-mode": "error"})
        check(st == 429, "g 错误状态码原样返回")
        c.post("/v1/chat/completions", {"model": "claude-3-5-sonnet"}, {"x-reply-model": "gpt-4o"})
        c.websocket(["gpt-5", "gpt-5"], ["gpt-5-mini", "gpt-5"])
        # 客户端收到回复（含模型）后主动断开：ChatGPT 网页的常见行为，应按收到的内容判定，而不是「请求失败」
        c.post_and_cancel("/v1/chat/completions", {"model": "gpt-4o", "stream": True}, read_first=True)
        time.sleep(2.5)
        # 客户端在回复到达前断开：记为「未完成」
        c.post_and_cancel("/v1/chat/completions", {"model": "gpt-4o", "stream": True}, read_first=False)
        time.sleep(2.5)
        # 不在 intercept_hosts 里的地址：应当原样透传（客户端只信任测试服务器自己的 CA，若被解密就会握手失败）
        st, _, _, _ = c.post("/v1/chat/completions", {"model": "gpt-4o"}, {"x-reply-model": "gpt-3.5-turbo"},
                             host="127.0.0.1", ctx=ssl.create_default_context(cafile=str(test_ca)))
        check(st == 200, "j 未列入监控的域名透传（未被解密）")
        time.sleep(1.5)
    finally:
        proc.send_signal(signal.CTRL_BREAK_EVENT)
        try:
            proc.wait(20)
        except subprocess.TimeoutExpired:
            proc.kill()
            failures.append("启动器 20 秒内没有退出")

    logs = []
    for f in (tmp / "logs").glob("*.jsonl"):
        logs += [json.loads(l) for l in f.read_text(encoding="utf-8").splitlines()]
    got = [(r["kind"], r["request_model"], tuple(r["response_models"]), r["status"]) for r in logs]
    expected = [
        ("chat.completions", "gpt-4o", ("gpt-4o",), "match"),
        ("chat.completions", "gpt-4o", ("gpt-4o-2024-08-06",), "match"),
        ("chat.completions", "gpt-4o", ("gpt-4o-mini",), "mismatch"),
        ("chat.completions", "gpt-4.1", ("gpt-4.1",), "match"),
        ("chat.completions", "gpt-4.1", ("gpt-4.1",), "match"),
        ("responses", "gpt-5", ("gpt-4.1",), "mismatch"),
        ("chat.completions", "gpt-4o", (), "no_response_model"),
        ("chat.completions", "gpt-4o", (), "error"),
        ("websocket", "gpt-5", ("gpt-5-mini",), "mismatch"),
        ("websocket", "gpt-5", ("gpt-5",), "match"),
        ("chat.completions", "gpt-4o", ("gpt-4o",), "match"),
        ("chat.completions", "gpt-4o", (), "incomplete"),
    ]
    print("日志核对：")
    check(got == expected, "日志条目与预期一致（claude 请求和透传请求不应出现）")
    if got != expected:
        for g in got:
            print("    实际", g)
    cancel = [r for r in logs if r["status"] in ("match", "incomplete") and "关闭" in (r["reason"] or "")]
    for r in cancel:
        print(f"    断开记录：{r['status']} http_status={r['http_status']} reason={r['reason']}")
    check(len(cancel) == 2 and cancel[0]["http_status"] == 200, "客户端主动断开的两条记录原因说明正确")
    me = f"({os.getpid()})"
    check(all(r["client"] and r["client"].endswith(me) for r in logs), f"来源进程识别为本测试进程 {me}：{logs[0]['client'] if logs else None}")
    check(sum(r["streamed"] for r in logs) == 8, f"流式标记（{sum(r['streamed'] for r in logs)}）")
    check(f"localhost:{sp}" in up.connects and f"127.0.0.1:{sp}" in up.connects,
          f"所有流量都经过上游代理：{sorted(set(up.connects))}")
    check(any("不一致" in l and "gpt-4o-mini" in l for l in out_lines), "控制台打印了不一致提示")
    check(proc.returncode is not None, f"启动器已退出（退出码 {proc.returncode}）")
    print("---- 启动器输出 ----")
    print("\n".join(out_lines))
    print("--------------------")
    print("全部通过" if not failures else f"{len(failures)} 项失败")
    srv.shutdown()
    up.shutdown()
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
