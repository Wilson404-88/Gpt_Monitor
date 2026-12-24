"""GPT（OpenAI 官方及 OpenAI 兼容接口）和 Claude（Anthropic Messages 接口，可选）的请求识别、模型字段提取和一致性判定。

只包含纯函数，不依赖 mitmproxy，便于单独测试。
"""
from __future__ import annotations

import fnmatch
import json
import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Iterator

KIND_CHAT = "chat.completions"
KIND_RESPONSES = "responses"
KIND_COMPLETIONS = "completions"
KIND_CHATGPT_WEB = "chatgpt.conversation"
KIND_MESSAGES = "anthropic.messages"

CHATGPT_HOSTS = ("chatgpt.com", "chat.openai.com")
CLAUDE_MODEL_PATTERN = r"^(anthropic/)?claude"

# Responses API 的流式 / WebSocket 事件里，表示一次回复结束的事件类型
TERMINAL_EVENT_TYPES = {
    "response.completed",
    "response.done",
    "response.failed",
    "response.incomplete",
    "error",
}

# 日期快照后缀：-2024-08-06、-0613，或 Claude 的 -20251001
_SNAPSHOT_RE = re.compile(r"^-(\d{4}-\d{2}-\d{2}|\d{8}|\d{4})$")
# ChatGPT 网页 / 桌面端回复里标注实际模型的字段（default_model_slug 是账户默认值，不算）
_SLUG_KEYS = ("model_slug", "resolved_model_slug")


def is_chatgpt_host(host: str) -> bool:
    host = host.lower()
    return any(host == h or host.endswith("." + h) for h in CHATGPT_HOSTS)


def classify_endpoint(method: str, host: str, path: str) -> str | None:
    """按 URL 判断是不是一次「请求模型生成回复」的调用，返回接口类型。"""
    if method.upper() != "POST":
        return None
    p = path.split("?", 1)[0].rstrip("/").lower()
    # 登录后是 backend-api，未登录（游客）是 backend-anon；中间可能多一段（如 /f/）。路径再变时由插件按请求内容兜底识别
    if is_chatgpt_host(host) and re.search(r"/backend-[a-z0-9-]+/(?:[a-z0-9_-]+/)?conversation$", p):
        return KIND_CHATGPT_WEB
    if p.endswith("/chat/completions"):
        return KIND_CHAT
    if p.endswith("/responses"):          # 含 chatgpt.com/backend-api/codex/responses（Codex）
        return KIND_RESPONSES
    if p.endswith("/completions"):
        return KIND_COMPLETIONS
    if p.endswith("/v1/messages"):        # Claude；/v1/messages/count_tokens、/batches 不生成回复，不算
        return KIND_MESSAGES
    return None


def normalize_model(name: str) -> str:
    n = name.strip().lower()
    for prefix in ("openai/", "anthropic/"):      # OpenRouter 等聚合站的写法
        if n.startswith(prefix):
            return n[len(prefix):]
    return n


def is_gpt_model(name: str | None, pattern: str) -> bool:
    return bool(name) and re.search(pattern, name.strip(), re.IGNORECASE) is not None


def is_claude_model(name: str | None) -> bool:
    return is_gpt_model(name, CLAUDE_MODEL_PATTERN)


# ---------------------------------------------------------------- 请求解析

def extract_request_model(body: Any) -> str | None:
    if isinstance(body, dict):
        m = body.get("model")
        if isinstance(m, str) and m.strip():
            return m.strip()
        r = body.get("response")          # WebSocket: {"type": "response.create", "response": {"model": ...}}
        if isinstance(r, dict) and isinstance(r.get("model"), str):
            return r["model"].strip()
    return None


# ---------------------------------------------------------------- 回复解析

def iter_sse_data(text: str) -> Iterator[str]:
    """按 SSE 规范拼出每个事件的 data 字段。"""
    data: list[str] = []
    for line in text.splitlines():
        if line == "":
            if data:
                yield "\n".join(data)
                data = []
        elif line.startswith("data:"):
            v = line[5:]
            data.append(v[1:] if v.startswith(" ") else v)
    if data:
        yield "\n".join(data)


def parse_payloads(raw: bytes, content_type: str = "") -> list[Any]:
    """把回复正文解析成 JSON 对象列表：普通 JSON 是 1 个，SSE 是每个事件 1 个。"""
    text = raw.decode("utf-8", errors="replace")
    stripped = text.lstrip()
    is_sse = "event-stream" in content_type.lower() or stripped.startswith(("data:", "event:", ":"))
    if not is_sse:
        try:
            return [json.loads(text)]
        except ValueError:
            # 少数中转站返回 NDJSON
            out = []
            for line in text.splitlines():
                line = line.strip()
                if line:
                    try:
                        out.append(json.loads(line))
                    except ValueError:
                        pass
            return out
    out = []
    for data in iter_sse_data(text):
        if data.strip() == "[DONE]":
            continue
        try:
            out.append(json.loads(data))
        except ValueError:
            pass
    return out


def _walk_slugs(obj: Any, out: list[str], depth: int = 0) -> None:
    if depth > 40:
        return
    if isinstance(obj, dict):
        for k in _SLUG_KEYS:
            v = obj.get(k)
            if isinstance(v, str) and v:
                out.append(v)
        # ChatGPT 网页的增量补丁格式：{"p": "/message/metadata/model_slug", "o": "replace", "v": "gpt-5"}
        p, v = obj.get("p"), obj.get("v")
        if isinstance(p, str) and isinstance(v, str) and v and p.rsplit("/", 1)[-1] in _SLUG_KEYS:
            out.append(v)
        for val in obj.values():
            if isinstance(val, (dict, list)):
                _walk_slugs(val, out, depth + 1)
    elif isinstance(obj, list):
        for val in obj:
            if isinstance(val, (dict, list)):
                _walk_slugs(val, out, depth + 1)


def fallback_model(obj: Any) -> str | None:
    """Claude 接口的服务端回退：请求的模型拒答后由另一个模型接着回答，回复里有一个 fallback 内容块写明换成了谁。
    流式回复里它是一个 content_block_start 事件（开头的 message_start 仍是原模型）；非流式时在 content 列表里。"""
    if not isinstance(obj, dict):
        return None
    blocks = [obj.get("content_block")] if obj.get("type") == "content_block_start" else obj.get("content")
    for b in reversed(blocks if isinstance(blocks, list) else []):       # 可能连续换了几次，以最后一个为准
        if isinstance(b, dict) and b.get("type") == "fallback" and isinstance(b.get("to"), dict):
            m = b["to"].get("model")
            return m if isinstance(m, str) and m else None
    return None


def extract_response_models(obj: Any) -> list[str]:
    """从一个回复对象（或一个流式事件）里取出声明的模型名。"""
    out: list[str] = []
    if isinstance(obj, dict):
        m = obj.get("model")                       # Chat Completions / Completions
        if isinstance(m, str) and m:
            out.append(m)
        r = obj.get("response")                    # Responses API 事件
        if isinstance(r, dict) and isinstance(r.get("model"), str) and r["model"]:
            out.append(r["model"])
        s = obj.get("message") if obj.get("type") == "message_start" else None      # Claude 流式回复的第一个事件
        if isinstance(s, dict) and isinstance(s.get("model"), str) and s["model"]:
            out.append(s["model"])
        fb = fallback_model(obj)
        if fb and fb not in out:
            out.append(fb)
    _walk_slugs(obj, out)                          # ChatGPT 网页 / 桌面端
    return out


def collect_response_models(payloads: Iterable[Any]) -> list[str]:
    seen: dict[str, None] = {}
    for obj in payloads:
        for m in extract_response_models(obj):
            seen.setdefault(m, None)
    return list(seen)


_SSE_START = (b"data:", b"event:", b"id:", b"retry:", b":")


class ModelScanner:
    """边接收回复边提取模型名，不保留整段正文（结果与 collect_response_models(parse_payloads(...)) 一致）。

    - SSE（流式）回复：每收齐一个事件就解析、取出模型名，然后丢弃；只缓存未收完的一行 / 一个事件。
    - 其他回复（普通 JSON / NDJSON）：必须等正文收完才能解析，缓存前 limit 字节，finish() 时解析。
    - 单行或单个事件超过 limit 字节时丢弃这一事件（多半是图片之类的大块数据），不影响其他事件。
    - keep_raw=True 时另存前 limit 字节原文，供 debug_dump 使用。
    """

    def __init__(self, content_type: str = "", limit: int = 20_000_000, keep_raw: bool = False):
        self.content_type = content_type
        self.limit = limit
        self.sse: bool | None = True if "event-stream" in content_type.lower() else None   # None：看到正文开头再定
        self.raw: bytearray | None = bytearray() if keep_raw else None
        self.truncated = False
        self.fallback: str | None = None  # Claude 服务端回退后实际回答的模型
        self._models: dict[str, None] = {}
        self._body = bytearray()          # 非 SSE 的正文；或还没判断类型前收到的数据
        self._line = bytearray()          # SSE：未收完的一行
        self._skip_line = False           # SSE：当前行太长，丢弃到行尾
        self._data: list[bytes] = []      # SSE：当前事件已收到的 data 行
        self._data_len = 0
        self._drop_event = False

    # ---- 输入

    def feed(self, chunk: bytes) -> None:
        if not chunk:
            return
        if self.raw is not None and len(self.raw) < self.limit:
            self.raw += chunk[: self.limit - len(self.raw)]
        if self.sse is None:
            self._body += chunk
            head = bytes(self._body[:64]).lstrip()
            if not head:
                return
            self.sse = head.startswith(_SSE_START)
            if not self.sse:
                if len(self._body) > self.limit:
                    del self._body[self.limit:]
                    self.truncated = True
                return
            chunk, self._body = bytes(self._body), bytearray()
        if self.sse:
            self._feed_sse(chunk)
        else:
            self._keep_body(chunk)

    def _keep_body(self, chunk: bytes) -> None:
        room = self.limit - len(self._body)
        if len(chunk) > room:
            self.truncated = True
        if room > 0:
            self._body += chunk[:room]

    def _feed_sse(self, chunk: bytes) -> None:
        if self._skip_line:               # 正在丢弃超长的一行：丢到这一行的换行符为止
            nl = chunk.find(b"\n")
            if nl < 0:
                return
            chunk, self._skip_line = chunk[nl + 1:], False
        end = chunk.rfind(b"\n")
        if end < 0:
            self._append_line(chunk)
            return
        self._line += chunk[:end]
        lines = bytes(self._line).split(b"\n")
        self._line = bytearray()
        for line in lines:
            self._handle_line(line)
        self._append_line(chunk[end + 1:])

    def _append_line(self, part: bytes) -> None:
        if self._skip_line:
            return
        if len(self._line) + len(part) > self.limit:
            self._line, self._skip_line, self._drop_event, self.truncated = bytearray(), True, True, True
            return
        self._line += part

    def _handle_line(self, line: bytes) -> None:
        if line.endswith(b"\r"):
            line = line[:-1]
        if not line:
            self._dispatch()
        elif line.startswith(b"data:"):
            v = line[5:]
            v = v[1:] if v.startswith(b" ") else v
            self._data_len += len(v)
            if self._data_len > self.limit:
                self._drop_event, self.truncated = True, True
            if not self._drop_event:
                self._data.append(v)

    def _dispatch(self) -> None:
        data, drop = self._data, self._drop_event
        self._data, self._data_len, self._drop_event = [], 0, False
        if drop or not data:
            return
        text = b"\n".join(data).decode("utf-8", errors="replace")
        if text.strip() == "[DONE]":
            return
        try:
            obj = json.loads(text)
        except ValueError:
            return
        self._collect(obj)

    def _collect(self, obj: Any) -> None:
        self.fallback = fallback_model(obj) or self.fallback
        for m in extract_response_models(obj):
            self._models.setdefault(m, None)

    # ---- 输出

    def finish(self) -> list[str]:
        """正文收完（或连接中断）时调用，返回目前为止找到的模型名。可以重复调用。"""
        if self.sse is None and self._body:
            self.sse = bytes(self._body).lstrip().startswith(_SSE_START)
            if self.sse:
                body, self._body = bytes(self._body), bytearray()
                self._feed_sse(body)
        if self.sse:
            if self._line and not self._skip_line:
                line, self._line = bytes(self._line), bytearray()
                for part in line.split(b"\n"):
                    self._handle_line(part)
            self._dispatch()
        elif self._body:
            body, self._body = bytes(self._body), bytearray()
            for obj in parse_payloads(body, self.content_type):
                self._collect(obj)
        return list(self._models)


# ---------------------------------------------------------------- 判定

@dataclass
class Rules:
    allow_snapshot_suffix: bool = True
    unverifiable_request_models: list[str] = field(default_factory=lambda: ["auto"])
    aliases: dict[str, list[str]] = field(default_factory=dict)

    @classmethod
    def from_config(cls, cfg: dict) -> "Rules":
        r = cfg.get("rules", {})
        return cls(
            allow_snapshot_suffix=bool(r.get("allow_snapshot_suffix", True)),
            unverifiable_request_models=[normalize_model(x) for x in r.get("unverifiable_request_models", ["auto"])],
            aliases={k: list(v) for k, v in (r.get("aliases") or {}).items()},
        )


@dataclass
class Verdict:
    status: str          # match / mismatch / unverifiable / no_response_model
    reason: str = ""
    mismatched: list[str] = field(default_factory=list)


def models_equivalent(req: str, resp: str, rules: Rules) -> bool:
    rq, rp = normalize_model(req), normalize_model(resp)
    if rq == rp:
        return True
    if rules.allow_snapshot_suffix and rp.startswith(rq) and _SNAPSHOT_RE.match(rp[len(rq):]):
        return True
    for pat, allowed in rules.aliases.items():
        if fnmatch.fnmatchcase(rq, pat.lower()) and any(fnmatch.fnmatchcase(rp, a.lower()) for a in allowed):
            return True
    return False


def compare_models(req_model: str | None, resp_models: list[str], rules: Rules) -> Verdict:
    if not req_model:
        return Verdict("unverifiable", "请求里没有 model 字段")
    if normalize_model(req_model) in rules.unverifiable_request_models:
        return Verdict("unverifiable", f"请求模型为 {req_model}，由服务端自动选择")
    if not resp_models:
        return Verdict("no_response_model", "回复里没有找到模型字段")
    bad = [m for m in resp_models if not models_equivalent(req_model, m, rules)]
    if bad:
        return Verdict("mismatch", f"请求 {req_model}，回复 {', '.join(bad)}", bad)
    return Verdict("match")
