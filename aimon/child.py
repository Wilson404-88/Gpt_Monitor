"""以 mitmdump 方式运行（打包后的 exe 带 --mitmdump 参数启动时走这里）。

只导入 mitmproxy，不导入 tkinter / pystray / PIL：子进程常驻，界面库只会白占内存。
"""
from __future__ import annotations

import os
import sys


def run_mitmdump(args: list[str]) -> int:
    if sys.stdout is None:          # 无控制台且没有重定向输出时，mitmproxy 写日志会出错
        sys.stdout = sys.stderr = open(os.devnull, "w", encoding="utf-8")
    from mitmproxy.tools.main import mitmdump
    return mitmdump(args) or 0
