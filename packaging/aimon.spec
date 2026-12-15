# PyInstaller 配置：把托盘程序打包成 dist\AIMonitor\AIMonitor.exe（文件夹形式，启动快）。
# 用法：在项目根目录运行 build.ps1，或  .venv\Scripts\python.exe -m PyInstaller packaging\aimon.spec
from pathlib import Path

from PyInstaller.utils.hooks import collect_all, collect_submodules

ROOT = Path(SPECPATH).parent  # noqa: F821  (SPECPATH 由 PyInstaller 注入)

datas = [
    (str(ROOT / "assets" / "aimon.ico"), "assets"),
    (str(ROOT / "monitor_addon.py"), "."),      # mitmdump -s 加载的脚本，必须是磁盘上的文件
]
binaries = []
# aimon.addon 只被 monitor_addon.py 动态导入，分析不到，要显式收集
hiddenimports = collect_submodules("aimon")
for pkg in ("mitmproxy", "mitmproxy_rs", "mitmproxy_windows"):
    d, b, h = collect_all(pkg)
    datas += d
    binaries += b
    hiddenimports += h

a = Analysis(  # noqa: F821
    [str(ROOT / "tray_app.py")],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    excludes=["pytest"],
    noarchive=False,
)
pyz = PYZ(a.pure)  # noqa: F821
exe = EXE(  # noqa: F821
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="AIMonitor",
    console=False,
    icon=str(ROOT / "assets" / "aimon.ico"),
    upx=False,
)
coll = COLLECT(exe, a.binaries, a.datas, name="AIMonitor", upx=False)  # noqa: F821
