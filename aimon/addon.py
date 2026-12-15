"""mitmproxy 插件：识别 GPT 请求，比对请求模型与回复模型，记录日志并在不一致时通知。"""
from __future__ import annotations

import asyncio
import json
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from mitmproxy import ctx, http

from .console import safe_print
from mitmproxy.net import encoding

from . import gpt_rules as gr
from . import procinfo
from .config import load_config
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
        if info is None or (info.get("aux_chatgpt") and "event-stream" not in ctype):
            return
        # 一律按流转发：边转发给客户端边留一份用于解析，不影响流式输出的实时性
        # （有些中转站流式回复的 content-type 不是 text/event-stream，按内容类型判断会把流攒成一整块）
        buf = bytearray()
        limit = int(self.cfg["max_capture_bytes"])
        info["_buf"] = buf

        def tap(chunk: bytes) -> bytes:
            if len(buf) < limit:
                buf.extend(chunk)
            return chunk

        flow.response.stream = tap

    def response(self, flow: http.HTTPFlow) -> None:
        info = flow.metadata.get("aimon")
        if info is None or flow.response.status_code == 101:
            return
        raw = self._response_bytes(flow, info)
        ctype = flow.response.headers.get("content-type", "")
        models = gr.collect_response_models(gr.parse_payloads(raw, ctype)) if raw else []

        if info.get("aux_chatgpt"):
            if models:
                self._link_chatgpt(models)
            return

        info["http_status"] = flow.response.status_code
        info["streamed"] = bool(info.get("stream_requested")) or "event-stream" in ctype.lower()
        if self.cfg.get("debug_dump"):
            info["_resp_body"] = raw.decode("utf-8", errors="replace")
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
        raw = self._response_bytes(flow, info) if resp is not None else b""
        ctype = resp.headers.get("content-type", "") if resp is not None else ""
        models = gr.collect_response_models(gr.parse_payloads(raw, ctype)) if raw else []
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
            verdict = gr.Verdict("error", f"连接异常：{msg}")
        self._report(info, verdict, models)

    # ------------------------------------------------------------ WebSocket（Responses API 的 WebSocket 传输）

    def websocket_message(self, flow: http.HTTPFlow) -> None:
        st = flow.metadata.get("aimon_ws")
        if st is None or flow.websocket is None:
            return
        msg = flow.websocket.messages[-1]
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
    def _response_bytes(flow: http.HTTPFlow, info: dict) -> bytes:
        if "_buf" in info:
            raw = bytes(info["_buf"])
            enc = flow.response.headers.get("content-encoding", "") if flow.response else ""
            if enc and enc.lower() != "identity":
                try:
                    raw = encoding.decode(raw, enc)
                except ValueError:
                    pass  # 被截断的压缩流无法解码，按原文解析（多半解析不出模型）
            return raw
        if flow.response is None:
            return b""
        return flow.response.get_content(strict=False) or b""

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
