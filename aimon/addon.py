"""mitmproxy 插件：识别 GPT 请求，比对请求模型与回复模型，记录日志并在不一致时通知。"""
from __future__ import annotations

import asyncio
import json
import os
import time
import zlib
from datetime import datetime
from pathlib import Path
from typing import Any

from mitmproxy import ctx, http
from mitmproxy.net import encoding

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

    def __call__(self, chunk: bytes) -> bytes:
        if chunk and not self._failed:
            try:
                self._consume(chunk)
            except Exception:  # noqa: BLE001  解析出错只影响判定，绝不能影响转发
                self._failed = True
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

    def done(self) -> None:
        for p in self._chatgpt_pending:
            self._report(p["info"], p["verdict"], p["models"])
        self._chatgpt_pending.clear()

    # ------------------------------------------------------------ HTTP

    def requestheaders(self, flow: http.HTTPFlow) -> None:
        req = flow.request
        if req.headers.get("upgrade", "").lower() == "websocket":
            return
        if gr.classify_endpoint(req.method, req.pretty_host, req.path) is None:
            req.stream = True        # 与模型无关的请求（上传文件等）直接流式转发，不在内存里攒整段正文

    def request(self, flow: http.HTTPFlow) -> None:
        req = flow.request
        if req.headers.get("upgrade", "").lower() == "websocket":
            flow.metadata["aimon_ws"] = {"base": self._base_info(flow, "websocket", None), "pending": None}
            return
        kind = gr.classify_endpoint(req.method, req.pretty_host, req.path)
        if kind is None:
            return
        self._maybe_reload()
        try:
            body = json.loads(req.get_content(strict=False) or b"null")
        except ValueError:
            return
        model = gr.extract_request_model(body)
        if kind != gr.KIND_CHATGPT_WEB and not gr.is_gpt_model(model, self.cfg["gpt_model_pattern"]):
            return  # 目前只检查 GPT 系列
        info = self._base_info(flow, kind, model)
        info["stream_requested"] = bool(isinstance(body, dict) and body.get("stream"))
        if self.cfg.get("debug_dump"):
            info["_req_body"] = req.get_text(strict=False)
        flow.metadata["aimon"] = info

    def responseheaders(self, flow: http.HTTPFlow) -> None:
        info = flow.metadata.get("aimon")
        ctype = flow.response.headers.get("content-type", "").lower()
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

    def response(self, flow: http.HTTPFlow) -> None:
        info = flow.metadata.get("aimon")
        if info is None or flow.response.status_code == 101:
            return
        models = self._response_models(flow, info)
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
        verdict = gr.compare_models(info["request_model"], models, self.rules)
        if verdict.status == "no_response_model" and info["kind"] == gr.KIND_CHATGPT_WEB:
            self._defer_chatgpt(info, verdict)
            return
        self._report(info, verdict, models)

    def error(self, flow: http.HTTPFlow) -> None:
        info = flow.metadata.get("aimon")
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
            verdict = gr.compare_models(info["request_model"], models, self.rules)
            note = f"连接被{who}提前关闭（{msg}），按已收到的回复判定"
            verdict.reason = f"{verdict.reason}；{note}" if verdict.reason else note
        elif by_client:
            verdict = gr.Verdict("incomplete", f"客户端在收到模型信息前关闭了连接（{msg}），常见于手动停止生成或关闭页面")
        else:
            verdict = gr.Verdict("error", f"连接异常：{msg}{_upstream_hint()}")
        self._report(info, verdict, models)

    # ------------------------------------------------------------ WebSocket（Responses API 的 WebSocket 传输）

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
            if model is None:
                return
            self._ws_finish(st)
            if gr.is_gpt_model(model, self.cfg["gpt_model_pattern"]) or gr.is_chatgpt_host(flow.request.pretty_host):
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

    def _defer_chatgpt(self, info: dict, verdict: gr.Verdict) -> None:
        entry = {"info": info, "verdict": verdict, "models": [], "t": time.monotonic()}
        self._chatgpt_pending.append(entry)
        try:
            asyncio.get_running_loop().call_later(CHATGPT_LINK_SECONDS, self._expire_chatgpt, entry)
        except RuntimeError:
            self._expire_chatgpt(entry)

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
        client = flow.client_conn
        if client.id not in self._client_desc:
            if len(self._client_desc) > 2000:
                self._client_desc.clear()
            self._client_desc[client.id] = procinfo.describe_client(client.peername, self.listen_port)
        return {
            "id": flow.id,
            "kind": kind,
            "host": flow.request.pretty_host,
            "path": flow.request.path.split("?", 1)[0],
            "client": self._client_desc[client.id],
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

        if self.cfg.get("debug_dump") and verdict.status in ("mismatch", "no_response_model"):
            self._dump(rec, info)
        self._write_log(rec)
        self._print(rec)

    def _write_log(self, rec: dict) -> None:
        path = self.log_dir / f"{datetime.now():%Y%m%d}.jsonl"
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def _dump(self, rec: dict, info: dict) -> None:
        d = self.log_dir / "dumps"
        d.mkdir(exist_ok=True)
        data = dict(rec, request_body=info.get("_req_body"), response_body=info.get("_resp_body"))
        (d / f"{datetime.now():%Y%m%d_%H%M%S}_{info['id'][:8]}.json").write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    @staticmethod
    def _print(rec: dict) -> None:
        st = rec["status"]
        color = "" if os.environ.get("AIMON_NO_COLOR") else _COLOR.get(st, "")
        reset = "" if os.environ.get("AIMON_NO_COLOR") else _RESET
        resp = ", ".join(rec["response_models"]) or "-"
        line = (f"{color}[{rec['time'][11:]}] {STATUS_LABEL.get(st, st):<5}{reset} "
                f"{rec['host']}{rec['path']}  请求 {rec['request_model']} → 回复 {resp}"
                f"{'  (流式)' if rec['streamed'] else ''}"
                f"{'  来源 ' + rec['client'] if rec['client'] else ''}")
        if rec["reason"] and st != "match":
            line += f"  [{rec['reason']}]"
        safe_print(line)


def _mtime(path: Path | None) -> float | None:
    from .config import DEFAULT_CONFIG_PATH
    try:
        return (path or DEFAULT_CONFIG_PATH).stat().st_mtime
    except OSError:
        return None
