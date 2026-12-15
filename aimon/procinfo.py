"""根据本机 TCP 连接的端口查出发起请求的进程（浏览器、CLI、桌面应用）。仅 Windows，查不到时返回 None。"""
from __future__ import annotations

import ctypes
import socket
import sys
from ctypes import wintypes

AF_INET, AF_INET6 = 2, 23
TCP_TABLE_OWNER_PID_ALL = 5
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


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


def process_name(pid: int) -> str | None:
    p = process_path(pid)
    return p.rsplit("\\", 1)[-1] if p else None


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
    return f"{process_name(pid) or '?'}({pid})"
