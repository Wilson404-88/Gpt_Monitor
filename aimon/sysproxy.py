"""读写 Windows 系统代理（WinINet 每连接选项，与「设置 → 网络 → 代理」以及 Clash 等工具改的是同一处）。"""
from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes
from dataclasses import asdict, dataclass

INTERNET_OPTION_REFRESH = 37
INTERNET_OPTION_SETTINGS_CHANGED = 39
INTERNET_OPTION_PER_CONNECTION_OPTION = 75

PER_CONN_FLAGS = 1
PER_CONN_PROXY_SERVER = 2
PER_CONN_PROXY_BYPASS = 3
PER_CONN_AUTOCONFIG_URL = 4

PROXY_TYPE_DIRECT = 0x1
PROXY_TYPE_PROXY = 0x2
PROXY_TYPE_AUTO_PROXY_URL = 0x4
PROXY_TYPE_AUTO_DETECT = 0x8

DEFAULT_BYPASS = "localhost;127.*;10.*;172.16.*;192.168.*;<local>"


class _FILETIME(ctypes.Structure):
    _fields_ = [("lo", wintypes.DWORD), ("hi", wintypes.DWORD)]


class _VALUE(ctypes.Union):
    _fields_ = [("dw", wintypes.DWORD), ("psz", ctypes.c_void_p), ("ft", _FILETIME)]


class _OPTION(ctypes.Structure):
    _fields_ = [("option", wintypes.DWORD), ("value", _VALUE)]


class _OPTION_LIST(ctypes.Structure):
    _fields_ = [
        ("size", wintypes.DWORD), ("connection", wintypes.LPWSTR), ("count", wintypes.DWORD),
        ("error", wintypes.DWORD), ("options", ctypes.POINTER(_OPTION)),
    ]


@dataclass
class ProxySettings:
    flags: int = PROXY_TYPE_DIRECT
    server: str = ""
    bypass: str = ""
    autoconfig: str = ""

    @property
    def proxy_enabled(self) -> bool:
        return bool(self.flags & PROXY_TYPE_PROXY)

    @property
    def pac_enabled(self) -> bool:
        return bool(self.flags & PROXY_TYPE_AUTO_PROXY_URL) and bool(self.autoconfig)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "ProxySettings":
        return cls(int(d.get("flags", 1)), d.get("server", ""), d.get("bypass", ""), d.get("autoconfig", ""))


def _wininet():
    w = ctypes.windll.wininet
    w.InternetQueryOptionW.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD)]
    w.InternetSetOptionW.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
    return w


def read() -> ProxySettings:
    if sys.platform != "win32":
        return ProxySettings()
    opts = (_OPTION * 4)()
    for i, o in enumerate((PER_CONN_FLAGS, PER_CONN_PROXY_SERVER, PER_CONN_PROXY_BYPASS, PER_CONN_AUTOCONFIG_URL)):
        opts[i].option = o
    lst = _OPTION_LIST(ctypes.sizeof(_OPTION_LIST), None, 4, 0, opts)
    size = wintypes.DWORD(ctypes.sizeof(lst))
    if not _wininet().InternetQueryOptionW(None, INTERNET_OPTION_PER_CONNECTION_OPTION, ctypes.byref(lst), ctypes.byref(size)):
        raise OSError(ctypes.get_last_error(), "InternetQueryOptionW 失败")
    strs = []
    for i in (1, 2, 3):
        p = opts[i].value.psz
        strs.append(ctypes.wstring_at(p) if p else "")
        if p:
            ctypes.windll.kernel32.GlobalFree(ctypes.c_void_p(p))
    return ProxySettings(int(opts[0].value.dw), *strs)


def write(s: ProxySettings) -> None:
    if sys.platform != "win32":
        return
    bufs = [ctypes.create_unicode_buffer(x) for x in (s.server, s.bypass, s.autoconfig)]
    opts = (_OPTION * 4)()
    opts[0].option, opts[0].value.dw = PER_CONN_FLAGS, s.flags
    for i, (o, b) in enumerate(zip((PER_CONN_PROXY_SERVER, PER_CONN_PROXY_BYPASS, PER_CONN_AUTOCONFIG_URL), bufs), 1):
        opts[i].option = o
        opts[i].value.psz = ctypes.cast(b, ctypes.c_void_p).value
    lst = _OPTION_LIST(ctypes.sizeof(_OPTION_LIST), None, 4, 0, opts)
    w = _wininet()
    if not w.InternetSetOptionW(None, INTERNET_OPTION_PER_CONNECTION_OPTION, ctypes.byref(lst), ctypes.sizeof(lst)):
        raise OSError(ctypes.get_last_error(), "InternetSetOptionW 失败")
    w.InternetSetOptionW(None, INTERNET_OPTION_SETTINGS_CHANGED, None, 0)
    w.InternetSetOptionW(None, INTERNET_OPTION_REFRESH, None, 0)


def monitor_settings(host: str, port: int, keep_from: ProxySettings) -> ProxySettings:
    """把系统代理指向本工具，保留用户原有的「不走代理的地址」列表。"""
    return ProxySettings(PROXY_TYPE_DIRECT | PROXY_TYPE_PROXY, f"{host}:{port}", keep_from.bypass or DEFAULT_BYPASS, "")


def _entries(server: str) -> dict[str, str]:
    """把 ProxyServer 拆成 {协议: 地址}；不带协议前缀的写法记为 "*"。"""
    out: dict[str, str] = {}
    for part in server.replace(" ", "").split(";"):
        if not part:
            continue
        if "=" in part:
            k, v = part.split("=", 1)
            out[k.lower()] = v
        else:
            out["*"] = part
    return out


def points_to(s: ProxySettings, host: str, port: int) -> bool:
    if not s.proxy_enabled:
        return False
    targets = {f"{host}:{port}".lower()}
    if host in ("127.0.0.1", "localhost"):
        targets |= {f"127.0.0.1:{port}", f"localhost:{port}"}
    for v in _entries(s.server).values():
        v = v.lower().split("://", 1)[-1].rstrip("/")
        if v in targets:
            return True
    return False


def upstream_from_settings(s: ProxySettings) -> tuple[str | None, str | None]:
    """从系统代理设置推出上游代理 URL。返回 (url, 警告)。"""
    if s.pac_enabled and not s.proxy_enabled:
        return None, f"系统代理使用 PAC 脚本（{s.autoconfig}），本工具不解析 PAC，上游按直连处理"
    if not s.proxy_enabled or not s.server:
        return None, None
    e = _entries(s.server)
    for key in ("https", "http", "*"):
        if key in e:
            v = e[key]
            if "://" not in v:
                v = "http://" + v
            if v.lower().startswith(("socks", "socks5://", "socks4://")):
                return None, f"系统代理是 SOCKS（{v}），mitmproxy 的上游只支持 HTTP 代理，上游按直连处理"
            return v, None
    if "socks" in e:
        return None, f"系统代理只有 SOCKS（{e['socks']}），mitmproxy 的上游只支持 HTTP 代理，上游按直连处理"
    return None, None
