"""单元测试：python -m unittest discover -s tests -p "test_*.py" """
import argparse
import json
import time
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import run_monitor  # noqa: E402
from aimon import service as svc  # noqa: E402
from aimon import gpt_rules as gr  # noqa: E402
from aimon import sysproxy  # noqa: E402
from aimon import codexenv, procinfo, userenv  # noqa: E402
from aimon.config import DEFAULTS, load_config, update_config  # noqa: E402


def sse(*objs, done=True):
    s = "".join(f"data: {json.dumps(o)}\n\n" for o in objs)
    return (s + ("data: [DONE]\n\n" if done else "")).encode()


class ClassifyTest(unittest.TestCase):
    def test_endpoints(self):
        c = gr.classify_endpoint
        self.assertEqual(c("POST", "api.openai.com", "/v1/chat/completions"), gr.KIND_CHAT)
        self.assertEqual(c("POST", "relay.example.com", "/chat/completions?x=1"), gr.KIND_CHAT)
        self.assertEqual(c("POST", "api.openai.com", "/v1/responses"), gr.KIND_RESPONSES)
        self.assertEqual(c("POST", "chatgpt.com", "/backend-api/codex/responses"), gr.KIND_RESPONSES)
        self.assertEqual(c("POST", "chatgpt.com", "/backend-api/conversation"), gr.KIND_CHATGPT_WEB)
        self.assertEqual(c("POST", "chatgpt.com", "/backend-api/f/conversation"), gr.KIND_CHATGPT_WEB)
        self.assertEqual(c("POST", "chatgpt.com", "/backend-anon/f/conversation"), gr.KIND_CHATGPT_WEB)   # 未登录
        self.assertEqual(c("POST", "chatgpt.com", "/backend-anon/conversation"), gr.KIND_CHATGPT_WEB)
        self.assertEqual(c("POST", "api.openai.com", "/v1/completions"), gr.KIND_COMPLETIONS)
        self.assertIsNone(c("GET", "api.openai.com", "/v1/models"))
        self.assertIsNone(c("POST", "api.openai.com", "/v1/embeddings"))

    def test_gpt_filter(self):
        p = DEFAULTS["gpt_model_pattern"]
        for m in ("gpt-4o", "GPT-5", "o3-mini", "o1", "chatgpt-4o-latest", "gpt-5-codex", "openai/gpt-4o", "ft:gpt-4o-mini:org::x"):
            self.assertTrue(gr.is_gpt_model(m, p), m)
        for m in ("claude-sonnet-4", "gemini-2.5-pro", "deepseek-chat", "", None):
            self.assertFalse(gr.is_gpt_model(m, p), m)


class ExtractTest(unittest.TestCase):
    def test_chat_json(self):
        body = json.dumps({"id": "x", "model": "gpt-4o-2024-08-06", "choices": []}).encode()
        self.assertEqual(gr.collect_response_models(gr.parse_payloads(body, "application/json")), ["gpt-4o-2024-08-06"])

    def test_chat_sse_two_models(self):
        body = sse({"model": "gpt-4o", "choices": []}, {"model": "gpt-4o-mini", "choices": []})
        self.assertEqual(gr.collect_response_models(gr.parse_payloads(body, "text/event-stream")), ["gpt-4o", "gpt-4o-mini"])

    def test_responses_sse(self):
        body = (b"event: response.created\ndata: " + json.dumps({"type": "response.created", "response": {"model": "gpt-5"}}).encode()
                + b"\n\nevent: response.output_text.delta\ndata: {\"type\":\"response.output_text.delta\",\"delta\":\"hi\"}\n\n")
        self.assertEqual(gr.collect_response_models(gr.parse_payloads(body, "text/event-stream")), ["gpt-5"])

    def test_content_type_not_sse(self):
        # 中转站流式回复但 content-type 写成 application/json
        body = sse({"model": "gpt-4o"})
        self.assertEqual(gr.collect_response_models(gr.parse_payloads(body, "application/json")), ["gpt-4o"])

    def test_chatgpt_web(self):
        body = sse(
            "v1",
            {"p": "", "o": "add", "v": {"message": {"metadata": {"model_slug": "gpt-5", "default_model_slug": "auto"}}}},
            {"p": "/message/metadata/model_slug", "o": "replace", "v": "gpt-5-mini"},
            {"o": "patch", "v": [{"p": "/message/metadata", "o": "append", "v": {"resolved_model_slug": "gpt-5-mini"}}]},
        )
        self.assertEqual(gr.collect_response_models(gr.parse_payloads(body, "text/event-stream")), ["gpt-5", "gpt-5-mini"])

    def test_tool_args_not_mistaken(self):
        body = json.dumps({"model": "gpt-4o", "choices": [{"message": {"tool_calls": [
            {"function": {"arguments": json.dumps({"model": "claude"})}}]}}]}).encode()
        self.assertEqual(gr.collect_response_models(gr.parse_payloads(body)), ["gpt-4o"])


class ScannerTest(unittest.TestCase):
    """ModelScanner 边收边解析的结果，必须与整段缓存后解析（旧做法）一致，不论分块怎么切。"""

    CASES = [
        (json.dumps({"id": "x", "model": "gpt-4o-2024-08-06", "choices": []}).encode(), "application/json"),
        (sse({"model": "gpt-4o", "choices": []}, {"model": "gpt-4o-mini", "choices": []}), "text/event-stream"),
        (b"event: response.created\r\ndata: " + json.dumps({"type": "response.created", "response": {"model": "gpt-5"}}).encode()
         + b"\r\n\r\nevent: response.output_text.delta\r\ndata: {\"delta\":\"hi\"}\r\n\r\n", "text/event-stream"),
        (sse({"model": "gpt-4o"}), "application/json"),                      # content-type 写错的流
        (b"\n\n  " + sse({"model": "gpt-4.1"}), ""),                          # 开头有空白、没有 content-type
        (sse("v1", {"p": "", "o": "add", "v": {"message": {"metadata": {"model_slug": "gpt-5"}}}},
             {"p": "/message/metadata/model_slug", "o": "replace", "v": "gpt-5-mini"}), "text/event-stream"),
        (b'{"model": "gpt-4o"}\n{"model": "gpt-4o-mini"}\n', "application/x-ndjson"),
        (b'data: {"model": "gpt-4o",\ndata:  "choices": []}\n\n', "text/event-stream"),   # 多行 data
        (b'data: {"model": "gpt-4o"}', "text/event-stream"),                  # 结尾没有空行
        (b"", "text/event-stream"),
    ]

    def scan(self, body: bytes, ctype: str, step: int, limit: int = 1 << 20) -> list[str]:
        s = gr.ModelScanner(ctype, limit)
        for i in range(0, len(body), step):
            s.feed(body[i:i + step])
        return s.finish()

    def test_same_as_full_parse_any_chunking(self):
        for body, ctype in self.CASES:
            want = gr.collect_response_models(gr.parse_payloads(body, ctype)) if body else []
            for step in (1, 2, 3, 7, 64, 1 << 20):
                self.assertEqual(self.scan(body, ctype, step), want, (body[:60], step))

    def test_oversized_event_dropped_others_kept(self):
        big = {"type": "response.output_text.delta", "delta": "x" * 5000}
        body = sse({"type": "response.created", "response": {"model": "gpt-5"}}, big,
                   {"type": "response.completed", "response": {"model": "gpt-5-mini"}})
        s = gr.ModelScanner("text/event-stream", limit=1000)
        for i in range(0, len(body), 300):
            s.feed(body[i:i + 300])
        self.assertEqual(s.finish(), ["gpt-5", "gpt-5-mini"])
        self.assertTrue(s.truncated)

    def test_memory_bounded_for_long_stream(self):
        ev = sse({"type": "response.output_text.delta", "delta": "y" * 1000})
        s = gr.ModelScanner("text/event-stream", limit=1 << 20)
        s.feed(sse({"type": "response.created", "response": {"model": "gpt-5"}}))
        for _ in range(5000):          # 约 5 MB
            s.feed(ev)
            self.assertLess(len(s._line) + s._data_len, 4096)
        self.assertEqual(s.finish(), ["gpt-5"])

    def test_keep_raw_for_debug_dump(self):
        body = sse({"model": "gpt-4o"})
        s = gr.ModelScanner("text/event-stream", keep_raw=True)
        s.feed(body)
        self.assertEqual(bytes(s.raw), body)

    def test_response_tap_decompresses_stream(self):
        import gzip
        import brotli
        from aimon.addon import ResponseTap
        body = sse({"type": "response.created", "response": {"model": "gpt-5"}},
                   {"type": "response.completed", "response": {"model": "gpt-5"}})
        for enc, data in (("gzip", gzip.compress(body)), ("br", brotli.compress(body)), ("", body)):
            tap = ResponseTap({"content-type": "text/event-stream", "content-encoding": enc}, 1 << 20)
            out = b"".join(tap(data[i:i + 5]) for i in range(0, len(data), 5))
            self.assertEqual(out, data, enc)          # 转发给客户端的字节原样不变
            self.assertEqual(tap.finish(), ["gpt-5"], enc)


class CompareTest(unittest.TestCase):
    rules = gr.Rules()

    def v(self, req, resp, rules=None):
        return gr.compare_models(req, resp, rules or self.rules).status

    def test_cases(self):
        self.assertEqual(self.v("gpt-4o", ["gpt-4o"]), "match")
        self.assertEqual(self.v("gpt-4o", ["gpt-4o-2024-08-06"]), "match")
        self.assertEqual(self.v("gpt-4", ["gpt-4-0613"]), "match")
        self.assertEqual(self.v("openai/gpt-4o", ["gpt-4o"]), "match")
        self.assertEqual(self.v("gpt-4o", ["gpt-4o-mini"]), "mismatch")
        self.assertEqual(self.v("gpt-4o", ["gpt-4o-mini-2024-07-18"]), "mismatch")
        self.assertEqual(self.v("gpt-5", ["gpt-5", "gpt-4.1"]), "mismatch")
        self.assertEqual(self.v("gpt-4o", ["claude-3-5-sonnet"]), "mismatch")
        self.assertEqual(self.v("gpt-4o", []), "no_response_model")
        self.assertEqual(self.v("auto", ["gpt-5"]), "unverifiable")
        self.assertEqual(self.v(None, ["gpt-5"]), "unverifiable")
        self.assertEqual(self.v("gpt-4o", ["gpt-4o-2024-08-06"], gr.Rules(allow_snapshot_suffix=False)), "mismatch")
        self.assertEqual(self.v("gpt-5", ["gpt-5-thinking"], gr.Rules(aliases={"gpt-5": ["gpt-5-thinking*"]})), "match")


class ProxyHelpersTest(unittest.TestCase):
    def test_upstream_parse(self):
        P = sysproxy.ProxySettings
        up = sysproxy.upstream_from_settings
        self.assertEqual(up(P(3, "127.0.0.1:7890")), ("http://127.0.0.1:7890", None))
        self.assertEqual(up(P(3, "http=127.0.0.1:1;https=127.0.0.1:2")), ("http://127.0.0.1:2", None))
        self.assertEqual(up(P(1, "127.0.0.1:7890"))[0], None)
        self.assertIsNone(up(P(3, "socks=127.0.0.1:1080"))[0])
        self.assertEqual(up(P(3, "localhost:7890"))[0], "http://127.0.0.1:7890")     # 避免 ::1 回退的 2 秒
        with mock.patch.object(sysproxy, "pac_proxy_for", return_value=(None, "读取失败")):
            self.assertIsNone(up(P(5, "", "", "http://x/pac"))[0])
            # PAC 失败但手动代理也开着：用手动代理（与 Windows 的优先级一致）
            self.assertEqual(up(P(7, "127.0.0.1:7890", "", "http://x/pac"))[0], "http://127.0.0.1:7890")
        with mock.patch.object(sysproxy, "pac_proxy_for", return_value=("127.0.0.1:7897", None)):
            self.assertEqual(up(P(5, "", "", "http://x/pac")), ("http://127.0.0.1:7897", None))
        with mock.patch.object(sysproxy, "pac_proxy_for", return_value=(None, None)):
            self.assertEqual(up(P(7, "127.0.0.1:7890", "", "http://x/pac")), (None, None))   # PAC 说直连

    def test_dead_local_proxy(self):
        import socket
        P = sysproxy.ProxySettings
        live = socket.socket()
        live.bind(("127.0.0.1", 0))
        live.listen()
        self.addCleanup(live.close)
        lp = live.getsockname()[1]
        tmp = socket.socket()
        tmp.bind(("127.0.0.1", 0))
        dp = tmp.getsockname()[1]
        tmp.close()                                    # 这个端口现在没有人监听
        self.assertIsNone(sysproxy.dead_local_proxy(P(3, f"127.0.0.1:{lp}")))
        self.assertEqual(sysproxy.dead_local_proxy(P(3, f"127.0.0.1:{dp}")), f"127.0.0.1:{dp}")
        self.assertEqual(sysproxy.dead_local_proxy(P(3, f"localhost:{dp}")), f"localhost:{dp}")
        self.assertIsNone(sysproxy.dead_local_proxy(P(1, f"127.0.0.1:{dp}")))        # 开关关着：无所谓
        self.assertIsNone(sysproxy.dead_local_proxy(P(3, f"proxy.corp.example:{dp}")))   # 非本机不探测
        s, note = svc.safe_restore_settings(P(3, f"127.0.0.1:{dp}", "localhost", ""))
        self.assertEqual((s.proxy_enabled, s.server, s.bypass), (False, f"127.0.0.1:{dp}", "localhost"))
        self.assertIn("没有程序在运行", note)
        s, note = svc.safe_restore_settings(P(3, f"127.0.0.1:{lp}"))
        self.assertTrue(s.proxy_enabled and note is None)

    def test_points_to(self):
        P = sysproxy.ProxySettings
        self.assertTrue(sysproxy.points_to(P(3, "[::1]:8899"), "127.0.0.1", 8899))
        self.assertTrue(sysproxy.points_to(P(3, "127.0.0.1:8899"), "127.0.0.1", 8899))
        self.assertTrue(sysproxy.points_to(P(3, "http=localhost:8899;https=localhost:8899"), "127.0.0.1", 8899))
        self.assertFalse(sysproxy.points_to(P(1, "127.0.0.1:8899"), "127.0.0.1", 8899))
        self.assertFalse(sysproxy.points_to(P(3, "127.0.0.1:7890"), "127.0.0.1", 8899))

    def test_allow_hosts(self):
        import re
        rx = run_monitor.allow_host_regexes(["api.openai.com", "*.openai.azure.com", "relay.x.com:3000"])
        m = lambda s: any(re.search(r, s) for r in rx)  # noqa: E731
        self.assertTrue(m("api.openai.com:443"))
        self.assertFalse(m("xapi.openai.com:443"))
        self.assertTrue(m("foo.openai.azure.com:443"))
        self.assertTrue(m("relay.x.com:3000"))
        self.assertFalse(m("relay.x.com:443"))
        self.assertIsNone(run_monitor.allow_host_regexes(["*"]))

    def test_filter_bypass(self):
        b = "localhost;127.*;myrelay.example.net:3000;*.openai.com;www.example.org;<local>"
        out = run_monitor.filter_bypass(b, ["api.openai.com", "myrelay.example.net:3000"])
        self.assertEqual(out, "localhost;127.*;www.example.org;<local>")


class PacTest(unittest.TestCase):
    """用 Windows 自带的 WinHTTP 真实执行 PAC 脚本（格式取自 Clash Verge 的默认 PAC）。"""

    @classmethod
    def setUpClass(cls):
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        scripts = {
            "/verge.pac": 'function FindProxyForURL(url, host) { return "PROXY 127.0.0.1:7897; SOCKS5 127.0.0.1:7897; DIRECT;"; }',
            "/split.pac": 'function FindProxyForURL(url, host) { if (dnsDomainIs(host, ".cn")) return "DIRECT";'
                          ' if (shExpMatch(host, "*openai.com")) return "PROXY 127.0.0.1:7890"; return "DIRECT"; }',
            "/direct.pac": 'function FindProxyForURL(url, host) { return "DIRECT"; }',
            "/socks.pac": 'function FindProxyForURL(url, host) { return "SOCKS5 127.0.0.1:7891"; }',
        }

        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                path, _, query = self.path.partition("?")
                body = scripts.get(path, "").encode()
                self.send_response(200 if body else 404)
                if query != "bare":
                    self.send_header("Content-Type", "application/x-ns-proxy-autoconfig")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def setUp(self):
        sysproxy._pac_cache.clear()

    @unittest.skipUnless(sys.platform == "win32", "WinHTTP")
    def test_pac_scripts(self):
        P = sysproxy.ProxySettings
        self.assertEqual(sysproxy.pac_proxy_for(self.base + "/verge.pac"), ("127.0.0.1:7897", None))
        self.assertEqual(sysproxy.pac_proxy_for(self.base + "/split.pac"), ("127.0.0.1:7890", None))
        self.assertEqual(sysproxy.pac_proxy_for(self.base + "/direct.pac"), (None, None))
        self.assertIsNone(sysproxy.pac_proxy_for(self.base + "/socks.pac")[0])   # WinHTTP 不支持 SOCKS，按直连
        # 服务器不给 PAC 的 Content-Type 时 WinHTTP 报错 12166，兜底直接读脚本里唯一的 PROXY
        self.assertEqual(sysproxy.pac_proxy_for(self.base + "/verge.pac?bare"), ("127.0.0.1:7897", None))
        proxy, err = sysproxy.pac_proxy_for(self.base + "/missing.pac")
        self.assertIsNone(proxy)
        self.assertTrue(err)
        self.assertEqual(sysproxy.upstream_from_settings(P(5, "", "", self.base + "/verge.pac")),
                         ("http://127.0.0.1:7897", None))


class LogIntegrityTest(unittest.TestCase):
    """monitor.log 由托盘进程和 mitmdump 子进程同时写，不能互相覆盖（1.2.1 的问题：子进程把继承的句柄当 stdout，
    C 运行库的追加标志在子进程里丢失，从启动时的位置往后写，盖掉托盘之后追加的行）。"""

    WRITER = (
        "import sys, time\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "from aimon import debuglog\n"
        "for i in range(300):\n"
        "    debuglog.append_line(sys.argv[2], f'{sys.argv[3]}-{i:03d}-' + 'x' * 40)\n"
        "    if i % 50 == 0: time.sleep(0.01)\n"
    )

    def test_two_processes_append_without_loss(self):
        import subprocess
        import tempfile
        log = Path(tempfile.mkdtemp()) / "monitor.log"
        procs = [subprocess.Popen([sys.executable, "-c", self.WRITER, str(ROOT), str(log), name]) for name in ("A", "B")]
        for pr in procs:
            self.assertEqual(pr.wait(60), 0)
        lines = log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 600)
        for name in ("A", "B"):
            self.assertEqual(sorted(l for l in lines if l.startswith(name)),
                             [f"{name}-{i:03d}-" + "x" * 40 for i in range(300)])

    def test_old_inherited_handle_overwrites(self):
        """对照：旧写法确实会丢行（证明上面的测试能发现这个问题）。"""
        import subprocess
        import tempfile
        log = Path(tempfile.mkdtemp()) / "monitor.log"
        log.write_text("start\n", encoding="utf-8")
        with open(log, "ab") as fh:
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.5); print('CHILD-LINE-' + 'y' * 60, flush=True)"],
                                     stdout=fh)
            with open(log, "a", encoding="utf-8") as f2:      # 父进程照旧追加
                f2.write("PARENT-LINE-" + "z" * 60 + "\n")
            child.wait(30)
        text = log.read_text(encoding="utf-8")
        self.assertFalse("PARENT-LINE" in text and "CHILD-LINE" in text, "旧写法预期会覆盖，若此断言失败说明环境不同")


class RobustnessTest(unittest.TestCase):
    def test_body_kind_and_unknown_endpoint(self):
        from aimon import addon
        self.assertEqual(addon._body_kind("chatgpt.com", {"action": "next", "messages": [], "model": "auto"}), gr.KIND_CHATGPT_WEB)
        self.assertEqual(addon._body_kind("relay.example.com", {"model": "gpt-4o", "messages": []}), gr.KIND_CHAT)
        self.assertEqual(addon._body_kind("relay.example.com", {"model": "gpt-5", "input": "hi", "stream": True}),
                         gr.KIND_RESPONSES)
        self.assertIsNone(addon._body_kind("chatgpt.com", {"message_id": "x"}))
        self.assertIsNone(addon._body_kind("api.openai.com", {"model": "text-moderation", "input": "x"}))
        self.assertIsNone(addon._body_kind("api.openai.com", ["not", "dict"]))

        class R:
            def __init__(self, method, headers):
                self.method, self.headers = method, headers
        self.assertTrue(addon._maybe_unknown_endpoint(R("POST", {"content-type": "application/json", "content-length": "10"})))
        self.assertTrue(addon._maybe_unknown_endpoint(R("POST", {"content-type": "application/json"})))   # HTTP/2 无长度
        self.assertFalse(addon._maybe_unknown_endpoint(R("POST", {"content-type": "multipart/form-data"})))
        self.assertFalse(addon._maybe_unknown_endpoint(R("POST", {"content-type": "application/json", "content-length": "9999999"})))
        self.assertFalse(addon._maybe_unknown_endpoint(R("GET", {"content-type": "application/json"})))
        self.assertEqual(addon._short("/backend-api/conversation/0123456789abcdef0123?token=abc"), "/backend-api/conversation/*")

    def test_classify_variants(self):
        c = gr.classify_endpoint
        for path in ("/backend-api/conversation", "/backend-api/f/conversation", "/backend-anon/f/conversation",
                     "/backend-alt/conversation"):
            self.assertEqual(c("POST", "chatgpt.com", path), gr.KIND_CHATGPT_WEB, path)
        self.assertIsNone(c("POST", "chatgpt.com", "/backend-api/conversation/gen_title/abc"))

    def test_hook_errors_are_contained_and_logged(self):
        import tempfile
        from aimon import addon
        d = Path(tempfile.mkdtemp())
        cfg = d / "config.json"
        cfg.write_text(json.dumps({"log_dir": str(d / "logs"), "notify": {"toast": False}}), encoding="utf-8")
        m = addon.AIModelMonitor()
        m._cfg_path = cfg
        m._reload()
        m._log_file = str(d / "logs" / "monitor.log")

        class Boom:
            def __getattr__(self, name):
                raise RuntimeError("坏数据")
        self.assertIsNone(m.request(Boom()))           # 不抛出
        self.assertIsNone(m.responseheaders(Boom()))
        for h in list(m.elog.handlers):
            h.flush()
        errs = (d / "logs" / "debug" / "errors.log").read_text(encoding="utf-8")
        self.assertIn("插件在 request 出错", errs)
        self.assertIn("RuntimeError: 坏数据", errs)
        mon = (d / "logs" / "monitor.log").read_text(encoding="utf-8")
        self.assertEqual(mon.count("插件内部出错（request"), 1)       # 同类提示限频
        for h in list(m.elog.handlers) + list(m.tlog.handlers):
            h.close()

    def _monitor(self, **cfg):
        import tempfile
        from aimon import addon
        d = Path(tempfile.mkdtemp())
        (d / "config.json").write_text(json.dumps(dict({"log_dir": str(d / "logs"), "notify": {"toast": False}}, **cfg)),
                                       encoding="utf-8")
        m = addon.AIModelMonitor()
        m._cfg_path = d / "config.json"
        m._reload()
        m._log_file = str(d / "logs" / "monitor.log")
        return m, d

    def test_untrusting_client_is_passed_through(self):
        """Codex 等不信任本工具根证书的程序：握手失败一次后，之后的连接放行（能正常用），浏览器只按进程放行。"""
        from types import SimpleNamespace as NS
        from aimon import addon
        self.assertEqual(addon._proc_key("codex.exe(1234)"), ("codex.exe", 1234))
        self.assertEqual(addon._proc_key("My App (x).exe(7)"), ("my app (x).exe", 7))
        self.assertIsNone(addon._proc_key(None))
        self.assertIsNone(addon._proc_key("10.0.0.2:5555"))
        m, d = self._monitor()

        def hello(cid, desc):
            m._client_desc[cid] = desc
            data = NS(context=NS(client=NS(id=cid)), client_hello=NS(sni="chatgpt.com"), ignore_connection=False)
            m.tls_clienthello(data)
            return data.ignore_connection

        def fail(cid, desc, err="The client does not trust the proxy's certificate for chatgpt.com (tlsv1 alert unknown ca)"):
            m._client_desc[cid] = desc
            m.tls_failed_client(NS(context=NS(client=NS(id=cid, sni="chatgpt.com", error=err, peername=None)),
                                   conn=NS(error=err)))

        self.assertFalse(hello("a", "codex.exe(100)"))
        fail("b", "codex.exe(100)", err="Client closed connection before completing TLS handshake")
        self.assertFalse(hello("c", "codex.exe(100)"), "客户端中途断开不算不信任")
        fail("b2", "curl.exe(150)", err="The client disconnected during the handshake. If this happens consistently for "
                                        "chatgpt.com, this may indicate that the client does not trust the proxy's certificate.")
        fail("b3", "curl.exe(150)", err="The client may not trust the proxy's certificate for chatgpt.com (sslv3 alert bad record mac)")
        self.assertFalse(hello("c2", "curl.exe(150)"), "mitmproxy 只是推测「可能不信任」时不放行")
        fail("d", "codex.exe(100)")
        self.assertTrue(hello("e", "codex.exe(100)"))
        self.assertTrue(hello("f", "codex.exe(200)"), "同名新进程也放行")
        self.assertFalse(hello("g", "chrome.exe(300)"))
        fail("h", "msedge.exe(400)")
        self.assertTrue(hello("i", "msedge.exe(400)"))
        self.assertFalse(hello("j", "msedge.exe(401)"), "浏览器重启后（新进程）重新检测")
        self.assertFalse(hello("k", None))
        mon = (d / "logs" / "monitor.log").read_text(encoding="utf-8")
        self.assertEqual(mon.count("codex.exe(100) 访问 chatgpt.com 时不信任"), 1)
        self.assertIn("直接放行", mon)
        # 打开「检测命令行工具」后，新启动的 codex 带着证书变量，应当重新检测；已失败的进程仍放行
        m.cfg["cli_env"] = True
        self.assertFalse(hello("l", "codex.exe(500)"))
        self.assertTrue(hello("m", "codex.exe(100)"))
        fail("n", "codex.exe(600)")
        self.assertIn("打开「检测命令行工具」之前启动", (d / "logs" / "monitor.log").read_text(encoding="utf-8"))
        # VS Code 扩展的 codex.exe 单独算一个程序：它没重新加载窗口，不影响命令行 Codex 的检测
        ext = procinfo.VSCODE_CODEX
        fail("o", f"{ext}(700)")
        self.assertTrue(hello("p", f"{ext}(700)"))
        self.assertFalse(hello("q", f"{ext}(701)"), "重新加载窗口后是新进程，应当重新检测")
        mon = (d / "logs" / "monitor.log").read_text(encoding="utf-8")
        self.assertIn(f"{ext}(700) 访问 chatgpt.com 时不信任", mon)
        self.assertIn("重新加载窗口", mon)
        m.cfg["cli_env"] = False
        m._untrusted_exes.discard("codex.exe")
        self.assertTrue(hello("r", f"{ext}(702)"))
        self.assertFalse(hello("s", "codex.exe(800)"))

    def test_server_tls_failure_hint_needs_repeated_failures(self):
        from types import SimpleNamespace
        m, _ = self._monitor()
        said = []
        m.say = said.append

        def tls(host, error=""):
            server = SimpleNamespace(sni=host, address=(host, 443), error=error)
            return SimpleNamespace(context=SimpleNamespace(server=server), conn=SimpleNamespace(error=error))
        m.tls_failed_server(tls("chatgpt.com", "connection closed"))
        m.tls_failed_server(tls("chatgpt.com", "connection closed"))
        m.tls_established_server(tls("chatgpt.com"))       # 中间成功过：重新计数
        m.tls_failed_server(tls("chatgpt.com", "connection closed"))
        m.tls_failed_server(tls("api.openai.com", "connection closed"))
        self.assertEqual(said, [], "偶发失败不应在 monitor.log 里提示换节点")
        m.tls_failed_server(tls("chatgpt.com", "connection closed"))
        m.tls_failed_server(tls("chatgpt.com", "connection closed"))
        self.assertEqual(len(said), 1)
        self.assertIn("连续失败 3 次", said[0])

    def test_codex_hint_and_quiet_aux_paths(self):
        from types import SimpleNamespace as NS
        m, d = self._monitor()

        def connect(desc, host="chatgpt.com"):
            flow = NS(request=NS(pretty_host=host, port=443), client_conn=NS(id=desc, peername=None))
            m._client_desc[desc] = desc
            m.http_connect(flow)
        connect("codex.exe(1)")
        connect("codex.exe(2)")
        connect("chrome.exe(3)")
        mon = (d / "logs" / "monitor.log").read_text(encoding="utf-8")
        self.assertEqual(mon.count("看到 Codex（codex.exe）"), 1)
        self.assertIn("检测命令行工具", mon)
        m2, d2 = self._monitor(cli_env=True)
        m2._client_desc["codex.exe(1)"] = "codex.exe(1)"
        m2.http_connect(NS(request=NS(pretty_host="chatgpt.com", port=443), client_conn=NS(id="codex.exe(1)", peername=None)))
        self.assertNotIn("看到 Codex", (d2 / "logs" / "monitor.log").read_text(encoding="utf-8"))

        req = NS(method="POST", pretty_host="chatgpt.com", path="/backend-api/f/conversation/prepare")
        m._note_unknown(req, {"model": "gpt-6"})
        req = NS(method="POST", pretty_host="relay.example.com", path="/v9/x")
        m._note_unknown(req, {"model": "gpt-6"})
        mon = (d / "logs" / "monitor.log").read_text(encoding="utf-8")
        self.assertNotIn("conversation/prepare", mon)
        self.assertIn("发现未识别的接口：POST relay.example.com/v9/x", mon)

    def test_started_after_finds_new_process(self):
        import subprocess
        from aimon import procinfo
        t0 = time.time()
        p = subprocess.Popen(["cmd.exe", "/c", sys.executable, "-c", "import time; time.sleep(5)"])
        try:
            time.sleep(0.5)
            self.assertIn("cmd.exe", procinfo.started_after(("cmd.exe", "nonexistent.exe"), t0))
            q = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(5)"])      # 同名的父进程（本测试）更早启动
            time.sleep(0.3)
            self.assertIn(q.pid, procinfo._snapshot())
            self.assertLess(procinfo._root_start(q.pid, procinfo._snapshot()), t0)
            q.kill()
            q.wait()
            self.assertEqual(procinfo.started_after(("explorer.exe",), t0), [])
        finally:
            p.kill()
            p.wait()

    def test_started_after_ignores_children_of_old_process(self):
        """VS Code 一直开着时新开的 Code.exe 辅助进程不算「新打开的 VS Code」。"""
        from aimon import procinfo
        procs = {10: ("Code.exe", 1), 11: ("Code.exe", 10), 12: ("Code.exe", 11), 13: ("codex.exe", 11), 14: ("codex.exe", 99),
                 20: ("cmd.exe", 21), 21: ("cmd.exe", 1)}
        starts = {10: 100, 11: 500, 12: 501, 13: 502, 14: 503, 20: 400, 21: 450}        # 21 的编号被后来的进程重新使用
        names = ("Code.exe", "codex.exe", procinfo.VSCODE_CODEX, "cmd.exe")
        with mock.patch.object(procinfo, "_snapshot", return_value=procs), \
                mock.patch.object(procinfo, "_start_time", side_effect=starts.get), \
                mock.patch.object(procinfo, "client_name", side_effect=lambda p: {13: procinfo.VSCODE_CODEX, 14: "codex.exe"}[p]):
            self.assertEqual(procinfo.started_after(names, 300), ["codex.exe", procinfo.VSCODE_CODEX, "cmd.exe"])
            self.assertEqual(procinfo.started_after(names, 90)[0], "Code.exe")
            self.assertEqual(procinfo.vscode_codex_starts(), [502])

    def test_client_name_marks_vscode_extension(self):
        from aimon import procinfo
        ext = r"\extensions\openai.chatgpt-26.1218.51550-win32-x64\bin\windows-x86_64\codex.exe"
        for path, want in ((r"c:\Users\x\.vscode" + ext, procinfo.VSCODE_CODEX), (r"D:\VSCode\data" + ext, procinfo.VSCODE_CODEX),
                           (r"C:\Users\x\AppData\Local\Programs\OpenAI\Codex\bin\codex.exe", "codex.exe"),
                           (r"C:\Users\x\.vscode" + ext.replace("codex.exe", "rg.exe"), "rg.exe"), (None, None)):
            with mock.patch.object(procinfo, "process_path", return_value=path):
                self.assertEqual(procinfo.client_name(1), want, path)

    def test_stale_env_reminder_on_disable(self):
        import tempfile
        d = Path(tempfile.mkdtemp())
        sup = svc.MonitorService(d / "config.json")
        sup.cfg = dict(DEFAULTS, log_dir=str(d / "logs"), cert_dir=str(d / "certs"))
        got = []
        sup.on_warning = got.append
        sup.cli_env_active, sup._cli_env_since = True, time.time() - 5
        with mock.patch.object(svc.procinfo, "started_after", return_value=["ChatGPT.exe", "powershell.exe", "cmd.exe"]), \
                mock.patch.object(svc, "_set_runonce"):
            sup._disable_cli_env()
        self.assertEqual(len(got), 1)
        self.assertIn("ChatGPT 桌面端、终端 仍按旧的环境变量", got[0])
        # VS Code 一直开着、只重新加载过窗口：再重新加载一次即可；VS Code 也是期间打开的：要完全退出
        ext = svc.procinfo.VSCODE_CODEX
        for found, want, unwanted in (([ext], "重新加载窗口", "完全退出"), (["Code.exe", ext], "请完全退出并重新打开 VS Code", "重新加载窗口"),
                                      (["cmd.exe", ext], "请完全退出并重新打开 终端；请在 VS Code 里按", "把它们")):
            got.clear()
            with mock.patch.object(svc.procinfo, "started_after", return_value=found):
                sup._warn_stale_env(time.time() - 5)
            self.assertEqual(len(got), 1)
            self.assertIn(want, got[0])
            self.assertNotIn(unwanted, got[0])
        got.clear()
        sup.cli_env_active, sup._cli_env_since = True, time.time()
        with mock.patch.object(svc.procinfo, "started_after", return_value=["ChatGPT.exe"]), \
                mock.patch.object(svc, "_set_runonce"):
            sup._disable_cli_env(warn=False)
        self.assertEqual(got, [])

    def test_diag_redacts_secrets(self):
        import tempfile
        import zipfile
        from aimon import diag
        self.assertEqual(diag.redact("http://user:pw@127.0.0.1:7890 and https://tok@x.example.com/a"),
                         "http://***@127.0.0.1:7890 and https://***@x.example.com/a")
        d = Path(tempfile.mkdtemp())
        (d / "logs" / "debug").mkdir(parents=True)
        (d / "logs" / "debug" / "service.log").write_text("上游 http://u:p@127.0.0.1:1\n", encoding="utf-8")
        (d / "certs").mkdir()
        (d / "certs" / "mitmproxy-ca.pem").write_text("PRIVATE", encoding="utf-8")
        cfg = dict(DEFAULTS, log_dir=str(d / "logs"), cert_dir=str(d / "certs"), upstream_auth="me:secret",
                   upstream_proxy="http://me:secret@127.0.0.1:7890", _config_path=str(d / "config.json"))
        with mock.patch.object(sysproxy, "read", return_value=sysproxy.ProxySettings(1, "", "", "")):
            out = diag.export(cfg, d / "out")
        with zipfile.ZipFile(out) as z:
            names = z.namelist()
            blob = "".join(z.read(n).decode("utf-8") for n in names)
        self.assertIn("info.txt", names)
        self.assertIn("logs/debug/service.log", names)
        self.assertFalse(any("certs" in n for n in names))
        self.assertNotIn("secret", blob)
        self.assertNotIn("u:p@", blob)


class ConsoleEncodingTest(unittest.TestCase):
    def test_log_survives_non_chinese_codepage(self):
        """英文 Windows 上输出被重定向时 stdout 是 cp1252：打印中文日志不能抛异常（曾导致 CI 失败）。"""
        import io
        buf = io.BytesIO()
        out = io.TextIOWrapper(buf, encoding="cp1252", errors="strict")
        sup = svc.MonitorService.__new__(svc.MonitorService)
        sup.messages, sup.embedded = [], False
        with mock.patch("sys.stdout", out):
            sup.log("已恢复原系统代理设置")
            run_monitor.log("没有找到备份")
        out.flush()
        self.assertIn(b"[AI Monitor] ?", buf.getvalue())


class CertDetectTest(unittest.TestCase):
    def test_pem_cer_detected_against_der_store(self):
        import shutil
        import ssl
        import tempfile
        d = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(d, ignore_errors=True))
        from mitmproxy.certs import CertStore
        CertStore.from_store(d, "mitmproxy", 2048)
        pem, cer, _ = svc.ca_files(d)
        self.assertTrue(cer.read_text().startswith("-----BEGIN CERTIFICATE-----"))   # .cer 其实是 PEM
        der = ssl.PEM_cert_to_DER_cert(pem.read_text())
        with mock.patch.object(ssl, "enum_certificates", return_value=[(b"other", "x509_asn", True)]):
            self.assertFalse(svc.ca_installed(d))
        with mock.patch.object(ssl, "enum_certificates", return_value=[(der, "x509_asn", True)]):
            self.assertTrue(svc.ca_installed(d))

    def test_install_reports_cancel(self):
        import tempfile
        d = Path(tempfile.mkdtemp())
        fake = mock.Mock(returncode=-2147023673, stdout="CertUtil: -addstore 失败: 0x800704c7 (WIN32: 1223 ERROR_CANCELLED) -- 操作已被用户取消。".encode("gbk"), stderr=b"")
        with mock.patch.object(svc.subprocess, "run", return_value=fake), \
             mock.patch.object(svc, "ca_installed", return_value=False):
            ok, msg = svc.install_ca(d)
        self.assertFalse(ok)
        self.assertIn("点了「否」", msg)


class HostEntryTest(unittest.TestCase):
    def test_normalize(self):
        n = svc.normalize_host_entry
        self.assertEqual(n("https://API.example.com/v1/"), "api.example.com")
        self.assertEqual(n("https://api.example.com:443/v1"), "api.example.com")
        self.assertEqual(n("http://relay.x.com:3000/v1/chat/completions"), "relay.x.com:3000")
        self.assertEqual(n("*.example.com"), "*.example.com")
        self.assertEqual(n("myrelay.example.net:3000"), "myrelay.example.net:3000")
        self.assertIsNone(n("not a host!"))
        self.assertIsNone(n(""))


class ConfigSaveTest(unittest.TestCase):
    def test_update_keeps_comments_and_replaces_lists(self):
        import tempfile
        d = Path(tempfile.mkdtemp())
        p = d / "config.json"
        p.write_text(json.dumps({"_说明": "x", "intercept_hosts": ["a", "b"], "rules": {"aliases": {"x": ["y"]}}}),
                     encoding="utf-8")
        update_config(p, {"intercept_hosts": ["a"], "rules": {"aliases": {}}, "notify": {"toast": False}})
        raw = json.loads(p.read_text(encoding="utf-8"))
        self.assertEqual(raw["_说明"], "x")
        self.assertEqual(raw["intercept_hosts"], ["a"])
        self.assertEqual(raw["rules"]["aliases"], {})
        cfg = load_config(p)
        self.assertFalse(cfg["notify"]["toast"])
        self.assertTrue(cfg["notify"]["popup"] is False and cfg["rules"]["allow_snapshot_suffix"])


class ServiceTestBase(unittest.TestCase):
    """模拟注册表里的系统代理和用户环境变量，测试服务的接管 / 跟随 / 恢复逻辑。"""

    def setUp(self):
        import shutil
        import tempfile
        d = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(d, ignore_errors=True))
        cfg_path = d / "config.json"
        cfg_path.write_text(json.dumps({"notify": {"toast": False}, "log_dir": str(d / "logs"),
                                        "cert_dir": str(d / "certs")}), encoding="utf-8")
        self.cfg_path = cfg_path
        self.reg = sysproxy.ProxySettings(sysproxy.PROXY_TYPE_DIRECT, "127.0.0.1:7890", "localhost", "")
        self.env = {"HTTPS_PROXY": ("http://127.0.0.1:7890", 1), "PATH": ("x", 2)}
        mock.patch.object(sysproxy, "read", side_effect=lambda: sysproxy.ProxySettings(**self.reg.to_dict())).start()
        mock.patch.object(sysproxy, "write", side_effect=self._write).start()
        mock.patch.object(userenv, "get", side_effect=lambda n: self.env.get(n)).start()
        mock.patch.object(userenv, "set_values", side_effect=self._set_env).start()
        mock.patch.object(svc, "ensure_ca", lambda d: None).start()
        self.codex_env = d / "codex" / ".env"        # 不碰真实的 ~/.codex
        self.codex_env.parent.mkdir()
        mock.patch.dict("os.environ", {"CODEX_HOME": str(d / "codex")}, clear=True).start()
        self.ext_starts = mock.patch.object(svc.procinfo, "vscode_codex_starts", return_value=[]).start()
        self.alive = {7890}         # 模拟哪些本机端口有程序在监听（Clash 是否在运行）
        mock.patch.object(sysproxy, "tcp_reachable", side_effect=lambda h, p, t=2.0: p in self.alive).start()
        self.addCleanup(mock.patch.stopall)
        self.sup = svc.MonitorService(cfg_path)
        self.starts = []
        self.sup._start_child = lambda up: (self.starts.append(up), setattr(self.sup, "upstream", up))
        self.sup._stop_child = lambda: None
        self.sup._ensure_port_free = lambda: None

    def _write(self, s):
        self.reg = sysproxy.ProxySettings(**s.to_dict())

    def _set_env(self, values):
        for k, v in values.items():
            if v is None:
                self.env.pop(k, None)
            else:
                self.env[k] = tuple(v)

    def ours(self):
        return sysproxy.points_to(self.reg, "127.0.0.1", 8899)


class WatchdogTest(ServiceTestBase):
    def test_follow_toggle_and_restore(self):
        sup = self.sup
        self.env.pop("HTTPS_PROXY")
        sup.start()
        self.addCleanup(sup._stop_evt.set)
        self.assertEqual(self.starts, [None])               # 代理关着：直连
        self.assertTrue(self.ours())
        # 用户打开 Clash 系统代理
        self.reg = sysproxy.ProxySettings(3, "127.0.0.1:7890", "localhost;*.openai.com", "")
        sup.watch_tick()
        self.assertEqual(self.starts, [None, "http://127.0.0.1:7890"])
        self.assertTrue(self.ours())
        self.assertNotIn("openai", self.reg.bypass)
        # 用户关掉 Clash 系统代理
        self.reg = sysproxy.ProxySettings(1, "127.0.0.1:7890", "localhost", "")
        sup.watch_tick()
        self.assertEqual(self.starts[-1], None)
        self.assertTrue(self.ours())
        # 退出：恢复成用户最后一次的设置
        sup.stop()
        self.assertEqual((self.reg.flags, self.reg.server), (1, "127.0.0.1:7890"))
        self.assertFalse(sup.proxy_backup.exists())

    def test_guard_gives_up(self):
        sup = self.sup
        self.env.pop("HTTPS_PROXY")
        sup.start()
        self.addCleanup(sup.stop)
        for _ in range(3):
            self.reg = sysproxy.ProxySettings(3, "127.0.0.1:7890", "localhost", "")
            sup.watch_tick()
        self.assertTrue(sup.gave_up)
        self.assertFalse(self.ours())
        self.assertEqual(self.starts, [None, "http://127.0.0.1:7890"])   # 上游只切换一次

    def test_crash_recovery_uses_backup(self):
        self.reg = sysproxy.ProxySettings(3, "127.0.0.1:8899", "localhost", "")
        self.sup.state_dir.mkdir(parents=True, exist_ok=True)
        self.sup.proxy_backup.write_text(json.dumps(sysproxy.ProxySettings(3, "127.0.0.1:7890", "x", "").to_dict()))
        u = self.sup._initial_user_proxy()
        self.assertEqual(u.server, "127.0.0.1:7890")
        self.assertEqual(self.sup.resolve_upstream(u), "http://127.0.0.1:7890")

    def test_exit_after_clash_killed_keeps_browser_online(self):
        # 跟随了 Clash 之后 Clash 被强制结束（没来得及关系统代理），再退出本工具：不能把系统代理恢复到死端口
        sup = self.sup
        self.env.pop("HTTPS_PROXY")
        sup.start()
        self.reg = sysproxy.ProxySettings(3, "127.0.0.1:7890", "localhost", "")
        sup.watch_tick()
        self.alive.clear()
        sup.stop()
        self.assertFalse(self.reg.proxy_enabled)
        self.assertEqual(self.reg.server, "127.0.0.1:7890")    # 地址保留，下次打开 Clash 即可

    def test_exit_restores_clash_when_alive(self):
        sup = self.sup
        sup.start()
        self.reg = sysproxy.ProxySettings(3, "127.0.0.1:7890", "localhost", "")
        sup.watch_tick()
        sup.stop()
        self.assertEqual((self.reg.flags, self.reg.server), (3, "127.0.0.1:7890"))

    def test_switch_off_keeps_real_address(self):
        # 其他程序只关掉了「使用代理服务器」开关，地址还是本工具：不能把本工具的地址当成用户设置保存
        sup = self.sup
        self.reg = sysproxy.ProxySettings(3, "127.0.0.1:7890", "localhost", "")
        sup.start()
        self.reg = sysproxy.ProxySettings(1, "127.0.0.1:8899", "localhost", "")
        sup.watch_tick()
        self.assertEqual(sup.user_proxy.server, "127.0.0.1:7890")
        sup.stop()
        self.assertEqual((self.reg.flags, self.reg.server), (1, "127.0.0.1:7890"))

    def test_stale_self_address_on_start(self):
        # 旧版本留下的「开关关着、地址是本工具」：启动时换回备份里的真实地址
        self.reg = sysproxy.ProxySettings(1, "127.0.0.1:8899", "localhost", "")
        self.sup.state_dir.mkdir(parents=True, exist_ok=True)
        self.sup.proxy_backup.write_text(json.dumps(sysproxy.ProxySettings(1, "127.0.0.1:7890", "x", "").to_dict()))
        self.assertEqual(self.sup._initial_user_proxy().server, "127.0.0.1:7890")
        self.sup.proxy_backup.unlink()
        self.sup.user_proxy = None
        self.assertEqual(self.sup._initial_user_proxy().server, "")     # 没有备份：清空，不留死地址

    def test_clash_dies_falls_back_to_direct_and_back(self):
        # 自动模式：Clash 被关掉（系统代理没改回）→ 临时直连，浏览器继续上网；Clash 回来 → 切回
        sup = self.sup
        warns = []
        sup._warn = warns.append
        self.reg = sysproxy.ProxySettings(3, "127.0.0.1:7890", "localhost", "")
        sup.start()
        self.assertEqual(self.starts, ["http://127.0.0.1:7890"])
        sup.check_upstream()
        self.assertEqual(warns, [])
        self.alive.clear()
        sup.check_upstream()
        sup.check_upstream()
        self.assertEqual(self.starts, ["http://127.0.0.1:7890", None])
        self.assertEqual(len(warns), 1)
        self.assertEqual(sup.status()["upstream_fallback"], "http://127.0.0.1:7890")
        sup.watch_tick()                         # 系统代理没变：保持临时直连
        self.assertEqual(self.starts[-1], None)
        self.alive.add(7890)
        sup.check_upstream()
        self.assertEqual(self.starts[-1], "http://127.0.0.1:7890")
        self.assertIsNone(sup.status()["upstream_fallback"])
        sup.stop()
        self.assertEqual((self.reg.flags, self.reg.server), (3, "127.0.0.1:7890"))

    def test_fallback_then_user_changes_proxy(self):
        sup = self.sup
        sup._warn = lambda m: None
        self.reg = sysproxy.ProxySettings(3, "127.0.0.1:7890", "localhost", "")
        sup.start()
        self.alive.clear()
        sup.check_upstream()
        self.alive.add(7897)
        self.reg = sysproxy.ProxySettings(3, "127.0.0.1:7897", "localhost", "")   # 换了个代理软件 / 端口
        sup.watch_tick()
        self.assertEqual(self.starts[-1], "http://127.0.0.1:7897")
        self.assertIsNone(sup._fallback_from)
        sup.stop()

    def test_manual_upstream_only_warns(self):
        update_config(self.cfg_path, {"upstream_proxy": "http://127.0.0.1:7890"})
        sup = svc.MonitorService(self.cfg_path)
        starts = []
        sup._start_child = lambda up: (starts.append(up), setattr(sup, "upstream", up))
        sup._stop_child = lambda: None
        sup._ensure_port_free = lambda: None
        warns = []
        sup._warn = warns.append
        sup.running = True
        sup.upstream = "http://127.0.0.1:7890"
        self.alive.clear()
        sup.check_upstream()
        sup.check_upstream()
        self.assertEqual((starts, len(warns)), ([], 1))       # 不改直连，只提醒一次
        self.alive.add(7890)
        sup.check_upstream()
        self.assertFalse(sup._upstream_down)

    def test_restore_from_backup_only_when_still_ours(self):
        st = self.sup.state_dir
        st.mkdir(parents=True, exist_ok=True)
        bk = json.dumps(sysproxy.ProxySettings(3, "127.0.0.1:7890", "x", "").to_dict())
        (st / "proxy_backup.json").write_text(bk)
        self.reg = sysproxy.ProxySettings(3, "127.0.0.1:7897", "y", "")      # 用户已改成别的代理
        svc.restore_from_backup(st, ("127.0.0.1", 8899))
        self.assertEqual(self.reg.server, "127.0.0.1:7897")
        (st / "proxy_backup.json").write_text(bk)
        self.reg = sysproxy.ProxySettings(3, "127.0.0.1:8899", "y", "")      # 仍指向本工具（异常退出）
        svc.restore_from_backup(st, ("127.0.0.1", 8899))
        self.assertEqual((self.reg.flags, self.reg.server), (3, "127.0.0.1:7890"))

    def test_env_upstream_when_system_proxy_off(self):
        # 系统代理关着，但用户环境变量里有 HTTPS_PROXY=7890：上游用它
        self.assertEqual(self.sup.resolve_upstream(self.reg), "http://127.0.0.1:7890")


class CliEnvTest(ServiceTestBase):
    def test_enable_disable_restores_original(self):
        sup = self.sup
        sup.start()
        sup.apply({"cli_env": True})
        self.assertEqual(self.env["HTTPS_PROXY"][0], "http://127.0.0.1:8899")
        self.assertIn("SSL_CERT_FILE", self.env)
        self.assertTrue(sup.env_backup.exists())
        # 开着 CLI 环境变量时，上游仍按用户原来的 HTTPS_PROXY 推断，而不是指向自己
        self.assertEqual(sup.resolve_upstream(self.reg), "http://127.0.0.1:7890")
        sup.apply({"cli_env": False})
        self.assertEqual(self.env, {"HTTPS_PROXY": ("http://127.0.0.1:7890", 1), "PATH": ("x", 2)})
        self.assertFalse(sup.env_backup.exists())
        sup.stop()

    def test_codex_env_file(self):
        """Codex 的 .env：开着时写入，端口变化时更新，关掉时还原；已在运行的 VS Code 扩展要提醒重新加载。"""
        mine = b"OPENAI_BASE_URL=https://api.example.com\r\nHTTPS_PROXY=http://127.0.0.1:7890"
        self.codex_env.write_bytes(mine)
        got = []
        sup = self.sup
        sup.on_warning = got.append
        sup.start()
        sup.apply({"cli_env": True})
        self.assertTrue(self.codex_env.read_bytes().startswith(mine + b"\n# >>> AI Monitor"))
        self.assertEqual(codexenv.current()[0], "http://127.0.0.1:8899")
        self.assertEqual(got, [], "没有在运行的扩展就不提醒")
        self.ext_starts.return_value = [time.time()]
        sup.apply({"listen_port": 8898})
        self.assertEqual(codexenv.current()[0], "http://127.0.0.1:8898")
        self.assertEqual(self.codex_env.read_bytes().count(b">>> AI Monitor"), 1)
        self.assertEqual(len(got), 1)
        self.assertIn("重新加载窗口", got[0])
        with mock.patch.object(svc.procinfo, "started_after", return_value=[]):
            sup.apply({"cli_env": False})
        self.assertEqual(self.codex_env.read_bytes(), mine)
        sup.stop()

    def test_restore_continues_when_codex_env_is_locked(self):
        self.sup.start()
        self.sup.apply({"cli_env": True})
        with mock.patch.object(codexenv, "clear", side_effect=PermissionError("denied")):
            done = svc.restore_from_backup(self.sup.state_dir)
        self.assertTrue(any("denied" in x for x in done) and "已按备份恢复用户环境变量" in done, done)
        self.assertFalse(self.sup.env_backup.exists())
        self.assertEqual(self.env["HTTPS_PROXY"], ("http://127.0.0.1:7890", 1))

    def test_codex_env_not_writable_or_missing(self):
        got = []
        sup = self.sup
        sup.on_warning = got.append
        with mock.patch.object(codexenv, "write", side_effect=PermissionError("denied")):
            update_config(self.cfg_path, {"cli_env": True})
            sup.start()                                     # 写不了 .env 不影响监控启动和用户环境变量
        self.assertTrue(sup.running and sup.cli_env_active)
        self.assertIn("denied", got[0])
        self.codex_env.parent.rmdir()                       # 没用过 Codex：不创建目录
        sup.apply({"listen_port": 8898})
        self.assertFalse(self.codex_env.parent.exists())
        with mock.patch.object(svc.procinfo, "started_after", return_value=[]):
            sup.stop()
        self.assertEqual(self.env["HTTPS_PROXY"], ("http://127.0.0.1:7890", 1))

    def test_stop_restores_env_and_crash_recovery(self):
        update_config(self.cfg_path, {"cli_env": True})
        sup = self.sup
        sup.start()
        self.assertEqual(self.env["HTTPS_PROXY"][0], "http://127.0.0.1:8899")
        # 模拟崩溃：不调用 stop，新开一个服务且关闭 cli_env → 按备份恢复
        update_config(self.cfg_path, {"cli_env": False})
        sup._stop_evt.set()
        self.assertTrue(self.codex_env.exists())
        sup2 = svc.MonitorService(self.cfg_path)
        sup2._start_child = lambda up: setattr(sup2, "upstream", up)
        sup2._stop_child = lambda: None
        sup2._ensure_port_free = lambda: None
        sup2.start()
        self.assertEqual(self.env["HTTPS_PROXY"], ("http://127.0.0.1:7890", 1))
        self.assertNotIn("SSL_CERT_FILE", self.env)
        self.assertFalse(self.codex_env.exists(), "原来没有 .env，恢复后也不应留下")
        sup2.stop()

    def test_toggle_sysproxy_via_apply(self):
        sup = self.sup
        sup.start()
        self.assertTrue(self.ours())
        sup.apply({"set_system_proxy": False})
        self.assertFalse(self.ours())
        self.assertEqual(self.reg.server, "127.0.0.1:7890")
        sup.apply({"set_system_proxy": True})
        self.assertTrue(self.ours())
        sup.apply({"listen_port": 8900})
        self.assertTrue(sysproxy.points_to(self.reg, "127.0.0.1", 8900))
        sup.stop()
        self.assertEqual((self.reg.flags, self.reg.server), (1, "127.0.0.1:7890"))


if __name__ == "__main__":
    unittest.main()