"""Windows 通知：右下角 Toast（经 PowerShell 调用系统 API，无需额外依赖），可选弹窗。"""
from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import threading
import time

_TOAST_PS = r"""
$ErrorActionPreference = 'Stop'
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null
$t = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02)
$n = $t.GetElementsByTagName('text')
$n.Item(0).AppendChild($t.CreateTextNode($env:AIMON_TITLE)) > $null
$n.Item(1).AppendChild($t.CreateTextNode($env:AIMON_BODY)) > $null
$toast = [Windows.UI.Notifications.ToastNotification]::new($t)
$app = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($app).Show($toast)
"""

CREATE_NO_WINDOW = 0x08000000


class Notifier:
    def __init__(self, toast: bool = True, popup: bool = False, dedupe_seconds: float = 60, sender=None):
        self.toast = toast
        self.popup = popup
        self.dedupe_seconds = dedupe_seconds
        self.sender = sender or globals()["toast"]   # 托盘程序传入自己的通知函数
        self._last: dict[str, float] = {}
        self._lock = threading.Lock()

    def notify(self, title: str, body: str, key: str | None = None) -> bool:
        """发送通知。同一个 key 在 dedupe_seconds 内只发一次；返回是否真正发出。"""
        now = time.monotonic()
        if key is not None:
            with self._lock:
                last = self._last.get(key)
                if last is not None and now - last < self.dedupe_seconds:
                    return False
                self._last[key] = now
        if sys.platform != "win32":
            return False
        if self.toast:
            self.sender(title, body)
        if self.popup:
            threading.Thread(target=_message_box, args=(title, body), daemon=True).start()
        return self.toast or self.popup


def toast(title: str, body: str) -> None:
    env = dict(os.environ, AIMON_TITLE=title, AIMON_BODY=body)
    try:
        subprocess.Popen(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", _TOAST_PS],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=CREATE_NO_WINDOW,
        )
    except OSError:
        pass


def _message_box(title: str, body: str) -> None:
    MB_ICONWARNING, MB_SYSTEMMODAL, MB_SETFOREGROUND = 0x30, 0x1000, 0x10000
    ctypes.windll.user32.MessageBoxW(None, body, title, MB_ICONWARNING | MB_SYSTEMMODAL | MB_SETFOREGROUND)
