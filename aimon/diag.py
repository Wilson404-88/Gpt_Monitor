"""导出诊断包：把排查问题需要的信息打成一个 zip，方便用户发给开发者。

包含：版本与系统信息、当前系统代理与上游判断、证书状态、配置（抹掉密码和网址里的账号）、
monitor.log 最近部分、logs\\debug 下的调试日志、最近几天的判定记录、state 下的备份文件。
不包含：根证书和私钥（certs）、dumps 里的对话原文。
"""
from __future__ import annotations

import json
import os
import platform
import re
import socket
import sys
import zipfile
from datetime import datetime
from pathlib import Path

from . import __version__, health, sysproxy
from .config import FROZEN

_USERINFO = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/@\s:]+(?::[^/@\s]*)?@")


def redact(text: str) -> str:
    """抹掉网址里的账号密码：http://user:pass@host → http://***@host"""
    return _USERINFO.sub(r"\1***@", text)


def _tail_lines(path: Path, n: int) -> str:
    try:
        with path.open("rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 400 * n))
            data = f.read().decode("utf-8", "replace")
    except OSError as e:
        return f"（读取失败：{e}）"
    return "\n".join(data.splitlines()[-n:])


def _safe_config(cfg: dict) -> dict:
    out = {k: v for k, v in cfg.items() if not k.startswith("_")}
    if out.get("upstream_auth"):
        out["upstream_auth"] = "***"
    return json.loads(redact(json.dumps(out, ensure_ascii=False)))


def _info(cfg: dict, status: dict | None) -> str:
    lines = [f"AI Monitor {__version__}（{'安装版' if FROZEN else '源码'}）  导出时间 {datetime.now():%Y-%m-%d %H:%M:%S}",
             f"系统：{platform.platform()}  Python {sys.version.split()[0]}"]
    try:
        s = sysproxy.read()
        lines.append(f"当前系统代理：flags={s.flags}（代理={'开' if s.proxy_enabled else '关'}，PAC={'开' if s.pac_enabled else '关'}）"
                     f" server={redact(s.server)!r} autoconfig={redact(s.autoconfig)!r}")
        # 绕过列表里可能有用户的私人域名：只记条数和与 OpenAI / ChatGPT 相关的条目
        items = [x for x in s.bypass.split(";") if x.strip()]
        from .service import filter_bypass          # 与运行时同一套规则：会让监控域名绕开本工具的条目
        kept = set(filter_bypass(s.bypass, cfg["intercept_hosts"]).split(";"))
        related = [x for x in items if x not in kept]
        lines.append(f"绕过列表：共 {len(items)} 项；可能影响监控的条目：{related or '无'}")
        up, warn = sysproxy.upstream_from_settings(s)
        lines.append(f"按系统代理推出的上游：{up or '直连'}{('；' + warn) if warn else ''}")
        if up and (hp := sysproxy.split_hostport(up)):
            lines.append(f"上游端口可连接：{sysproxy.tcp_reachable(hp[0], hp[1], 2.0)}")
        dead = sysproxy.dead_local_proxy(s)
        if dead:
            lines.append(f"注意：系统代理指向的本机端口没有程序监听：{dead}")
    except Exception as e:  # noqa: BLE001
        lines.append(f"读取系统代理失败：{e}")
    for k in ("HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "SSL_CERT_FILE"):
        v = os.environ.get(k) or os.environ.get(k.lower())
        if v:
            lines.append(f"本进程环境变量 {k}={redact(v)}")
    try:
        from .service import ca_installed
        lines.append(f"根证书已安装：{ca_installed(cfg['cert_dir'])}")
    except Exception as e:  # noqa: BLE001
        lines.append(f"检查根证书失败：{e}")
    try:
        with socket.create_connection((cfg["listen_host"], int(cfg["listen_port"])), timeout=1):
            lines.append(f"监听端口 {cfg['listen_host']}:{cfg['listen_port']}：有程序在监听")
    except OSError:
        lines.append(f"监听端口 {cfg['listen_host']}:{cfg['listen_port']}：没有程序在监听")
    if status is not None:
        lines.append("服务状态：" + redact(json.dumps(status, ensure_ascii=False)))
    return "\n".join(lines) + "\n"


def export(cfg: dict, dest_dir: str | Path, status: dict | None = None, messages: list[str] | None = None) -> Path:
    """生成诊断包，返回 zip 路径。"""
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    out = dest / f"AIMonitor-诊断-{datetime.now():%Y%m%d-%H%M%S}.zip"
    log_dir = Path(cfg["log_dir"])
    state_dir = Path(cfg.get("_config_path") or "config.json").resolve().parent / "state"
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("info.txt", _info(cfg, status))
        # 不联网的自检项；绕过列表里的地址可能是用户的私人域名，这一项在 info.txt 里只记与监控有关的条目
        z.writestr("self_check.txt", redact(health.as_text(health.run_all(cfg, status or {}, network=False))))
        z.writestr("config.json", json.dumps(_safe_config(cfg), ensure_ascii=False, indent=2))
        if messages:
            z.writestr("recent_messages.txt", redact("\n".join(messages)))
        for name in ("monitor.log", "monitor.log.1"):
            if (log_dir / name).exists():
                z.writestr(f"logs/{name}", redact(_tail_lines(log_dir / name, 3000)))
        dbg = log_dir / "debug"
        if dbg.is_dir():
            for f in sorted(dbg.iterdir()):
                if f.is_file() and f.stat().st_size < 20_000_000:
                    z.writestr(f"logs/debug/{f.name}", redact(f.read_bytes().decode("utf-8", "replace")))
        for f in sorted(log_dir.glob("*.jsonl"))[-3:]:
            z.writestr(f"logs/{f.name}", _tail_lines(f, 500))
        if state_dir.is_dir():
            for f in state_dir.glob("*.json"):
                z.writestr(f"state/{f.name}", redact(f.read_text(encoding="utf-8", errors="replace")))
    return out
