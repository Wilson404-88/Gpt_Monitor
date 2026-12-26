"""把监控用的环境变量写进 Codex 的 .env（<Codex 主目录>\\.env），停止监控时删掉。

codex.exe 每次启动都会读这个文件，其中的值优先于进程自己的环境变量（0.179、0.180 实测）。VS Code 扩展、命令行、
ChatGPT 桌面端用的都是 codex.exe。只写用户环境变量时，VS Code 扩展拿不到：它的 codex.exe 继承的是 VS Code 启动时
的环境变量，VS Code 先开着就一直是旧的；写进 .env 后重新加载 VS Code 窗口即可。

只增删自己的那一段，文件里原有的内容不动。
"""
from __future__ import annotations

import os
import re
from pathlib import Path

START = "# >>> AI Monitor（自动写入，停止监控时自动删除）>>>"
END = "# <<< AI Monitor <<<"
_BLOCK = re.compile(rb"\r?\n?" + re.escape(START.encode()) + rb".*?" + re.escape(END.encode()) + rb"\r?\n?", re.S)
_PROXY = re.compile(rb'^HTTPS_PROXY="(.*)"\r?$', re.M)

RELOAD_HINT = "在 VS Code 里按 Ctrl+Shift+P，执行「开发人员: 重新加载窗口」（Developer: Reload Window）"


def env_file() -> Path | None:
    """Codex 的 .env 路径（文件不一定存在）；没有 Codex 主目录（没用过 Codex）时返回 None。"""
    d = Path(os.environ.get("CODEX_HOME") or os.path.expanduser(r"~\.codex"))
    return d / ".env" if d.is_dir() else None


def _read(f: Path | None) -> bytes:
    try:
        return f.read_bytes() if f else b""
    except FileNotFoundError:
        return b""


def _strip(data: bytes) -> bytes:
    """去掉本工具写的那一段。"""
    m = _BLOCK.search(data)
    if not m:
        return data
    head, tail = data[:m.start()], data[m.end():]
    return head + (b"\n" if head and tail and not head.endswith(b"\n") else b"") + tail


def _quote(v: str) -> str:
    return '"' + re.sub(r'([\\"$])', r"\\\1", v) + '"'      # 双引号里这三个字符要转义（Windows 路径全是反斜杠）


def write(values: dict[str, str]) -> Path | None:
    """写在文件末尾：同名变量以最后一次出现的为准。返回写入的文件；没用过 Codex 时不写，返回 None。"""
    f = env_file()
    if f is None:
        return None
    body = "".join(f"{k}={_quote(v)}\n" for k, v in values.items())
    f.write_bytes(_strip(_read(f)) + f"\n{START}\n{body}{END}\n".encode("utf-8"))
    return f


def clear() -> bool:
    """删掉本工具写的那一段；删完是空的就删除文件。返回有没有改动。"""
    f = env_file()
    old = _read(f)
    new = _strip(old)
    if new == old:
        return False
    if new.strip():
        f.write_bytes(new)
    else:
        f.unlink()
    return True


def current() -> tuple[str, float] | None:
    """本工具写入的代理地址和文件修改时间；没有写入时返回 None。"""
    f = env_file()
    block = _BLOCK.search(_read(f))
    m = _PROXY.search(block.group()) if block else None
    return (m.group(1).decode("utf-8", "replace"), f.stat().st_mtime) if m else None
