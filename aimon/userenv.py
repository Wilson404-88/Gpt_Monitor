"""读写当前用户的环境变量（HKCU\\Environment），并通知系统刷新，使之后新开的终端生效。"""
from __future__ import annotations

import ctypes
import sys
import threading
from ctypes import wintypes

if sys.platform == "win32":
    import winreg

HWND_BROADCAST = 0xFFFF
WM_SETTINGCHANGE = 0x001A
SMTO_ABORTIFHUNG = 0x0002


def get(name: str) -> tuple[str, int] | None:
    """返回 (值, 注册表类型)；不存在返回 None。"""
    if sys.platform != "win32":
        return None
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as k:
            v, t = winreg.QueryValueEx(k, name)
            return str(v), int(t)
    except FileNotFoundError:
        return None


def set_values(values: dict[str, tuple[str, int] | None]) -> None:
    """值为 None 表示删除该变量。"""
    if sys.platform != "win32":
        return
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_SET_VALUE | winreg.KEY_QUERY_VALUE) as k:
        for name, val in values.items():
            if val is None:
                try:
                    winreg.DeleteValue(k, name)
                except FileNotFoundError:
                    pass
            else:
                winreg.SetValueEx(k, name, 0, int(val[1]), val[0])
    threading.Thread(target=broadcast, daemon=True).start()


def broadcast() -> None:
    result = wintypes.DWORD()
    ctypes.windll.user32.SendMessageTimeoutW(
        HWND_BROADCAST, WM_SETTINGCHANGE, 0, "Environment", SMTO_ABORTIFHUNG, 3000, ctypes.byref(result))
