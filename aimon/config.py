"""读取 config.json，并用默认值补齐缺失项。"""
from __future__ import annotations

import copy
import json
import os
import sys
from pathlib import Path

# 源码运行：程序文件和数据（config.json、logs、certs、state）都在项目目录。
# 打包成 exe 运行：程序文件在安装目录（只读），数据放在 %LOCALAPPDATA%\AIMonitor。
FROZEN = bool(getattr(sys, "frozen", False))
APP_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
DATA_DIR = (Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "AIMonitor") if FROZEN else APP_DIR
DEFAULT_CONFIG_PATH = DATA_DIR / "config.json"

DEFAULTS: dict = {
    # 本工具监听的地址。系统代理 / CLI 的 HTTPS_PROXY 指向这里。
    "listen_host": "127.0.0.1",
    "listen_port": 8899,
    # 上游代理："auto" = 跟随系统代理（其次是环境变量 HTTPS_PROXY），"none" = 直连，
    # 或写明 "http://127.0.0.1:7890"。
    "upstream_proxy": "auto",
    "upstream_auth": "",
    # 启动时把 Windows 系统代理指向本工具，退出时恢复。
    "set_system_proxy": True,
    # 系统代理被其他程序（如 Clash 开关系统代理）改掉后，自动跟随新的上游并重新接管。
    "keep_system_proxy": True,
    # 把 HTTPS_PROXY、证书路径等写入当前用户的环境变量和 Codex 的 .env，让之后新开的终端里的 CLI、重新加载窗口后的
    # VS Code Codex 扩展经过监控；关闭 / 退出时恢复原值。
    "cli_env": False,
    # 需要解密检查的域名。"*.example.com" 表示子域名；写 "*" 表示解密所有 HTTPS（不推荐）。
    # 用第三方中转站时，把中转站域名加进来。
    "intercept_hosts": [
        "api.openai.com",
        "chatgpt.com",
        "chat.openai.com",
        "*.openai.azure.com",
    ],
    # 只检查请求模型名匹配此正则的请求（GPT 系列）。
    "gpt_model_pattern": r"^(ft:)?(openai/)?(gpt|chatgpt|o\d|codex|text-davinci|davinci|babbage|computer-use)",
    # 同时检查 Claude 模型（Anthropic Messages 接口 /v1/messages，以及兼容接口里的 claude-*）。默认关闭。
    # 官方接口的域名 api.anthropic.com 需要自己加进 intercept_hosts。
    "check_claude": False,
    "rules": {
        # gpt-4o -> gpt-4o-2024-08-06 这类「请求别名、回复带日期快照」视为一致。
        "allow_snapshot_suffix": True,
        # 这些请求模型由服务端自动选择，只记录实际模型，不判定是否一致。
        "unverifiable_request_models": ["auto"],
        # 额外允许的对应关系：{"请求模型通配": ["允许的回复模型通配", ...]}
        "aliases": {},
    },
    "notify": {
        "toast": True,          # Windows 右下角通知
        "popup": False,         # 额外弹出需要点击确认的对话框
        "on_missing_response_model": False,  # 回复里找不到模型字段时也通知
        "dedupe_seconds": 60,   # 同一组「站点+请求模型+回复模型」在这段时间内只通知一次
    },
    # 界面颜色："system" 跟随 Windows，"light" 浅色，"dark" 深色。
    "theme": "system",
    "log_dir": "logs",
    "cert_dir": "certs",
    # 判定记录和 dumps 原文保留多少天，0 = 永久保留。
    "log_retention_days": 0,
    # 单个回复最多缓存多少字节用于解析（流式回复照常实时转发给客户端）。
    "max_capture_bytes": 20_000_000,
    # 把不一致 / 找不到模型的请求与回复原文写到 logs/dumps，便于适配新格式。会包含对话内容。
    "debug_dump": False,
    # logs/debug 下的调试日志（流量摘要、内部错误、代理决策），不含请求和回复正文；每个文件最多约 6 MB
    "debug_log": True,
}


def _merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in override.items():
        if k.startswith("_"):
            continue  # "_说明" 之类的注释键
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config(path: str | Path | None = None) -> dict:
    path = Path(path) if path else DEFAULT_CONFIG_PATH
    user: dict = {}
    if path.exists():
        user = json.loads(path.read_text(encoding="utf-8-sig"))
    cfg = _merge(DEFAULTS, user)
    base = path.resolve().parent
    for key in ("log_dir", "cert_dir"):
        p = Path(cfg[key])
        cfg[key] = str(p if p.is_absolute() else (base / p))
    cfg["_config_path"] = str(path.resolve())
    return cfg


# 这些键整体替换而不是逐项合并（否则删掉的条目会留下来）
_REPLACE_KEYS = {"aliases", "intercept_hosts", "unverifiable_request_models"}


def update_config(path: str | Path | None, changes: dict) -> None:
    """把 changes 合并写回 config.json，保留文件里原有的其他键（包括 _ 开头的注释）。"""
    path = Path(path) if path else DEFAULT_CONFIG_PATH
    raw = json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}

    def deep(dst: dict, src: dict) -> None:
        for k, v in src.items():
            if isinstance(v, dict) and isinstance(dst.get(k), dict) and k not in _REPLACE_KEYS:
                deep(dst[k], v)
            else:
                dst[k] = copy.deepcopy(v)

    deep(raw, changes)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
