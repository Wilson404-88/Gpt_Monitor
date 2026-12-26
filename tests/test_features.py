"""1.4.0 新功能的单元测试：记录与统计、导出、清理、检查更新、连接自检、Claude 接口、界面里的纯函数。

    python -m unittest tests.test_features
"""
import csv
import json
import shutil
import sys
import tempfile
import threading
import time
import unittest
from collections import Counter
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from aimon import gpt_rules as gr  # noqa: E402
from aimon import codexenv, health, procinfo, records, sysproxy, updater, userenv  # noqa: E402
from aimon import service as svc  # noqa: E402
from aimon.addon import AIModelMonitor  # noqa: E402
from aimon.config import DEFAULTS, load_config  # noqa: E402
from aimon.ui import settings as ui_settings  # noqa: E402
from aimon.ui.overview import _pct  # noqa: E402
from aimon.ui.theme import rounded, stretch  # noqa: E402
from aimon.ui.widgets import nice_ticks, wrap  # noqa: E402
from test_units import ServiceTestBase, sse  # noqa: E402

TODAY = date(2026, 3, 10)


def rec(status="match", host="api.openai.com", req="gpt-5", resp=("gpt-5",), hour=9, day=TODAY, **kw):
    return {"time": f"{day.isoformat()}T{hour:02d}:30:00", "status": status, "host": host, "request_model": req,
            "response_models": list(resp), "client": "python.exe(1)", "path": "/v1/responses", "kind": "responses", **kw}


class CodexEnvTest(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.d, True)
        p = mock.patch.dict("os.environ", {"CODEX_HOME": str(self.d)})
        p.start()
        self.addCleanup(p.stop)
        self.f = self.d / ".env"

    def test_roundtrip_keeps_user_content(self):
        for old in (None, b"A=1\n", b"A=1", b"A=1\r\nB=2\r\n", "# 中文\nA=1\n\n".encode()):
            self.f.unlink(missing_ok=True)
            if old is not None:
                self.f.write_bytes(old)
            for port in (1, 2):         # 重复写入只留最后一段
                self.assertEqual(codexenv.write({"HTTPS_PROXY": f"http://127.0.0.1:{port}"}), self.f)
            self.assertEqual(codexenv.current()[0], "http://127.0.0.1:2")
            self.assertTrue(codexenv.clear())
            self.assertEqual(self.f.read_bytes() if self.f.exists() else None, old)
            self.assertFalse(codexenv.clear())

    def test_edits_made_meanwhile_are_kept(self):
        self.f.write_bytes(b"A=1")
        codexenv.write({"HTTPS_PROXY": "http://127.0.0.1:1"})
        self.f.write_bytes(self.f.read_bytes().replace(b"\n", b"\r\n") + b"B=2\r\n")       # 用户用编辑器加了一行，换行变成 CRLF
        self.assertEqual(codexenv.current()[0], "http://127.0.0.1:1")
        codexenv.clear()
        self.assertEqual(self.f.read_bytes(), b"A=1\nB=2\r\n")

    def test_quotes_windows_paths(self):
        codexenv.write({"SSL_CERT_FILE": r"C:\Users\it's $x\ca.pem"})
        self.assertIn(rb'''SSL_CERT_FILE="C:\\Users\\it's \$x\\ca.pem"''', self.f.read_bytes())


class TempDirTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(self.dir, ignore_errors=True))

    def write(self, day: date, recs, mode="a"):
        with open(self.dir / f"{day:%Y%m%d}.jsonl", mode, encoding="utf-8", newline="\n") as f:
            f.writelines(json.dumps(r, ensure_ascii=False) + "\n" for r in recs)


class RecordStoreTest(TempDirTest):
    def test_order_increment_and_stable_ids(self):
        y = TODAY - timedelta(days=1)
        self.write(y, [rec(day=y, hour=1), rec(day=y, hour=2)])
        self.write(TODAY, [rec(hour=8)])
        s = records.RecordStore(self.dir)
        self.assertTrue(s.poll())
        self.assertEqual([i for i, _ in s.items], ["20260310:1", "20260309:2", "20260309:1"])
        self.assertFalse(s.poll())                      # 没有新记录
        old = list(s.items)
        self.write(TODAY, [rec(hour=9, host="b.example.com"), rec(hour=10)])
        self.assertTrue(s.poll())
        self.assertEqual([i for i, _ in s.items[:2]], ["20260310:3", "20260310:2"])
        self.assertEqual(s.items[2:], old)              # 旧的编号和顺序不变
        self.assertEqual(s.hosts()[0], "api.openai.com")
        self.assertIn("b.example.com", s.hosts())

    def test_next_day_and_truncated_file(self):
        self.write(TODAY, [rec(hour=1), rec(hour=2)])
        s = records.RecordStore(self.dir)
        s.poll()
        self.write(TODAY + timedelta(days=1), [rec(day=TODAY + timedelta(days=1))])
        self.assertTrue(s.poll())
        self.assertEqual(s.items[0][0], "20260311:1")
        self.write(TODAY, [rec(hour=3)], mode="w")       # 文件被清空重写：旧内容不再显示，也不重复
        self.assertTrue(s.poll())
        self.assertEqual(sorted(i for i, _ in s.items), ["20260310:1", "20260311:1"])

    def test_limit_and_garbage(self):
        self.write(TODAY, [rec(hour=h) for h in range(20)])
        with open(self.dir / "20260310.jsonl", "ab") as f:
            f.write(b"not json\n[1,2]\n\n" + b'{"status": "mat')          # 坏行跳过；没写完的一行先不读
        (self.dir / "notes.jsonl").write_text("{}\n", encoding="utf-8")
        s = records.RecordStore(self.dir, limit=5)
        s.poll()
        self.assertEqual([i for i, _ in s.items], [f"20260310:{n}" for n in (20, 19, 18, 17, 16)])
        with open(self.dir / "20260310.jsonl", "ab") as f:
            f.write(b'ch", "host": "x"}\n')
        self.assertTrue(s.poll())
        self.assertEqual(s.items[0][1], {"status": "match", "host": "x"})

    def test_missing_dir(self):
        s = records.RecordStore(self.dir / "none")
        self.assertFalse(s.poll())
        self.assertEqual(s.items, [])

    def test_matches(self):
        r = rec("mismatch", resp=("gpt-4.1",), reason="请求 gpt-5，回复 gpt-4.1")
        m = records.matches
        self.assertTrue(m(r))
        self.assertTrue(m(r, status="mismatch", host="api.openai.com", text="GPT-5 python", since=TODAY))
        self.assertFalse(m(r, status="match"))
        self.assertFalse(m(r, host="chatgpt.com"))
        self.assertFalse(m(r, text="gpt-5 gemini"))
        self.assertFalse(m(r, since=TODAY + timedelta(days=1)))
        self.assertTrue(m({"status": "error"}, text=""))        # 字段不全的记录不报错


class StatsTest(TempDirTest):
    def test_summary_series_and_increment(self):
        y = TODAY - timedelta(days=1)
        self.write(y, [rec(day=y), rec("mismatch", day=y, resp=("gpt-4.1",), host="r.example.com")])
        self.write(TODAY, [rec(hour=9), rec("mismatch", hour=9, resp=("gpt-4.1",)), rec("error", hour=23, resp=())])
        self.write(TODAY - timedelta(days=40), [rec(day=TODAY - timedelta(days=40))])
        s = records.StatsStore(self.dir)
        self.assertTrue(s.refresh(7, TODAY))
        self.assertFalse(s.refresh(7, TODAY))
        a = s.summary(1, TODAY)
        self.assertEqual((a.total, a.status["mismatch"], a.match_rate), (3, 1, 0.5))
        a = s.summary(7, TODAY)
        self.assertEqual(a.total, 5)
        self.assertEqual(a.pairs, Counter({("gpt-5", "gpt-4.1"): 2}))
        self.assertEqual(a.hosts["r.example.com"], Counter(mismatch=1))
        self.assertEqual(s.summary(7, TODAY).total, 5)           # 重复汇总不会累加到原数据里
        hours = s.series(1, TODAY)
        self.assertEqual(len(hours), 24)
        self.assertEqual(records.split_counts(hours[9][1]), (1, 1, 0))
        self.assertEqual(records.split_counts(hours[23][1]), (0, 0, 1))
        days = s.series(7, TODAY)
        self.assertEqual([len(days), days[-1][0], days[0][0], sum(days[0][1].values())], [7, "03-10", "03-04", 0])
        self.write(TODAY, [rec(hour=10)])
        self.assertTrue(s.refresh(7, TODAY))
        self.assertEqual(s.summary(1, TODAY).total, 4)
        s.refresh(60, TODAY)                                     # 换成更长的范围时补读更早的文件
        self.assertEqual(s.summary(60, TODAY).total, 7)

    def test_rate_without_comparable_records(self):
        a = records.Aggregate()
        self.assertIsNone(a.match_rate)
        a.add(rec("unverifiable"))
        self.assertIsNone(a.match_rate)
        a.add({"status": "match"})                               # 没有时间字段也不报错
        self.assertEqual((a.total, a.match_rate), (2, 1.0))


class ExportPurgeTest(TempDirTest):
    def test_csv(self):
        f = self.dir / "o.csv"
        n = records.export_csv([rec("mismatch", resp=("=cmd|' /C calc'!A0", "gpt-4"), streamed=True, http_status=200, reason="a,b\n\"c\""),
                                rec(req="@x", resp=())], f)
        self.assertEqual(n, 2)
        self.assertTrue(f.read_bytes().startswith(b"\xef\xbb\xbf"))
        with f.open(encoding="utf-8-sig", newline="") as fh:
            rows = list(csv.reader(fh))
        head = {k: i for i, k in enumerate(rows[0])}
        self.assertEqual(rows[1][head["结果"]], "不一致")
        self.assertTrue(rows[1][head["回复模型"]].startswith("'="))      # 不会被 Excel 当公式执行
        self.assertEqual(rows[2][head["请求模型"]], "'@x")
        self.assertEqual(rows[1][head["说明"]], "a,b\n\"c\"")
        self.assertEqual((rows[1][head["流式"]], rows[2][head["HTTP 状态"]]), ("是", ""))

    def test_purge_only_own_expired_files(self):
        (self.dir / "dumps").mkdir()
        keep = ["20260310.jsonl", "20260308.jsonl", "monitor.log", "notes.txt", "20200101.txt", "20209999.jsonl", "x20200101.jsonl"]
        gone = ["20260307.jsonl", "20200101.jsonl"]
        for n in keep + gone:
            (self.dir / n).write_text("{}\n", encoding="utf-8")
        for n in ("20260308_101010_localhost.json", "20260301_101010_localhost.json", "mine.json"):
            (self.dir / "dumps" / n).write_text("{}", encoding="utf-8")
        self.assertEqual(records.purge(self.dir, 0, TODAY), [])          # 0 = 永久保留
        self.assertEqual(records.purge(self.dir, -1, TODAY), [])
        self.assertEqual(sorted(records.purge(self.dir, 3, TODAY)), sorted([*gone, "20260301_101010_localhost.json"]))
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), sorted([*keep, "dumps"]))
        self.assertEqual(sorted(p.name for p in (self.dir / "dumps").iterdir()), ["20260308_101010_localhost.json", "mine.json"])
        self.assertEqual(records.purge(self.dir / "none", 3, TODAY), [])


class PurgeInServiceTest(ServiceTestBase):
    def test_apply_and_start(self):
        logs = Path(self.sup.cfg["log_dir"])
        logs.mkdir(parents=True, exist_ok=True)
        old, new = logs / "20200101.jsonl", logs / f"{date.today():%Y%m%d}.jsonl"
        old.write_text("{}\n", encoding="utf-8")
        new.write_text("{}\n", encoding="utf-8")
        self.sup._purge_logs()
        self.assertTrue(old.exists())                    # 默认不删除
        self.sup.apply({"log_retention_days": 30})
        self.assertFalse(old.exists())
        self.assertTrue(new.exists())
        self.assertEqual(self.starts, [])                # 没有因此启动或重启代理

    def test_bad_value_does_not_break_start(self):
        logs = Path(self.sup.cfg["log_dir"])
        logs.mkdir(parents=True, exist_ok=True)
        old = logs / "20200101.jsonl"
        old.write_text("{}\n", encoding="utf-8")
        for bad in ("三十", None, [], "-5"):
            self.sup.cfg["log_retention_days"] = bad
            self.sup._purge_logs()
        self.assertTrue(old.exists())


class UpdaterTest(unittest.TestCase):
    def test_versions(self):
        n = updater.is_newer
        self.assertTrue(n("1.10.0", "1.9.9"))
        self.assertTrue(n("v2.0", "1.4.0"))
        self.assertFalse(n("1.4", "1.4.0"))
        self.assertFalse(n("1.3.9", "1.4.0"))
        self.assertFalse(n("", "1.4.0"))

    def test_latest_against_local_server(self):
        replies = {"/new": (200, {"tag_name": "v9.1.0", "html_url": updater.RELEASES_URL + "/tag/v9.1.0"}),
                   "/evil": (200, {"tag_name": "v9.1.0", "html_url": "https://example.com/malware"}),
                   "/odd": (200, {"tag_name": "nightly"}), "/none": (404, {"message": "Not Found"}), "/limit": (403, {})}
        seen = []

        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append(dict(self.headers))
                code, obj = replies[self.path]
                data = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass
        srv = HTTPServer(("127.0.0.1", 0), H)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        get = lambda p: updater.latest(url=f"http://127.0.0.1:{srv.server_port}{p}", timeout=5)  # noqa: E731
        self.assertEqual(get("/new"), ("9.1.0", updater.RELEASES_URL + "/tag/v9.1.0"))
        self.assertEqual(get("/evil"), ("9.1.0", updater.RELEASES_URL))     # 只打开本项目的发布页
        self.assertIsNone(get("/none"))
        self.assertRaises(ValueError, get, "/odd")
        self.assertRaises(OSError, get, "/limit")
        self.assertEqual({h["User-Agent"] for h in seen}, {"AIMonitor"})    # 不带版本号、机器信息
        srv.shutdown()
        srv.server_close()
        self.assertRaises(OSError, get, "/new")


class HealthTest(TempDirTest):
    def setUp(self):
        super().setUp()
        self.cfg = json.loads(json.dumps(DEFAULTS))
        self.cfg.update(log_dir=str(self.dir), cert_dir=str(self.dir), listen_host="127.0.0.1", listen_port=8899)
        self.up = {"running": True, "upstream": "http://127.0.0.1:7890", "upstream_fallback": None, "last_error": None}
        self.addCleanup(mock.patch.stopall)

    def test_service(self):
        c = health.check_service(self.cfg, {"running": False, "last_error": "端口 8899 被占用"})
        self.assertEqual((c.level, c.action), ("fail", "start"))
        self.assertIn("被占用", c.detail)
        with mock.patch.object(health.procinfo, "listening_pid", return_value=0):
            self.assertEqual(health.check_service(self.cfg, self.up).level, "fail")
        with mock.patch.object(health.procinfo, "listening_pid", return_value=123):
            self.assertEqual(health.check_service(self.cfg, self.up).level, "ok")

    def test_cert(self):
        for installed, want in ((True, ("ok", "")), (False, ("fail", "cert"))):
            with mock.patch.object(svc, "ca_installed", return_value=installed):
                c = health.check_cert(self.cfg)
                self.assertEqual((c.level, c.action), want)

    def test_sysproxy(self):
        P = sysproxy.ProxySettings
        read = mock.patch.object(sysproxy, "read").start()
        cases = ((P(3, "127.0.0.1:8899", "localhost", ""), "ok"), (P(3, "127.0.0.1:7890", "", ""), "fail"), (P(1, "", "", ""), "fail"),
                 (P(3, "127.0.0.1:8899", "localhost;*.chatgpt.com;chatgpt.com", ""), "warn"))
        for s, want in cases:
            read.return_value = s
            self.assertEqual(health.check_sysproxy(self.cfg, self.up).level, want, s)
        self.assertEqual(health.check_sysproxy(self.cfg, {"running": False}).level, "info")
        self.assertEqual(health.check_sysproxy({**self.cfg, "set_system_proxy": False}, self.up).level, "info")

    def test_upstream(self):
        with mock.patch.object(sysproxy, "tcp_reachable", return_value=True):
            self.assertEqual(health.check_upstream(self.up).level, "ok")
        with mock.patch.object(sysproxy, "tcp_reachable", return_value=False):
            self.assertEqual(health.check_upstream(self.up).level, "fail")
        self.assertEqual(health.check_upstream({"upstream": None}).level, "ok")
        self.assertEqual(health.check_upstream({"upstream": None, "upstream_fallback": "http://127.0.0.1:7890"}).level, "warn")

    def test_cli_env(self):
        env = mock.patch.object(userenv, "get").start()
        ours, other = ("http://127.0.0.1:8899", 1), ("http://127.0.0.1:7890", 1)
        for on, value, want in ((True, ours, "ok"), (True, other, "fail"), (True, None, "fail"),
                                (False, None, "info"), (False, other, "info"), (False, ours, "warn")):
            env.return_value = value
            with mock.patch.dict("os.environ", {"CODEX_HOME": r"C:\nonexistent"}):          # 没用过 Codex
                self.assertEqual(health.check_cli_env({**self.cfg, "cli_env": on}).level, want, (on, value))

    def test_cli_env_codex(self):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        env = mock.patch.object(userenv, "get", return_value=("http://127.0.0.1:8899", 1)).start()
        starts = mock.patch.object(procinfo, "vscode_codex_starts", return_value=[]).start()
        mock.patch.dict("os.environ", {"CODEX_HOME": str(d)}).start()
        on, off = {**self.cfg, "cli_env": True}, {**self.cfg, "cli_env": False}
        c = health.check_cli_env(on)
        self.assertEqual(c.level, "fail")
        self.assertIn(".env", c.detail)
        codexenv.write({"HTTPS_PROXY": "http://127.0.0.1:8899"})
        self.assertEqual(health.check_cli_env(on).level, "ok")
        starts.return_value = [time.time() + 5]             # 写入之后启动的扩展：正常
        self.assertEqual(health.check_cli_env(on).level, "ok")
        starts.return_value = [time.time() - 60]            # 写入之前就在运行：要重新加载窗口
        c = health.check_cli_env(on)
        self.assertEqual((c.level, c.fix), ("warn", codexenv.RELOAD_HINT))
        env.return_value = None
        self.assertEqual(health.check_cli_env(off).level, "warn", "开关关着但 .env 没清掉")
        codexenv.clear()
        self.assertEqual(health.check_cli_env(off).level, "info")

    def test_openai_probe_results(self):
        def run(result):
            def probe(cfg):
                if isinstance(result, Exception):
                    raise result
                return result
            return health.check_openai(self.cfg, self.up, probe).level
        self.assertEqual(run((401, b'{"error": {"code": null, "type": "invalid_request_error"}}', True)), "ok")
        self.assertEqual(run((403, b'{"error": {"code": "unsupported_country_region_territory"}}', True)), "fail")
        self.assertEqual(run((502, b"<html>", True)), "warn")
        self.assertEqual(run((401, b"{}", False)), "warn")              # 没有被解密
        self.assertEqual(run(ConnectionResetError("reset")), "fail")
        self.assertEqual(run(TimeoutError()), "fail")
        self.assertEqual(health.check_openai(self.cfg, {"running": False}).level, "info")

    def test_records_log_dir_and_isolation(self):
        self.assertEqual(health.check_records(self.cfg).level, "info")
        self.write(date.today(), [rec(day=date.today())])
        self.assertEqual(health.check_records(self.cfg).level, "ok")
        self.assertEqual(health.check_log_dir(self.cfg).level, "ok")
        blocked = self.dir / "file"
        blocked.write_text("", encoding="utf-8")
        self.assertEqual(health.check_log_dir({**self.cfg, "log_dir": str(blocked)}).level, "fail")
        self.assertEqual([p.name for p in self.dir.glob(".write_test")], [])
        # 某一项自己出错时，其他项照常给出结果
        with mock.patch.object(health, "check_cert", side_effect=RuntimeError("x")), \
             mock.patch.object(sysproxy, "read", side_effect=OSError("denied")):
            got = {c.title: c.level for c in health.run_all(self.cfg, {**self.up, "upstream": None}, network=False)}
        self.assertEqual((len(got), got["根证书"], got["系统代理"], got["日志目录"]), (7, "warn", "warn", "ok"))
        self.assertIn("[正常] 日志目录", health.as_text([health.check_log_dir(self.cfg)]))


class ClaudeTest(unittest.TestCase):
    START = {"type": "message_start", "message": {"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-4-5"}}

    def test_classify(self):
        c = gr.classify_endpoint
        self.assertEqual(c("POST", "api.anthropic.com", "/v1/messages?beta=true"), gr.KIND_MESSAGES)
        self.assertEqual(c("POST", "relay.example.com", "/api/v1/messages"), gr.KIND_MESSAGES)
        self.assertIsNone(c("POST", "api.anthropic.com", "/v1/messages/count_tokens"))
        self.assertIsNone(c("GET", "api.anthropic.com", "/v1/messages"))
        self.assertTrue(gr.is_claude_model("anthropic/claude-sonnet-4.5"))
        self.assertFalse(gr.is_claude_model("gpt-5"))
        self.assertFalse(gr.is_claude_model(None))

    def scan(self, data: bytes, ctype: str):
        s = gr.ModelScanner(ctype)
        for i in range(0, len(data), 7):
            s.feed(data[i:i + 7])
        return s.finish(), s.fallback

    def test_reply_models(self):
        delta = {"type": "content_block_delta", "delta": {"type": "text_delta", "text": '{"model": "gpt-4o"}'}}
        self.assertEqual(self.scan(sse(self.START, delta, {"type": "message_stop"}, done=False), "text/event-stream"),
                         (["claude-opus-4-5"], None))
        msg = {"type": "message", "model": "claude-haiku-4-5-20251001", "content": [{"type": "text", "text": "hi"}]}
        self.assertEqual(self.scan(json.dumps(msg).encode(), "application/json"), (["claude-haiku-4-5-20251001"], None))
        # message 字段只在 message_start 事件里算数
        self.assertEqual(gr.extract_response_models({"type": "ping", "message": {"model": "x"}}), [])

    def test_server_side_fallback(self):
        block = {"type": "fallback", "from": {"model": "claude-opus-4-5"}, "to": {"model": "claude-sonnet-4-5"}}
        stream = sse(self.START, {"type": "content_block_start", "index": 0, "content_block": block}, done=False)
        self.assertEqual(self.scan(stream, "text/event-stream"), (["claude-opus-4-5", "claude-sonnet-4-5"], "claude-sonnet-4-5"))
        msg = {"type": "message", "model": "claude-sonnet-4-5", "content": [block, {"type": "text", "text": "hi"}]}
        self.assertEqual(self.scan(json.dumps(msg).encode(), "application/json"), (["claude-sonnet-4-5"], "claude-sonnet-4-5"))
        for odd in ({"content": "text"}, {"content": [None, 1]}, {"type": "content_block_start"}, [], None):
            self.assertIsNone(gr.fallback_model(odd))

    def test_compare(self):
        rules = gr.Rules.from_config(DEFAULTS)
        cmp = lambda a, *b: gr.compare_models(a, list(b), rules).status  # noqa: E731
        self.assertEqual(cmp("claude-haiku-4-5", "claude-haiku-4-5-20251001"), "match")
        self.assertEqual(cmp("anthropic/claude-haiku-4-5", "claude-haiku-4-5"), "match")
        self.assertEqual(cmp("claude-opus-4-5", "claude-sonnet-4-5"), "mismatch")
        self.assertEqual(cmp("claude-opus-4-5", "claude-opus-4-5", "claude-sonnet-4-5"), "mismatch")

    def test_switch(self):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(d, ignore_errors=True))
        (d / "c.json").write_text("{}", encoding="utf-8")
        mon = AIModelMonitor.__new__(AIModelMonitor)
        mon.cfg = load_config(d / "c.json")
        req = mock.Mock(method="POST", pretty_host="api.anthropic.com", path="/v1/messages")
        self.assertIsNone(mon._classify(req))                      # 默认不检查 Claude
        self.assertFalse(mon._checked_model("claude-opus-4-5"))
        self.assertTrue(mon._checked_model("gpt-5"))
        mon.cfg["check_claude"] = True
        self.assertEqual(mon._classify(req), gr.KIND_MESSAGES)
        self.assertTrue(mon._checked_model("claude-opus-4-5"))
        self.assertFalse(mon._checked_model("gemini-3-pro"))


class UiHelpersTest(unittest.TestCase):
    def test_nice_ticks(self):
        for top in (0, 1, 2, 3, 4, 5, 7, 9, 10, 11, 37, 60, 99, 100, 101, 12345):
            t = nice_ticks(top)
            self.assertEqual(t[0], 0)
            self.assertGreaterEqual(t[-1], top)
            self.assertLessEqual(len(t), 6, (top, t))
            self.assertEqual(len({b - a for a, b in zip(t, t[1:])}), 1, (top, t))
        self.assertEqual(nice_ticks(60), [0, 20, 40, 60])

    def test_wrap(self):
        w = lambda s, n: wrap(s, n, lambda x: sum(2 if ord(c) > 0x2e80 else 1 for c in x)).split("\n")  # noqa: E731
        self.assertEqual(w("短句", 20), ["短句"])
        lines = w("解密发往 OpenAI 的 HTTPS 流量才能读到模型名，否则报错。", 16)
        self.assertEqual("".join(lines).replace(" ", ""), "解密发往OpenAI的HTTPS流量才能读到模型名，否则报错。")
        for ln in lines:
            self.assertNotIn(ln[0], "，。、；：）」")            # 标点不在行首
            self.assertLessEqual(len(ln.encode("gbk")), 18)       # 行末标点最多超出一个字
        self.assertTrue(all(len(x) <= 10 for x in w("C:\\very\\long\\path\\without\\spaces", 10)))
        self.assertEqual(w("a\nb", 10), ["a", "b"])
        self.assertEqual(w("", 10), [""])

    def test_stretch_keeps_corners(self):
        """九宫格底图拉宽后，ttk 用到的四角原样保留，中间各行、各列一致（见 theme._build 的 tile）。"""
        for scale in (1, 1.25, 1.5, 1.75, 2):
            px = lambda v: max(1, round(v * scale))  # noqa: E731
            size, b = px(20), px(8)
            src = rounded(size, size, b, "#ffffff", "#c9ced6", 1, "#f5f6f8")
            big = stretch(src, px(128), px(40))
            w, h = big.size
            self.assertEqual((w, h), (px(128), px(40)))
            for s_box, b_box in (((0, 0, b, b), (0, 0, b, b)), ((size - b, 0, size, b), (w - b, 0, w, b)),
                                 ((0, size - b, b, size), (0, h - b, b, h)), ((size - b, size - b, size, size), (w - b, h - b, w, h))):
                self.assertEqual(src.crop(s_box).tobytes(), big.crop(b_box).tobytes(), (scale, s_box))
            mid = big.crop((w // 2, 0, w // 2 + 1, h)).tobytes()
            self.assertTrue(all(big.crop((x, 0, x + 1, h)).tobytes() == mid for x in range(size // 2, w - size // 2)), scale)
        self.assertEqual(stretch(src, 1, 1).tobytes(), src.tobytes())       # 目标比原图小：不变

    def test_percent_never_rounds_up_to_all(self):
        self.assertEqual([_pct(1), _pct(0), _pct(0.99999), _pct(0.5)], ["100%", "0%", "99.9%", "50.0%"])

    def test_settings_diff_only_changed(self):
        old = {"a": 1, "notify": {"toast": True, "popup": False}, "rules": {"aliases": {"x": ["y"]}}}
        self.assertEqual(ui_settings.diff(old, {"a": 1, "notify": {"popup": False}}), {})
        self.assertEqual(ui_settings.diff(old, {"a": 2, "notify": {"popup": True}}), {"a": 2, "notify": {"popup": True}})
        # 对应关系整体替换：删掉一条时也要保存
        self.assertEqual(ui_settings.diff(old, {"rules": {"aliases": {}}}), {"rules": {"aliases": {}}})

    def test_parse_aliases(self):
        p = ui_settings.parse_aliases
        self.assertEqual(p("gpt-5 = a, b\n\n x=y* "), {"gpt-5": ["a", "b"], "x": ["y*"]})
        self.assertRaises(ui_settings.InvalidInput, p, "gpt-5")
        self.assertRaises(ui_settings.InvalidInput, p, "gpt-5 = ,")


if __name__ == "__main__":
    unittest.main()
