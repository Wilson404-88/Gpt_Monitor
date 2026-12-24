"""打包版 AIMonitor.exe 的入口。

同一个 exe 有三种身份：托盘程序（默认）、mitmdump 子进程（--mitmdump）、卸载 / 登录时的清理（--cleanup / --restore）。
先看参数再导入：子进程不需要加载托盘界面用的 tkinter、pystray、PIL（约 20 MB 内存）。
"""
import sys

if len(sys.argv) > 1 and sys.argv[1] == "--mitmdump":
    from aimon.child import run_mitmdump
    sys.exit(run_mitmdump(sys.argv[2:]))

import tray_app  # noqa: E402

sys.exit(tray_app.main())
