"""mitmproxy 插件：识别 GPT 请求，比对请求模型与回复模型，记录日志并在不一致时通知。"""
from __future__ import annotations

import asyncio
import fnmatch
import functools
import json
import logging
import os
import re
import time
import zlib
from datetime import datetime
from pathlib import Path
from typing import Any

from mitmproxy import ctx, http
from mitmproxy.net import encoding

from . import codexenv, debuglog
from . import gpt_rules as gr
from . import procinfo
from .config import load_config
from .console import safe_print
from .notifier import Notifier

STATUS_LABEL = {
    "match": "一致",
    "mismatch": "不一致",
    "unverifiable": "未比对",
    "no_response_model": "回复无模型",
    "error": "请求失败",
    "incomplete": "未完成",
}
_COLOR = {"match": "\033[32m", "mismatch": "\033[1;31m", "no_response_model": "\033[33m", "error": "\033[90m",
          "incomplete": "\033[90m"}
_RESET = "\033[0m"

# ChatGPT 网页的回复可能经由另一条流（stream handoff）返回；在此时间内把后到的 model_slug 关联回原请求。
CHATGPT_LINK_SECONDS = 120


SELF_CHECK_SECONDS = 120
SUMMARY_SECONDS = 300           # traffic.log 里每 5 分钟记一次连接数小结
HINT_INTERVAL = 60              # 同一类提示（同一域名 / 同一程序）在 monitor.log 里最多每分钟一次
SERVER_FAIL_WINDOW = 120        # 连目标网站失败：这段时间内（秒）
SERVER_FAIL_LIMIT = 3           # 同一网站连续失败这么多次、中间没有成功过，才在 monitor.log 里提示（偶发失败只记 errors.log）
_ID_SEGMENT = re.compile(r"/[0-9a-fA-F-]{16,}|/\d+")
_NOISE_ERRORS = (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)
# ChatGPT 网页 conversation 下的子接口（prepare / init 等）带 model 字段，但不是模型调用
_CHATGPT_AUX_PATH = re.compile(r"/conversation/[^/?]+")
_PROC_DESC = re.compile(r"^(.+)\((\d+)\)$")
# 浏览器是长期运行的单个进程：只按进程放行，重启浏览器（例如装好证书后）就恢复检测
_BROWSERS = {"msedge.exe", "chrome.exe", "firefox.exe", "brave.exe", "opera.exe", "vivaldi.exe", "arc.exe",
             "360se.exe", "360chrome.exe", "qqbrowser.exe", "sogouexplorer.exe", "iexplore.exe"}


def _maybe_unknown_endpoint(req) -> bool:
    """可能是没被识别的模型调用，需要缓存正文看一眼：POST / PUT、JSON（或没写类型）、正文不大。
    HTTP/2 的请求可能不带 content-length，此时只要不是文件上传类的类型也看。"""
    if req.method.upper() not in ("POST", "PUT"):
        return False
    ctype = req.headers.get("content-type", "").lower()
    if ctype and "json" not in ctype and "text/plain" not in ctype:
        return False
    n = req.headers.get("content-length")
    if n is None:
        return "chunked" not in req.headers.get("transfer-encoding", "").lower() or bool(ctype)
    try:
        return 0 < int(n) <= 2_000_000
    except ValueError:
        return False


def _body_kind(host: str, body: Any) -> str | None:
    """接口路径没认出来时，按请求内容判断是不是一次模型调用（应对网页 / 客户端改版换接口）。"""
    if not isinstance(body, dict):
        return None
    if gr.is_chatgpt_host(host) and isinstance(body.get("messages"), list) and ("action" in body or "model" in body):
        return gr.KIND_CHATGPT_WEB
    if isinstance(body.get("model"), str):
        if isinstance(body.get("messages"), list):
            return gr.KIND_CHAT
        if "input" in body and ("instructions" in body or "stream" in body or "tools" in body):
            return gr.KIND_RESPONSES
    return None


def _short(path: str) -> str:
    """日志里的路径：去掉查询串（可能带令牌），折叠 ID 段。"""
    return _ID_SEGMENT.sub("/*", path.split("?", 1)[0])


def _proc_key(desc: str | None) -> tuple[str, int] | None:
    """"codex.exe(1234)" -> ("codex.exe", 1234)；查不到进程时返回 None。"""
    m = _PROC_DESC.match(desc or "")
    return (m.group(1).lower(), int(m.group(2))) if m else None


def _guard(fn):
    """插件钩子的保护层：任何异常都记进 errors.log，绝不抛回 mitmproxy（不能因为检测出错影响用户上网）。"""
    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        try:
            return fn(self, *args, **kwargs)
        except Exception as e:  # noqa: BLE001
            self._internal_error(fn.__name__, args[0] if args else None, e)
            return None
    return wrapper


def _upstream_hint() -> str:
    """经上游代理（Clash 等）时连接失败，多半是代理节点连不上目标（例如不支持 OpenAI 的地区节点）。"""
    try:
        modes = ctx.options.mode
    except (AttributeError, KeyError):
        return ""
    for m in ([modes] if isinstance(modes, str) else modes or []):
        if str(m).startswith("upstream:"):
            return (f"；经上游代理 {str(m)[len('upstream:'):]} 连接目标失败，可能是代理节点无法访问该网站"
                    "（例如部分香港节点不支持 OpenAI），请在代理软件里换一个节点")
    return ""


def _stream_decoder(enc: str):
    """返回逐块解压的函数；不支持流式解压的编码返回 None（改为先存原文、结束时整体解压）。"""
    if enc in ("", "identity", "none"):
        return lambda b: b
    if enc in ("gzip", "x-gzip"):
        return zlib.decompressobj(16 + zlib.MAX_WBITS).decompress
    if enc == "br":
        import brotli
        return brotli.Decompressor().process
    if enc == "zstd" and getattr(encoding, "zstd", None) is not None:
        return encoding.zstd.ZstdDecompressor().decompress
    return None


class ResponseTap:
    """接在 flow.response.stream 上：每个分块原样转发给客户端，同时解压后交给 ModelScanner 提取模型名。

    不保留整段回复，内存占用只和「未收完的一个 SSE 事件」有关。
    """

    def __init__(self, headers, limit: int, keep_raw: bool = False):
        self.limit = limit
        self.enc = headers.get("content-encoding", "").strip().lower()
        self.scanner = gr.ModelScanner(headers.get("content-type", ""), limit, keep_raw)
        self._decode = _stream_decoder(self.enc)
        self._encoded = bytearray() if self._decode is None else None
        self._decoded = 0
        self._failed = False
        self.error: str | None = None

    def __call__(self, chunk: bytes) -> bytes:
        if chunk and not self._failed:
            try:
                self._consume(chunk)
            except Exception as e:  # noqa: BLE001  解析出错只影响判定，绝不能影响转发
                self._failed = True
                self.error = f"{type(e).__name__}: {e}"
        return chunk

    def _consume(self, chunk: bytes) -> None:
        if self._encoded is not None:
            room = self.limit - len(self._encoded)
            if room > 0:
                self._encoded += chunk[:room]
            return
        out = self._decode(chunk)
        self._decoded += len(out)
        if self._decoded > 10 * self.limit:     # 异常大的解压结果（压缩炸弹之类），停止解析
            self._failed = self.scanner.truncated = True
            return
        self.scanner.feed(out)

    def finish(self) -> list[str]:
        if self._encoded:
            data, self._encoded = bytes(self._encoded), bytearray()
            try:
                data = encoding.decode(data, self.enc)
            except ValueError:
                pass            # 被截断的压缩流无法解码，按原文解析（多半解析不出模型）
            self.scanner.feed(data)
        return self.scanner.finish()

    @property
    def raw(self) -> bytes:
        return bytes(self.scanner.raw or b"")


class AIModelMonitor:
    def __init__(self) -> None:
        self.cfg: dict = {}
        self.rules = gr.Rules()
        self.notifier = Notifier()
        self.log_dir = Path("logs")
        self.listen_port = 8899
        self._chatgpt_pending: list[dict] = []   # 回复里没有 model_slug、等待关联的 ChatGPT 网页请求
        self._client_desc: dict[str, str | None] = {}  # 客户端连接 id -> 来源进程
        self._cfg_path: Path | None = None
        self._cfg_mtime: float | None = None
        self._cfg_checked = 0.0
        # 自检：用来回答「浏览器的流量到底有没有经过本工具」「是不是网页换了接口」
        self._connects = 0
        self._connects_window = 0
        self._seen_hosts: set[str] = set()
        self._unknown_paths: set[str] = set()
        self._hint_times: dict[str, float] = {}
        self._said: set[str] = set()                       # 每次启动只说一次的提示
        self._server_fails: dict[str, list[float]] = {}    # 域名 → 最近连续失败的时间（成功连上一次就清空）
        # 不信任本工具根证书的程序（Codex 等自带证书库的程序）：之后的连接直接放行、不解密，保证它们能正常联网
        self._untrusted_pids: set[tuple[str, int]] = set()
        self._untrusted_exes: set[str] = set()
        self._log_file = os.environ.get("AIMON_LOG_FILE") or None     # 托盘模式：人看的日志直接追加到 monitor.log
        self.tlog = logging.getLogger("aimon.debug.traffic")
        self.elog = logging.getLogger("aimon.debug.errors")

    # ------------------------------------------------------------ 生命周期

    def load(self, loader) -> None:
        loader.add_option("aimon_config", str, "", "AI Monitor 的 config.json 路径")

    def configure(self, updated) -> None:
        if "aimon_config" not in updated and self.cfg:
            return
        self._cfg_path = Path(ctx.options.aimon_config) if ctx.options.aimon_config else None
        self._reload()
        self.listen_port = int(ctx.options.listen_port or self.cfg["listen_port"])

    def _reload(self) -> None:
        self.cfg = load_config(self._cfg_path)
        self._cfg_mtime = _mtime(self._cfg_path)
        self.rules = gr.Rules.from_config(self.cfg)
        n = self.cfg["notify"]
        # 托盘模式下由托盘程序读日志并通知，这里不再发
        toast = n.get("toast", True) and not os.environ.get("AIMON_PARENT_NOTIFY")
        popup = n.get("popup", False) and not os.environ.get("AIMON_PARENT_NOTIFY")
        self.notifier = Notifier(toast, popup, n.get("dedupe_seconds", 60))
        self.log_dir = Path(self.cfg["log_dir"])
        self.log_dir.mkdir(parents=True, exist_ok=True)
        on = bool(self.cfg.get("debug_log", True))
        self.tlog = debuglog.get("traffic", self.log_dir, on)
        self.elog = debuglog.get("errors", self.log_dir, on)

    def _maybe_reload(self) -> None:
        """设置界面改了规则 / 通知后，不重启也能生效（每秒最多检查一次文件修改时间）。"""
        now = time.monotonic()
        if now - self._cfg_checked < 1:
            return
        self._cfg_checked = now
        if _mtime(self._cfg_path) != self._cfg_mtime:
            try:
                self._reload()
            except (OSError, ValueError):
                pass

    # ------------------------------------------------------------ 输出

    def say(self, text: str, stamp: bool = True) -> None:
        """人看的一行：托盘模式追加到 monitor.log（带时间），控制台模式打印。"""
        line = debuglog.stamp(text) if stamp else text
        if self._log_file:
            if not debuglog.append_line(self._log_file, line):
                safe_print(line)
        else:
            safe_print(line)

    def hint(self, key: str, text: str) -> None:
        """同一个 key 的提示每分钟最多一次，避免刷屏。"""
        now = time.monotonic()
        if now - self._hint_times.get(key, -1e9) < HINT_INTERVAL:
            return
        if len(self._hint_times) > 500:
            self._hint_times.clear()
        self._hint_times[key] = now
        self.say("[AI Monitor] " + text)

    def _internal_error(self, where: str, flow: Any, e: BaseException) -> None:
        desc = ""
        try:
            if isinstance(flow, http.HTTPFlow):
                desc = f" {flow.request.method} {flow.request.pretty_host}{_short(flow.request.path)}"
        except Exception:  # noqa: BLE001
            pass
        self.elog.error("插件在 %s 出错%s", where, desc, exc_info=(type(e), e, e.__traceback__))
        self.hint(f"internal:{where}", f"插件内部出错（{where}：{type(e).__name__}: {e}），这次请求可能没有判定记录，"
                                       f"详情见 {debuglog.debug_dir(self.log_dir) / 'errors.log'}")

    # ------------------------------------------------------------ 自检与后台

    @_guard
    def running(self) -> None:
        loop = asyncio.get_running_loop()
        delay = float(os.environ.get("AIMON_SELF_CHECK_SECONDS") or SELF_CHECK_SECONDS)     # 测试时缩短
        loop.call_later(delay, self._self_check)
        loop.call_later(SUMMARY_SECONDS, self._summary)
        # mitmproxy 把「连接被对方重置」之类的 asyncio 异常打成「Unhandled error in task」堆栈，属于正常的网络现象：
        # 挪到 errors.log 的 DEBUG 级别；其它未处理异常照常输出，并记进 errors.log
        logging.getLogger("mitmproxy.master").addFilter(self._filter_master_log)
        self.tlog.info("插件已启动 mode=%s listen=%s", _modes(), self.listen_port)

    def _filter_master_log(self, record: logging.LogRecord) -> bool:
        exc = record.exc_info[1] if record.exc_info else None
        if isinstance(exc, _NOISE_ERRORS):
            self.elog.debug("已忽略的网络异常（%s）：%s", record.getMessage(), exc)
            return False
        if record.levelno >= logging.ERROR:
            self.elog.error("mitmproxy：%s", record.getMessage(), exc_info=record.exc_info)
        return True

    def _self_check(self) -> None:
        if self._connects == 0:
            self.say("[AI Monitor] 自检：启动后 2 分钟内没有任何程序的连接经过本工具。"
                     "如果这段时间你在用浏览器，说明浏览器没有使用系统代理：常见原因是装了 SwitchyOmega / ZeroOmega 等"
                     "代理扩展（把它切到「系统代理」模式），或 Firefox 设置了自己的代理（改为「使用系统代理设置」）。")
        self.tlog.info("自检：启动后经过本工具的连接 %d 个，见到的监控域名 %s", self._connects, sorted(self._seen_hosts))

    def _summary(self) -> None:
        try:
            self.tlog.info("过去 %d 分钟经过本工具的连接：%d 个（累计 %d）；未完结的 ChatGPT 网页请求 %d 个",
                           SUMMARY_SECONDS // 60, self._connects_window, self._connects, len(self._chatgpt_pending))
            self._connects_window = 0
        finally:
            asyncio.get_running_loop().call_later(SUMMARY_SECONDS, self._summary)

    def _monitored(self, host: str) -> bool:
        host = host.lower()
        for h in self.cfg.get("intercept_hosts") or []:
            bare = h.split(":", 1)[0].strip().lower()
            if bare and (host == bare or fnmatch.fnmatchcase(host, bare)):
                return True
        return False

    @_guard
    def http_connect(self, flow: http.HTTPFlow) -> None:
        """每个经过本工具的 HTTPS 连接（含不解密的普通网站）都会先发 CONNECT。"""
        self._connects += 1
        self._connects_window += 1
        host = flow.request.pretty_host.lower()
        if self._monitored(host):
            who = self._client(flow)
            self.tlog.debug("CONNECT %s:%s 来自 %s", host, flow.request.port, who)
            key = _proc_key(who)
            if key and key[0].endswith("codex.exe") and not self.cfg.get("cli_env") and "codex" not in self._said:
                self._said.add("codex")
                self.say("[AI Monitor] 看到 Codex（codex.exe）经系统代理的连接。Codex 的对话走 WebSocket，只认环境变量 "
                         "HTTPS_PROXY、不读系统代理，所以 Codex 命令行、VS Code 的 Codex 扩展和 ChatGPT 桌面端里的 Codex 对话"
                         "默认不会被检测（ChatGPT 网页版不受影响）。要检测它们：在托盘菜单打开「检测命令行工具」，然后完全退出并"
                         "重新打开 ChatGPT 桌面端和终端，VS Code 只需要重新加载窗口")
            if host not in self._seen_hosts and len(self._seen_hosts) < 50:
                self._seen_hosts.add(host)
                self.say(f"[AI Monitor] 已看到 {host} 的连接经过本工具（启动后首次）")

    # ------------------------------------------------------------ TLS 握手失败：翻译成看得懂的提示

    @_guard
    def tls_clienthello(self, data) -> None:
        """已知不信任本工具根证书的程序：这条连接直接放行、不解密（它能正常联网，但不检测）。"""
        if not self._untrusted_pids:
            return
        key = _proc_key(self._client_desc.get(data.context.client.id))
        if key is None or not self._should_pass(key):
            return
        data.ignore_connection = True
        self.tlog.debug("放行不解密 %s(%d) → %s：该程序不信任本工具的根证书", key[0], key[1], data.client_hello.sni)

    def _should_pass(self, key: tuple[str, int]) -> bool:
        if key in self._untrusted_pids:
            return True
        # 同一个程序新开的进程（例如每次运行的 codex.exe）多半同样不信任，直接放行，免得每次先失败一次。
        # 例外：浏览器（重启后可能已经信任）；以及开着「检测命令行工具」时（之后启动的进程带着证书变量，应当能信任）
        return key[0] in self._untrusted_exes and key[0] not in _BROWSERS and not self.cfg.get("cli_env")

    @_guard
    def tls_failed_client(self, data) -> None:
        """客户端（浏览器 / 桌面应用）不接受本工具签发的证书：根证书没装，或程序自带证书库 / 做了证书固定。"""
        client = data.context.client
        host = client.sni or "?"
        err = client.error or data.conn.error or ""
        # 握手失败时连接已断开，TCP 表里查不到了：用 CONNECT 阶段缓存的来源进程
        who = self._client_desc.get(client.id) or procinfo.describe_client(client.peername, self.listen_port) or "某个程序"
        self.elog.warning("客户端 TLS 握手失败 host=%s 来自 %s：%s", host, who, err)
        key = _proc_key(who)
        # 只认确定的「不信任」（客户端回了 unknown ca / bad certificate 告警）。mitmproxy 对「握手中途断开」
        # 「may not trust」也会提到 does not trust，但那可能是 curl 的吊销检查、网络中断等，不能据此放行
        if not err.startswith("The client does not trust") or key is None:
            return          # 客户端中途断开等其它原因：只记调试日志
        self._untrusted_pids.add(key)
        self._untrusted_exes.add(key[0])
        if key[0] in _BROWSERS:
            how = ("根证书没装好（Firefox 还要打开 security.enterprise_roots.enabled）。之后这个浏览器进程的连接直接放行，"
                   "刷新页面即可正常使用，但不检测；按 README「根证书安装说明」装好证书后完全重启浏览器即恢复检测")
            self.hint(f"tlsc:{key[0]}", f"{who} 访问 {host} 时不信任本工具的根证书（{err}）。{how}")
            return
        codex = key[0].endswith("codex.exe")
        if codex and self.cfg.get("cli_env"):
            todo = (f"要检测它：{codexenv.RELOAD_HINT}" if key[0] == procinfo.VSCODE_CODEX.lower()
                    else "完全退出并重新打开 ChatGPT 桌面端 / 终端后即可检测")
            variant, how = "stale", ("这个 Codex 进程是在打开「检测命令行工具」之前启动的，没有本工具的证书设置。之后它的连接直接放行"
                                     f"（能正常使用，但不检测）；{todo}")
        else:
            variant, how = "own", ("它使用自己的证书库。之后它的连接直接放行（能正常使用，但不检测）"
                                   + ("；Codex 的检测方法见 README「Codex、VS Code 扩展与 ChatGPT 桌面端」" if codex
                                      else "；命令行工具的检测方法见 README「CLI 和脚本」"))
        said = f"tlsc:{key[0]}:{variant}"           # 同一个程序、同一种原因只说一次
        if said not in self._said:
            self._said.add(said)
            self.say(f"[AI Monitor] {who} 访问 {host} 时不信任本工具的根证书（{err}）。{how}")

    @_guard
    def tls_failed_server(self, data) -> None:
        """本工具连目标网站失败（经上游代理时多半是代理节点的问题）。"""
        server = data.context.server
        host = server.sni or (server.address[0] if server.address else "?")
        err = data.conn.error or server.error or ""
        self.elog.warning("服务端 TLS 握手失败 host=%s 上游=%s：%s", host, _modes(), err)
        # 切换节点、代理软件刚启动时偶尔失败一两次很常见，不值得让用户去换节点；连续失败才提示
        now = time.monotonic()
        fails = [t for t in self._server_fails.get(host, []) if now - t < SERVER_FAIL_WINDOW] + [now]
        if len(self._server_fails) > 500:
            self._server_fails.clear()
        self._server_fails[host] = fails
        if len(fails) >= SERVER_FAIL_LIMIT:
            self.hint(f"tlss:{host}", f"连接 {host} 连续失败 {len(fails)} 次（TLS 握手：{err or '未知原因'}）{_upstream_hint()}")

    @_guard
    def tls_established_server(self, data) -> None:
        server = data.context.server
        self._server_fails.pop(server.sni or (server.address[0] if server.address else "?"), None)

    @_guard
    def done(self) -> None:
        self.tlog.info("插件退出：累计连接 %d 个，未完结的 ChatGPT 网页请求 %d 个", self._connects, len(self._chatgpt_pending))
        for p in self._chatgpt_pending:
            self._report(p["info"], p["verdict"], p["models"])
        self._chatgpt_pending.clear()

    # ------------------------------------------------------------ 检查范围

    def _classify(self, req) -> str | None:
        kind = gr.classify_endpoint(req.method, req.pretty_host, req.path)
        return None if kind == gr.KIND_MESSAGES and not self.cfg.get("check_claude") else kind

    def _checked_model(self, model: str | None) -> bool:
        return gr.is_gpt_model(model, self.cfg["gpt_model_pattern"]) or (
            bool(self.cfg.get("check_claude")) and gr.is_claude_model(model))

    def _verdict(self, info: dict, models: list[str]) -> gr.Verdict:
        v = gr.compare_models(info["request_model"], models, self.rules)
        tap = info.get("_tap")
        if v.status == "mismatch" and tap is not None and tap.scanner.fallback:
            v.reason += f"；回复里声明了服务端回退：原模型拒答后改由 {tap.scanner.fallback} 回答"
        return v

    # ------------------------------------------------------------ HTTP

    @_guard
    def requestheaders(self, flow: http.HTTPFlow) -> None:
        req = flow.request
        self.tlog.debug("请求 %s %s %s%s %s 类型=%s 长度=%s 来自 %s", flow.id[:8], req.method, req.pretty_host,
                        _short(req.path), req.http_version, req.headers.get("content-type", "-"),
                        req.headers.get("content-length", "-"), self._client(flow))
        if req.headers.get("upgrade", "").lower() == "websocket":
            return
        self._maybe_reload()
        if self._classify(req) is None and not _maybe_unknown_endpoint(req):
            req.stream = True        # 与模型无关的请求（上传文件等）直接流式转发，不在内存里攒整段正文

    @_guard
    def request(self, flow: http.HTTPFlow) -> None:
        req = flow.request
        if req.headers.get("upgrade", "").lower() == "websocket":
            flow.metadata["aimon_ws"] = {"base": self._base_info(flow, "websocket", None), "pending": None}
            self.tlog.debug("WebSocket 打开 %s %s%s", flow.id[:8], req.pretty_host, _short(req.path))
            return
        self._maybe_reload()             # 要在分类之前：接口算不算模型调用取决于设置
        kind = self._classify(req)
        if kind is None and not _maybe_unknown_endpoint(req):
            return
        body, err = _json_body(req)
        by_body = False
        if kind is None:
            kind = _body_kind(req.pretty_host, body)
            if kind is None:
                self._note_unknown(req, body)
                return
            by_body = True
            key = f"{req.pretty_host}{_short(req.path)}"
            if key not in self._unknown_paths and len(self._unknown_paths) < 20:
                self._unknown_paths.add(key)
                self.say(f"[AI Monitor] 按请求内容识别出模型调用：POST {key}（接口路径不在已知列表里，可能是网页 / 客户端改版）")
        if err:
            self.tlog.warning("正文不是 JSON %s %s：%s", flow.id[:8], kind, err)
            if kind != gr.KIND_CHATGPT_WEB:
                return
        model = gr.extract_request_model(body)
        if kind != gr.KIND_CHATGPT_WEB and not self._checked_model(model):
            self.tlog.debug("跳过 %s：模型 %s 不在检查范围", flow.id[:8], model)
            return
        self.tlog.info("识别 %s %s 请求模型=%s%s", flow.id[:8], kind, model, "（按内容识别）" if by_body else "")
        info = self._base_info(flow, kind, model)
        info["stream_requested"] = bool(isinstance(body, dict) and body.get("stream"))
        if self.cfg.get("debug_dump"):
            info["_req_body"] = req.get_text(strict=False)
        flow.metadata["aimon"] = info

    @_guard
    def responseheaders(self, flow: http.HTTPFlow) -> None:
        info = flow.metadata.get("aimon")
        ctype = flow.response.headers.get("content-type", "").lower()
        self.tlog.debug("回复 %s HTTP %s 类型=%s 编码=%s%s", flow.id[:8], flow.response.status_code, ctype or "-",
                        flow.response.headers.get("content-encoding", "-"), "（已识别）" if info else "")
        if info is None and "event-stream" in ctype and gr.is_chatgpt_host(flow.request.pretty_host) \
                and flow.request.path.startswith("/backend-api/") and self._chatgpt_pending:
            # 可能是 ChatGPT 网页把回复交给另一条流，抓下来找 model_slug
            info = flow.metadata["aimon"] = {"aux_chatgpt": True}
        if info is not None and info.get("aux_chatgpt") and "event-stream" not in ctype:
            info = flow.metadata["aimon"] = None
        if info is None:
            if flow.response.status_code != 101:
                flow.response.stream = True      # 与模型无关的回复（页面资源、下载等）直接流式转发
            return
        # 一律按流转发：边转发给客户端边提取模型名，不影响流式输出的实时性
        # （有些中转站流式回复的 content-type 不是 text/event-stream，按内容类型判断会把流攒成一整块）
        tap = ResponseTap(flow.response.headers, int(self.cfg["max_capture_bytes"]), bool(self.cfg.get("debug_dump")))
        info["_tap"] = tap
        flow.response.stream = tap

    @_guard
    def response(self, flow: http.HTTPFlow) -> None:
        info = flow.metadata.get("aimon")
        if info is None or flow.response.status_code == 101:
            return
        models = self._response_models(flow, info)
        tap = info.get("_tap")
        self.tlog.info("完成 %s HTTP %s 回复模型=%s%s", flow.id[:8], flow.response.status_code, models or "-",
                       f" 解析出错：{tap.error}" if tap is not None and tap.error else "")
        ctype = flow.response.headers.get("content-type", "")

        if info.get("aux_chatgpt"):
            if models:
                self._link_chatgpt(models)
            return

        info["http_status"] = flow.response.status_code
        info["streamed"] = bool(info.get("stream_requested")) or "event-stream" in ctype.lower()
        if self.cfg.get("debug_dump"):
            info["_resp_body"] = self._response_raw(flow, info).decode("utf-8", errors="replace")
        if flow.response.status_code >= 400:
            self._report(info, gr.Verdict("error", f"HTTP {flow.response.status_code}"), models)
            return
        verdict = self._verdict(info, models)
        if verdict.status == "no_response_model" and info["kind"] == gr.KIND_CHATGPT_WEB:
            self._defer_chatgpt(info, verdict)
            return
        self._report(info, verdict, models)

    @_guard
    def error(self, flow: http.HTTPFlow) -> None:
        info = flow.metadata.get("aimon")
        self.tlog.info("连接出错 %s %s%s：%s%s", flow.id[:8], flow.request.pretty_host, _short(flow.request.path),
                       flow.error.msg if flow.error else "?", "（已识别）" if info else "")
        if info is None or info.get("aux_chatgpt") or info.get("_reported"):
            return
        # 连接在回复结束前被关闭。ChatGPT 网页在收完回复后会主动取消这条流（stream reset by client），
        # 所以只要已经收到了模型信息，就按收到的内容正常判定，不算失败。
        msg = flow.error.msg if flow.error else "未知原因"
        by_client = "client" in msg.lower()
        resp = flow.response
        info["streamed"] = bool(info.get("stream_requested"))
        if resp is not None:
            info["http_status"] = resp.status_code
            ctype = resp.headers.get("content-type", "")
            info["streamed"] = bool(info.get("stream_requested")) or "event-stream" in ctype.lower()
        models = self._response_models(flow, info) if resp is not None else []
        who = "客户端" if by_client else "服务端或网络"
        if resp is not None and resp.status_code >= 400:
            verdict = gr.Verdict("error", f"HTTP {resp.status_code}，随后连接被{who}关闭（{msg}）")
        elif models:
            verdict = self._verdict(info, models)
            note = f"连接被{who}提前关闭（{msg}），按已收到的回复判定"
            verdict.reason = f"{verdict.reason}；{note}" if verdict.reason else note
        elif by_client:
            verdict = gr.Verdict("incomplete", f"客户端在收到模型信息前关闭了连接（{msg}），常见于手动停止生成或关闭页面")
        else:
            verdict = gr.Verdict("error", f"连接异常：{msg}{_upstream_hint()}")
        self._report(info, verdict, models)

    # ------------------------------------------------------------ WebSocket（Responses API 的 WebSocket 传输）

    @_guard
    def websocket_message(self, flow: http.HTTPFlow) -> None:
        if flow.websocket is None:
            return
        msgs = flow.websocket.messages
        msg = msgs[-1]
        # mitmproxy 会把整条连接的全部消息留在内存里直到断开；只保留当前这条（mitmproxy 转发时只用当前消息）
        if len(msgs) > 1:
            del msgs[:-1]
        st = flow.metadata.get("aimon_ws")
        if st is None:
            return
        try:
            obj = json.loads(msg.content)
        except (ValueError, UnicodeDecodeError):
            return
        if msg.from_client:
            model = gr.extract_request_model(obj)
            self.tlog.debug("WebSocket 发出 %s type=%s model=%s", flow.id[:8],
                            obj.get("type") if isinstance(obj, dict) else type(obj).__name__, model)
            if model is None:
                return
            self._ws_finish(st)
            if self._checked_model(model) or gr.is_chatgpt_host(flow.request.pretty_host):
                info = dict(st["base"], request_model=model, kind="websocket", started=time.time())
                st["pending"] = {"info": info, "models": {}}
            return
        pend = st["pending"]
        if pend is None:
            return
        for m in gr.extract_response_models(obj):
            pend["models"].setdefault(m, None)
        if isinstance(obj, dict) and obj.get("type") in gr.TERMINAL_EVENT_TYPES:
            self._ws_finish(st)

    @_guard
    def websocket_end(self, flow: http.HTTPFlow) -> None:
        st = flow.metadata.get("aimon_ws")
        if st is not None:
            self._ws_finish(st)

    def _ws_finish(self, st: dict) -> None:
        pend, st["pending"] = st["pending"], None
        if pend is None:
            return
        models = list(pend["models"])
        pend["info"]["streamed"] = True
        self._report(pend["info"], gr.compare_models(pend["info"]["request_model"], models, self.rules), models)

    # ------------------------------------------------------------ ChatGPT 网页的延迟关联

    def _note_unknown(self, req, body: Any) -> None:
        """请求体里有 model 字段、但既不认识接口、按内容也认不出：记一行方便适配（每个路径只记一次）。"""
        if not isinstance(body, dict) or not isinstance(body.get("model"), str):
            return
        key = f"{req.pretty_host}{_short(req.path)}"
        self.tlog.info("未识别的接口 %s %s model=%s 字段=%s", req.method, key, body["model"], sorted(body)[:20])
        if gr.is_chatgpt_host(req.pretty_host) and _CHATGPT_AUX_PATH.search(req.path):
            return          # /conversation/prepare 等发消息前的辅助请求，真正的对话请求随后会被识别
        if key in self._unknown_paths or len(self._unknown_paths) >= 20:
            return
        self._unknown_paths.add(key)
        self.say(f"[AI Monitor] 发现未识别的接口：{req.method} {key}（请求体 model={body['model']}）。"
                 "如果你刚才在聊天却没有判定记录，请把这一行发给开发者以便适配")

    def _defer_chatgpt(self, info: dict, verdict: gr.Verdict) -> None:
        entry = {"info": info, "verdict": verdict, "models": [], "t": time.monotonic()}
        self._chatgpt_pending.append(entry)
        try:
            asyncio.get_running_loop().call_later(CHATGPT_LINK_SECONDS, self._expire_chatgpt, entry)
        except RuntimeError:
            self._expire_chatgpt(entry)

    @_guard
    def _expire_chatgpt(self, entry: dict) -> None:
        if entry in self._chatgpt_pending:
            self._chatgpt_pending.remove(entry)
            self._report(entry["info"], entry["verdict"], [])

    def _link_chatgpt(self, models: list[str]) -> None:
        entry = self._chatgpt_pending.pop(0)    # 最早的未决请求
        info = entry["info"]
        info["linked_by_stream_handoff"] = True
        self._report(info, gr.compare_models(info["request_model"], models, self.rules), models)

    # ------------------------------------------------------------ 公共

    def _base_info(self, flow: http.HTTPFlow, kind: str, model: str | None) -> dict:
        client = self._client(flow)
        return {
            "id": flow.id,
            "kind": kind,
            "host": flow.request.pretty_host,
            "path": flow.request.path.split("?", 1)[0],
            "client": client,
            "request_model": model,
            "started": time.time(),
        }

    @staticmethod
    def _response_models(flow: http.HTTPFlow, info: dict) -> list[str]:
        tap = info.get("_tap")
        if tap is not None:
            return tap.finish()
        if flow.response is None or flow.response.raw_content is None:
            return []
        raw = flow.response.get_content(strict=False) or b""
        return gr.collect_response_models(gr.parse_payloads(raw, flow.response.headers.get("content-type", "")))

    @staticmethod
    def _response_raw(flow: http.HTTPFlow, info: dict) -> bytes:
        tap = info.get("_tap")
        if tap is not None:
            return tap.raw
        return (flow.response.get_content(strict=False) or b"") if flow.response is not None else b""

    def _report(self, info: dict, verdict: gr.Verdict, models: list[str]) -> None:
        if info.get("_reported"):
            return
        info["_reported"] = True
        now = time.time()
        rec = {
            "time": datetime.now().isoformat(timespec="seconds"),
            "status": verdict.status,
            "host": info["host"],
            "path": info["path"],
            "kind": info["kind"],
            "client": info.get("client"),
            "request_model": info.get("request_model"),
            "response_models": models,
            "http_status": info.get("http_status"),
            "streamed": info.get("streamed", False),
            "duration_ms": int((now - info["started"]) * 1000),
            "reason": verdict.reason,
        }
        if info.get("linked_by_stream_handoff"):
            rec["linked_by_stream_handoff"] = True

        notified = False
        alert = verdict.status == "mismatch" or (
            verdict.status == "no_response_model" and bool(self.cfg["notify"].get("on_missing_response_model"))
        )
        rec["alert"] = alert
        if alert:
            title = "AI 模型不一致" if verdict.status == "mismatch" else "AI 回复缺少模型字段"
            body = f"{info['host']}\n请求 {info.get('request_model')} → 回复 {', '.join(models) or '（无）'}"
            if info.get("client"):
                body += f"\n来源 {info['client']}"
            key = f"{info['host']}|{info.get('request_model')}|{','.join(models)}"
            notified = self.notifier.notify(title, body, key)
        rec["notified"] = notified

        self.tlog.info("判定 %s %s %s 请求=%s 回复=%s %s", info.get("id", "")[:8], verdict.status, info["host"],
                       info.get("request_model"), models, verdict.reason or "")
        if self.cfg.get("debug_dump") and verdict.status in ("mismatch", "no_response_model"):
            try:
                self._dump(rec, info)
            except OSError as e:
                self.elog.error("写 dumps 失败：%s", e)
        self._write_log(rec)
        self._print(rec)

    def _write_log(self, rec: dict) -> None:
        path = self.log_dir / f"{datetime.now():%Y%m%d}.jsonl"
        if not debuglog.append_line(path, json.dumps(rec, ensure_ascii=False)):
            self.elog.error("写判定记录失败：%s", path)
            self.hint("jsonl", f"写判定记录失败（{path}），请检查日志目录是否可写、磁盘是否已满")

    def _dump(self, rec: dict, info: dict) -> None:
        d = self.log_dir / "dumps"
        d.mkdir(exist_ok=True)
        data = dict(rec, request_body=info.get("_req_body"), response_body=info.get("_resp_body"))
        (d / f"{datetime.now():%Y%m%d_%H%M%S}_{info['id'][:8]}.json").write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    def _client(self, flow: http.HTTPFlow) -> str | None:
        client = flow.client_conn
        if client.id not in self._client_desc:
            if len(self._client_desc) > 2000:
                self._client_desc.clear()
            self._client_desc[client.id] = procinfo.describe_client(client.peername, self.listen_port)
        return self._client_desc[client.id]

    def _print(self, rec: dict) -> None:
        st = rec["status"]
        plain = bool(self._log_file) or os.environ.get("AIMON_NO_COLOR")     # 写进文件时不要颜色控制符
        color = "" if plain else _COLOR.get(st, "")
        reset = "" if plain else _RESET
        resp = ", ".join(rec["response_models"]) or "-"
        line = (f"{color}[{rec['time'][11:]}] {STATUS_LABEL.get(st, st):<5}{reset} "
                f"{rec['host']}{rec['path']}  请求 {rec['request_model']} → 回复 {resp}"
                f"{'  (流式)' if rec['streamed'] else ''}"
                f"{'  来源 ' + rec['client'] if rec['client'] else ''}")
        if rec["reason"] and st != "match":
            line += f"  [{rec['reason']}]"
        self.say(line, stamp=False)


def _json_body(req) -> tuple[Any, str | None]:
    try:
        raw = req.get_content(strict=False)
    except Exception as e:  # noqa: BLE001  解压失败等
        return None, f"读取正文失败：{e}"
    if not raw:
        return None, None
    try:
        return json.loads(raw), None
    except (ValueError, UnicodeDecodeError) as e:
        return None, f"{type(e).__name__}: {str(e)[:80]}"


def _modes() -> str:
    try:
        m = ctx.options.mode
        return ",".join(m) if not isinstance(m, str) else m
    except Exception:  # noqa: BLE001
        return "?"


def _mtime(path: Path | None) -> float | None:
    from .config import DEFAULT_CONFIG_PATH
    try:
        return (path or DEFAULT_CONFIG_PATH).stat().st_mtime
    except OSError:
        return None
