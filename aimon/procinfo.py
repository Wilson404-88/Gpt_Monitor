"""根据本机 TCP 连接的端口查出发起请求的进程（浏览器、CLI、桌面应用）。仅 Windows，查不到时返回 None。"""
from __future__ import annotations

import ctypes
import re
import socket
import sys
from ctypes import wintypes

AF_INET, AF_INET6 = 2, 23
TCP_TABLE_OWNER_PID_ALL = 5
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

VSCODE_CODEX = "VS Code 扩展 codex.exe"
# 例如 C:\Users\x\.vscode\extensions\openai.chatgpt-26.1218.51550-win32-x64\bin\windows-x86_64\codex.exe
_VSCODE_CODEX_PATH = re.compile(r"\\extensions\\openai\.chatgpt-[^\\]+\\.*\\codex\.exe$", re.I)


class _ROW4(ctypes.Structure):
    _fields_ = [
        ("state", wintypes.DWORD), ("local_addr", wintypes.DWORD), ("local_port", wintypes.DWORD),
        ("remote_addr", wintypes.DWORD), ("remote_port", wintypes.DWORD), ("pid", wintypes.DWORD),
    ]


class _ROW6(ctypes.Structure):
    _fields_ = [
        ("local_addr", ctypes.c_ubyte * 16), ("local_scope", wintypes.DWORD), ("local_port", wintypes.DWORD),
        ("remote_addr", ctypes.c_ubyte * 16), ("remote_scope", wintypes.DWORD), ("remote_port", wintypes.DWORD),
        ("state", wintypes.DWORD), ("pid", wintypes.DWORD),
    ]


def _port(v: int) -> int:
    return socket.ntohs(v & 0xFFFF)


def _rows(family: int, row_type):
    iphlpapi = ctypes.windll.iphlpapi
    size = wintypes.DWORD(0)
    iphlpapi.GetExtendedTcpTable(None, ctypes.byref(size), False, family, TCP_TABLE_OWNER_PID_ALL, 0)
    for _ in range(3):
        buf = ctypes.create_string_buffer(size.value + 4096)
        size = wintypes.DWORD(len(buf))
        ret = iphlpapi.GetExtendedTcpTable(buf, ctypes.byref(size), False, family, TCP_TABLE_OWNER_PID_ALL, 0)
        if ret == 0:
            count = wintypes.DWORD.from_buffer(buf).value
            arr = (row_type * count).from_buffer(buf, ctypes.sizeof(wintypes.DWORD))
            return list(arr)
    return []


def pid_for_client(client_port: int, server_port: int) -> int | None:
    """找出「本地端口=client_port、连向 server_port」的那条连接所属进程。"""
    if sys.platform != "win32":
        return None
    try:
        for family, row_type in ((AF_INET, _ROW4), (AF_INET6, _ROW6)):
            for r in _rows(family, row_type):
                if _port(r.local_port) == client_port and _port(r.remote_port) == server_port:
                    return int(r.pid)
    except OSError:
        return None
    return None


MIB_TCP_STATE_LISTEN = 2


def listening_pid(port: int) -> int | None:
    """正在监听该端口的进程。"""
    if sys.platform != "win32":
        return None
    try:
        for family, row_type in ((AF_INET, _ROW4), (AF_INET6, _ROW6)):
            for r in _rows(family, row_type):
                if r.state == MIB_TCP_STATE_LISTEN and _port(r.local_port) == port:
                    return int(r.pid)
    except OSError:
        return None
    return None


def client_name(pid: int) -> str | None:
    """进程的 exe 名；VS Code 的 Codex 扩展自带的 codex.exe 单独标明，和命令行、桌面端的区分开。"""
    p = process_path(pid)
    if not p:
        return None
    return VSCODE_CODEX if _VSCODE_CODEX_PATH.search(p) else p.rsplit("\\", 1)[-1]


def process_path(pid: int) -> str | None:
    if sys.platform != "win32":
        return None
    k32 = ctypes.windll.kernel32
    h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return None
    try:
        buf = ctypes.create_unicode_buffer(1024)
        n = wintypes.DWORD(len(buf))
        if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)):
            return buf.value
        return None
    finally:
        k32.CloseHandle(h)


def describe_client(peer: tuple | None, listen_port: int) -> str | None:
    """返回形如 "chrome.exe(1234)" 的来源描述；非本机连接返回对端地址。"""
    if not peer:
        return None
    host, port = peer[0], peer[1]
    if host not in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
        return f"{host}:{port}"
    pid = pid_for_client(port, listen_port)
    if pid is None:
        return None
    return f"{client_name(pid) or '?'}({pid})"


# ------------------------------------------------------------------ 找出某个时间之后启动的进程

class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD),
        ("szExeFile", ctypes.c_wchar * 260),
    ]


def _start_time(pid: int) -> float | None:
    """进程创建时间（Unix 秒）；没有权限或进程已退出时返回 None。"""
    k32 = ctypes.windll.kernel32
    h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return None
    try:
        t = [wintypes.FILETIME() for _ in range(4)]
        if not k32.GetProcessTimes(h, *(ctypes.byref(x) for x in t)):
            return None
        ticks = (t[0].dwHighDateTime << 32) | t[0].dwLowDateTime
        return ticks / 1e7 - 11644473600       # 1601-01-01 起的 100ns 计数 -> Unix 时间
    finally:
        k32.CloseHandle(h)


def _snapshot() -> dict[int, tuple[str, int]]:
    """当前所有进程：pid -> (exe 名, 父进程 pid)。"""
    if sys.platform != "win32":
        return {}
    k32 = ctypes.windll.kernel32
    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    snap = k32.CreateToolhelp32Snapshot(0x2, 0)          # TH32CS_SNAPPROCESS
    if not snap or snap == wintypes.HANDLE(-1).value:
        return {}
    procs: dict[int, tuple[str, int]] = {}
    try:
        e = _PROCESSENTRY32W()
        e.dwSize = ctypes.sizeof(e)
        ok = k32.Process32FirstW(snap, ctypes.byref(e))
        while ok:
            procs[e.th32ProcessID] = (e.szExeFile, e.th32ParentProcessID)
            ok = k32.Process32NextW(snap, ctypes.byref(e))
    finally:
        k32.CloseHandle(snap)
    return procs


def _root_start(pid: int, procs: dict[int, tuple[str, int]]) -> float | None:
    """沿父进程往上找到同名的最上层进程，返回它的启动时间。子进程的环境变量是从它继承的：
    例如 VS Code 运行中随时会新开 Code.exe 辅助进程，它们带的仍是 VS Code 启动时的环境变量。"""
    start = _start_time(pid)
    while start is not None:
        name, parent = procs[pid]
        if parent not in procs or procs[parent][0].lower() != name.lower():
            break
        up = _start_time(parent)
        if up is None or up > start:        # 父进程已退出、编号被别的进程重新使用
            break
        pid, start = parent, up
    return start


def started_after(names: tuple[str, ...], since: float) -> list[str]:
    """名字在 names 里（不区分大小写）、且在 since（Unix 秒）之后启动的程序名，去重并保持 names 的顺序。
    VS Code 的 Codex 扩展用 VSCODE_CODEX 表示，不算在 codex.exe 里。"""
    want = {n.lower() for n in names}
    procs = _snapshot()
    found: set[str] = set()
    for pid, (exe, _) in procs.items():
        name = ((client_name(pid) or exe) if exe.lower() == "codex.exe" else exe).lower()
        if name in want and name not in found:
            st = _root_start(pid, procs)
            if st is not None and st >= since:
                found.add(name)
    return [n for n in names if n.lower() in found]


def vscode_codex_starts() -> list[float]:
    """正在运行的 VS Code Codex 扩展（它自带的 codex.exe）的启动时间。"""
    pids = [pid for pid, (exe, _) in _snapshot().items() if exe.lower() == "codex.exe" and client_name(pid) == VSCODE_CODEX]
    return [t for t in map(_start_time, pids) if t is not None]
