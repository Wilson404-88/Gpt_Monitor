"""读写 Windows 系统代理（WinINet 每连接选项，与「设置 → 网络 → 代理」以及 Clash 等工具改的是同一处）。"""
from __future__ import annotations

import ctypes
import socket
import sys
import time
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


_LOOPBACK = ("127.0.0.1", "localhost", "::1", "[::1]")


def server_points_to(server: str, host: str, port: int) -> bool:
    """ProxyServer 字符串里是否有一项指向 host:port（不看「使用代理服务器」开关）。"""
    targets = {f"{host}:{port}".lower()}
    if host in _LOOPBACK:
        targets |= {f"{h}:{port}" for h in _LOOPBACK}
    for v in _entries(server).values():
        if v.lower().split("://", 1)[-1].rstrip("/") in targets:
            return True
    return False


def points_to(s: ProxySettings, host: str, port: int) -> bool:
    return s.proxy_enabled and server_points_to(s.server, host, port)


def split_hostport(url: str) -> tuple[str, int] | None:
    hp = url.split("://", 1)[-1].split("@")[-1].split("/", 1)[0]
    host, _, port = hp.rpartition(":")
    try:
        return host.strip("[]"), int(port)
    except ValueError:
        return None


def normalize_upstream(url: str) -> str:
    """localhost 改成 127.0.0.1：Clash 等通常只监听 IPv4，连 localhost 会先试 ::1，被拒后约 2 秒才回退，每个连接都慢 2 秒。"""
    scheme, sep, rest = url.partition("://")
    if not sep:
        scheme, rest = "http", url
    if rest.lower().startswith("localhost:"):
        rest = "127.0.0.1:" + rest[len("localhost:"):]
    return f"{scheme}://{rest}"


def is_loopback(url: str) -> bool:
    hp = split_hostport(url)
    return bool(hp) and (hp[0].lower() in _LOOPBACK or hp[0].startswith("127."))


def proxy_addresses(server: str) -> list[str]:
    return [v.split("://", 1)[-1] for v in _entries(server).values()]


def tcp_reachable(host: str, port: int, timeout: float = 2.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def dead_local_proxy(s: ProxySettings) -> str | None:
    """系统代理开着、全部指向本机端口、且这些端口都没有程序监听（例如 Clash 已被强制结束）时，返回该地址。"""
    if not s.proxy_enabled or not s.server:
        return None
    addrs = proxy_addresses(s.server)
    hps = [split_hostport(a) for a in addrs]
    if not addrs or not all(hp and (hp[0].lower() in _LOOPBACK or hp[0].startswith("127.")) for hp in hps):
        return None
    if any(tcp_reachable("127.0.0.1" if hp[0].lower() in ("localhost",) else hp[0], hp[1], 1.0) for hp in hps):
        return None
    return addrs[0]


# ---------------------------------------------------------------- PAC：用 Windows 自带的 WinHTTP 执行 PAC 脚本

class _AUTOPROXY_OPTIONS(ctypes.Structure):
    _fields_ = [("dwFlags", wintypes.DWORD), ("dwAutoDetectFlags", wintypes.DWORD),
                ("lpszAutoConfigUrl", wintypes.LPCWSTR), ("lpvReserved", ctypes.c_void_p),
                ("dwReserved", wintypes.DWORD), ("fAutoLogonIfChallenged", wintypes.BOOL)]


class _PROXY_INFO(ctypes.Structure):
    _fields_ = [("dwAccessType", wintypes.DWORD), ("lpszProxy", ctypes.c_void_p), ("lpszProxyBypass", ctypes.c_void_p)]


PAC_PROBE_URL = "https://api.openai.com/"
_pac_cache: dict[str, tuple[float, str | None, str | None]] = {}


def pac_proxy_for(pac_url: str, target: str = PAC_PROBE_URL) -> tuple[str | None, str | None]:
    """按 PAC 脚本求 target 应走的代理。返回 (host:port 或 None 表示直连, 错误说明)。结果缓存 30 秒。"""
    hit = _pac_cache.get(pac_url)
    if hit and time.monotonic() - hit[0] < 30:
        return hit[1], hit[2]
    proxy, err = _winhttp_pac(pac_url, target)
    if err:
        proxy, err = _pac_literal(pac_url) or (proxy, err)
    _pac_cache[pac_url] = (time.monotonic(), proxy, err)
    return proxy, err


def _pac_literal(pac_url: str) -> tuple[str | None, None] | None:
    """WinHTTP 拒绝执行时（例如服务器没给 PAC 的 Content-Type，错误 12166）的兜底：直接下载脚本，
    脚本里只出现一个「PROXY 地址:端口」时（Clash Verge 等生成的 PAC 都是这样）就用它；只有 DIRECT 时按直连。"""
    import re
    import urllib.request
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(pac_url, timeout=3) as r:
            text = r.read(256 * 1024).decode("utf-8", "replace")
    except (OSError, ValueError):
        return None
    if "FindProxyForURL" not in text:
        return None
    found = set(re.findall(r"\bPROXY\s+([\w.\-]+:\d+)", text))
    if len(found) == 1:
        return found.pop(), None
    if not found and "DIRECT" in text and "SOCKS" not in text.upper():
        return None, None
    return None


def _winhttp_pac(pac_url: str, target: str) -> tuple[str | None, str | None]:
    if sys.platform != "win32":
        return None, "非 Windows"
    w = ctypes.WinDLL("winhttp", use_last_error=True)
    w.WinHttpOpen.restype = ctypes.c_void_p
    w.WinHttpOpen.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD]
    w.WinHttpGetProxyForUrl.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR, ctypes.POINTER(_AUTOPROXY_OPTIONS),
                                        ctypes.POINTER(_PROXY_INFO)]
    w.WinHttpSetTimeouts.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int]
    w.WinHttpCloseHandle.argtypes = [ctypes.c_void_p]
    h = w.WinHttpOpen("AIMonitor", 1, None, None, 0)        # WINHTTP_ACCESS_TYPE_NO_PROXY
    if not h:
        return None, f"WinHttpOpen 失败（{ctypes.get_last_error()}）"
    try:
        w.WinHttpSetTimeouts(h, 3000, 3000, 3000, 3000)
        opts = _AUTOPROXY_OPTIONS(0x2, 0, pac_url, None, 0, True)   # WINHTTP_AUTOPROXY_CONFIG_URL
        info = _PROXY_INFO()
        if not w.WinHttpGetProxyForUrl(h, target, ctypes.byref(opts), ctypes.byref(info)):
            return None, f"PAC 脚本读取或执行失败（错误 {ctypes.get_last_error()}）"
        proxy = ctypes.wstring_at(info.lpszProxy) if info.lpszProxy else ""
        for p in (info.lpszProxy, info.lpszProxyBypass):
            if p:
                ctypes.windll.kernel32.GlobalFree(ctypes.c_void_p(p))
        if info.dwAccessType != 3 or not proxy:                 # WINHTTP_ACCESS_TYPE_NAMED_PROXY
            return None, None
        # WinHTTP 把 PAC 的 "PROXY a; SOCKS5 b" 转成 "a;socks=b"；只取 HTTP 代理
        for item in proxy.replace(" ", ";").split(";"):
            scheme, _, addr = item.rpartition("=")
            if item and scheme.lower() in ("", "http", "https"):
                return addr, None
        return None, f"PAC 只给出了 SOCKS 代理（{proxy}），mitmproxy 的上游只支持 HTTP 代理"
    finally:
        w.WinHttpCloseHandle(h)


def upstream_from_settings(s: ProxySettings) -> tuple[str | None, str | None]:
    """从系统代理设置推出上游代理 URL。返回 (url, 警告)。

    与 Windows 的优先级一致：开了 PAC 时先按 PAC 求 OpenAI 应走的代理（Clash Verge 的 PAC 模式等），
    PAC 读取失败才看手动设置的代理服务器。
    """
    if s.pac_enabled:
        proxy, err = pac_proxy_for(s.autoconfig)
        if not err:
            return (normalize_upstream(proxy) if proxy else None), None
        if not (s.proxy_enabled and s.server):
            return None, f"系统代理使用 PAC 脚本（{s.autoconfig}），但{err}，上游按直连处理"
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
            return normalize_upstream(v), None
    if "socks" in e:
        return None, f"系统代理只有 SOCKS（{e['socks']}），mitmproxy 的上游只支持 HTTP 代理，上游按直连处理"
    return None, None
