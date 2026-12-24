"""日志基础设施。

1. 人看的主日志 monitor.log：托盘进程和 mitmdump 子进程都会写。用 Windows 原生的「只追加」方式打开
   （FILE_APPEND_DATA），每次写入由系统保证落在文件末尾，两个进程交替写也不会互相覆盖。
   （之前子进程把继承来的文件句柄当 stdout，C 运行库的「追加」标志在子进程里丢失，子进程从启动时的位置往后写，
   会盖掉托盘之后追加的行。）
2. 调试日志 logs\\debug\\*.log：按用途分文件、按大小滚动，每个文件只有一个进程写。
   - traffic.log   子进程：经过本工具、被解密的每个请求（方法、路径、类型、长度、识别结果、状态、耗时），不含正文
   - errors.log    子进程：插件内部异常（含堆栈）、TLS 握手失败、asyncio 未处理异常
   - service.log   托盘 / 控制台进程：系统代理读写、上游判断、子进程启动与退出
   - tray.log      托盘进程：界面线程的未处理异常
   - mitmdump.log  子进程的原始 stdout / stderr（mitmproxy 自己的输出）
"""
from __future__ import annotations

import logging
import logging.handlers
import os
import sys
import threading
from datetime import datetime
from pathlib import Path

DEBUG_DIRNAME = "debug"
MAX_BYTES = 2_000_000
BACKUPS = 2

logging.raiseExceptions = False        # 写日志失败（磁盘满、文件被占用）时不向调用方抛异常、不打堆栈

_lock = threading.Lock()


def debug_dir(log_dir: str | Path) -> Path:
    return Path(log_dir) / DEBUG_DIRNAME


def get(name: str, log_dir: str | Path, enabled: bool = True) -> logging.Logger:
    """取名为 name 的调试日志（logs\\debug\\<name>.log）。log_dir 变了会换文件；enabled=False 时什么都不写。"""
    lg = logging.getLogger(f"aimon.debug.{name}")
    lg.propagate = False                  # 不进 mitmproxy 的终端输出
    path = debug_dir(log_dir) / f"{name}.log"
    with _lock:
        cur = lg.handlers[0] if lg.handlers else None
        if cur is not None and (not enabled or getattr(cur, "baseFilename", None) != str(path.resolve())):
            lg.removeHandler(cur)
            cur.close()
            cur = None
        if enabled and cur is None:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                h = logging.handlers.RotatingFileHandler(path, maxBytes=MAX_BYTES, backupCount=BACKUPS,
                                                         encoding="utf-8", delay=True)
                h.setFormatter(logging.Formatter("%(asctime)s.%(msecs)03d %(levelname)-5s %(message)s",
                                                 "%Y-%m-%d %H:%M:%S"))
                lg.addHandler(h)
            except OSError:
                pass
        lg.setLevel(logging.DEBUG if enabled else logging.CRITICAL + 1)
    return lg


def null() -> logging.Logger:
    """什么都不写的日志器（配置还不可用时用，不影响其它日志器的文件）。"""
    lg = logging.getLogger("aimon.debug.null")
    lg.propagate = False
    if not lg.handlers:
        lg.addHandler(logging.NullHandler())
    return lg


# ---------------------------------------------------------------- 只追加写入

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.CreateFileW.restype = wintypes.HANDLE
    _k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                 wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    _k32.WriteFile.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                               ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _INVALID = wintypes.HANDLE(-1).value

    def _append_bytes(path: Path, data: bytes) -> None:
        # FILE_APPEND_DATA（不带 FILE_WRITE_DATA）：系统保证每次写都在文件末尾；共享读写删，不妨碍别的进程
        h = _k32.CreateFileW(str(path), 0x0004, 0x1 | 0x2 | 0x4, None, 4, 0x80, None)   # OPEN_ALWAYS
        if h in (None, _INVALID):
            raise OSError(ctypes.get_last_error(), "CreateFileW 失败", str(path))
        try:
            n = wintypes.DWORD()
            if not _k32.WriteFile(h, data, len(data), ctypes.byref(n), None):
                raise OSError(ctypes.get_last_error(), "WriteFile 失败", str(path))
        finally:
            _k32.CloseHandle(h)
else:
    def _append_bytes(path: Path, data: bytes) -> None:
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            os.write(fd, data)
        finally:
            os.close(fd)


def append_line(path: str | Path, text: str) -> bool:
    """往人看的日志追加一行（自动补换行）。失败返回 False，不抛异常。"""
    p = Path(path)
    data = (text.rstrip("\n") + "\n").replace("\n", "\r\n").encode("utf-8")
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        _append_bytes(p, data)
        return True
    except OSError:
        return False


def stamp(text: str) -> str:
    return f"[{datetime.now():%H:%M:%S}] {text}"


def rotate_if_large(path: Path, limit: int = 5_000_000) -> None:
    """文件超过 limit 时改名为 .1（覆盖旧的 .1）。在没有进程写它的时候调用；失败（被占用）就算了。"""
    try:
        if path.exists() and path.stat().st_size > limit:
            os.replace(path, path.with_name(path.name + ".1"))
    except OSError:
        pass
