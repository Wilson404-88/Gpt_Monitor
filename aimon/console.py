"""控制台输出。"""
from __future__ import annotations

import sys


def safe_print(text: str) -> None:
    """打印一行并立即刷新。

    输出被重定向到文件或管道时，Python 按系统 ANSI 代码页编码（英文 Windows 是 cp1252，写不了中文）。
    这时把无法编码的字符替换成 ?，而不是抛 UnicodeEncodeError 打断调用方（例如恢复系统代理的流程）。
    """
    try:
        print(text, flush=True)
    except UnicodeEncodeError:
        enc = getattr(sys.stdout, "encoding", None) or "ascii"
        print(text.encode(enc, "replace").decode(enc), flush=True)
