# PyInstaller 配置：把托盘程序打包成 dist\AIMonitor\AIMonitor.exe（文件夹形式，启动快）。
# 用法：在项目根目录运行 build.ps1，或  .venv\Scripts\python.exe -m PyInstaller packaging\aimon.spec
from pathlib import Path

from PyInstaller.utils.hooks import collect_all, collect_submodules

ROOT = Path(SPECPATH).parent  # noqa: F821  (SPECPATH 由 PyInstaller 注入)

# 用不到、只增加体积的部分（打包后用 tests\e2e_frozen_test.py 验证）：
#   mitmproxy 的网页版 / 终端版界面（只用 mitmdump）及其依赖（mitmproxy_windows、pydivert 会在启动时被导入，不能去）；
#   PIL 的 AVIF / WebP / 色彩管理（托盘只画 PNG / ICO 图标）；Tcl/Tk 的时区、多语言、示例资源
EXCLUDE_MODULES = [
    "pytest", "mitmproxy.tools.web", "mitmproxy.tools.console", "tornado", "urwid", "wcwidth",
    "PIL.AvifImagePlugin", "PIL._avif", "PIL.WebPImagePlugin", "PIL._webp", "PIL.ImageCms", "PIL._imagingcms",
]
_DROP = ("mitmproxy/tools/web", "mitmproxy/tools/console",
         "_tcl_data/tzdata", "_tcl_data/msgs", "_tk_data/msgs", "_tk_data/demos", "_tk_data/images",
         "PIL/_avif", "PIL/_webp", "PIL/_imagingcms")


def _keep(dest: str) -> bool:
    d = dest.replace("\\", "/")
    return not any(x in d for x in _DROP)


datas = [
    (str(ROOT / "assets" / "aimon.ico"), "assets"),
    (str(ROOT / "monitor_addon.py"), "."),      # mitmdump -s 加载的脚本，必须是磁盘上的文件
]
binaries = []
# aimon.addon 只被 monitor_addon.py 动态导入，分析不到，要显式收集
hiddenimports = collect_submodules("aimon") + ["tray_app"]
for pkg in ("mitmproxy", "mitmproxy_rs", "mitmproxy_windows"):
    d, b, h = collect_all(pkg)
    datas += [x for x in d if _keep(x[1] + "/" + Path(x[0]).name)]
    binaries += [x for x in b if _keep(x[1] + "/" + Path(x[0]).name)]
    hiddenimports += [m for m in h if not any(m == e or m.startswith(e + ".") for e in EXCLUDE_MODULES)]

a = Analysis(  # noqa: F821
    [str(ROOT / "packaging" / "entry.py")],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    excludes=EXCLUDE_MODULES,
    noarchive=False,
)
a.datas = [x for x in a.datas if _keep(x[0])]
a.binaries = [x for x in a.binaries if _keep(x[0])]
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
