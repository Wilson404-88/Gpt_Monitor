"""单元测试：python -m unittest discover -s tests -p "test_*.py" """
import argparse
import json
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
from aimon import userenv  # noqa: E402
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
        mock.patch.dict("os.environ", {}, clear=True).start()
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

    def test_stop_restores_env_and_crash_recovery(self):
        update_config(self.cfg_path, {"cli_env": True})
        sup = self.sup
        sup.start()
        self.assertEqual(self.env["HTTPS_PROXY"][0], "http://127.0.0.1:8899")
        # 模拟崩溃：不调用 stop，新开一个服务且关闭 cli_env → 按备份恢复
        update_config(self.cfg_path, {"cli_env": False})
        sup._stop_evt.set()
        sup2 = svc.MonitorService(self.cfg_path)
        sup2._start_child = lambda up: setattr(sup2, "upstream", up)
        sup2._stop_child = lambda: None
        sup2._ensure_port_free = lambda: None
        sup2.start()
        self.assertEqual(self.env["HTTPS_PROXY"], ("http://127.0.0.1:7890", 1))
        self.assertNotIn("SSL_CERT_FILE", self.env)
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