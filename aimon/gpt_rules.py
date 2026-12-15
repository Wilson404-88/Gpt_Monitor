"""GPT（OpenAI 官方及 OpenAI 兼容接口）的请求识别、模型字段提取和一致性判定。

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

CHATGPT_HOSTS = ("chatgpt.com", "chat.openai.com")

# Responses API 的流式 / WebSocket 事件里，表示一次回复结束的事件类型
TERMINAL_EVENT_TYPES = {
    "response.completed",
    "response.done",
    "response.failed",
    "response.incomplete",
    "error",
}

# 日期快照后缀：-2024-08-06 或 -0613
_SNAPSHOT_RE = re.compile(r"^-(\d{4}-\d{2}-\d{2}|\d{4})$")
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
    if is_chatgpt_host(host) and re.search(r"/backend-api/(f/)?conversation$", p):
        return KIND_CHATGPT_WEB
    if p.endswith("/chat/completions"):
        return KIND_CHAT
    if p.endswith("/responses"):          # 含 chatgpt.com/backend-api/codex/responses（Codex）
        return KIND_RESPONSES
    if p.endswith("/completions"):
        return KIND_COMPLETIONS
    return None


def normalize_model(name: str) -> str:
    n = name.strip().lower()
    if n.startswith("openai/"):           # OpenRouter 等聚合站的写法
        n = n[len("openai/"):]
    return n


def is_gpt_model(name: str | None, pattern: str) -> bool:
    return bool(name) and re.search(pattern, name.strip(), re.IGNORECASE) is not None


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
    _walk_slugs(obj, out)                          # ChatGPT 网页 / 桌面端
    return out


def collect_response_models(payloads: Iterable[Any]) -> list[str]:
    seen: dict[str, None] = {}
    for obj in payloads:
        for m in extract_response_models(obj):
            seen.setdefault(m, None)
    return list(seen)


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
