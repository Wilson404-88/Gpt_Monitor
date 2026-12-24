"""托盘程序的界面。全部在 tkinter 主线程里创建和操作。"""
from __future__ import annotations

import os
from pathlib import Path

from . import theme
from .cert import CertGuideWindow
from .widgets import raise_window
from .window import MainWindow

__all__ = ["CertGuideWindow", "MainWindow", "open_path", "raise_window", "theme"]


def open_path(p: str | Path) -> None:
    Path(p).mkdir(parents=True, exist_ok=True)
    os.startfile(str(p))  # noqa: S606
