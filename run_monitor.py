"""AI Monitor 控制台启动器（托盘版见 tray_app.py）。

    python run_monitor.py                 启动监控（按 config.json 接管系统代理 / 写 CLI 环境变量，退出时恢复）
    python run_monitor.py install-cert    把监控用的根证书装进当前用户的受信任根证书（首次使用前执行一次）
    python run_monitor.py uninstall-cert  删除该根证书
    python run_monitor.py restore-proxy   异常退出后手动恢复系统代理和环境变量
    python run_monitor.py env             打印让 CLI 走监控代理所需的环境变量
"""
from __future__ import annotations

import argparse
import ctypes
import signal
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from aimon import service as svc  # noqa: E402
from aimon.config import load_config  # noqa: E402
from aimon.console import safe_print  # noqa: E402

# 兼容旧的导入方式（测试用）
allow_host_regexes = svc.allow_host_regexes
filter_bypass = svc.filter_bypass


def log(msg: str) -> None:
    safe_print(f"[AI Monitor] {msg}")


_HANDLER_REF = None


def _install_ctrl_handlers(service: svc.MonitorService) -> None:
    """Ctrl+Break / 关闭控制台窗口 / 注销时也恢复系统设置。"""
    def on_break(*_):
        raise KeyboardInterrupt

    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, on_break)
    if sys.platform != "win32":
        return
    global _HANDLER_REF
    HANDLER = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_uint)

    def handler(event: int) -> int:
        if event in (2, 5, 6):          # CLOSE / LOGOFF / SHUTDOWN
            service.emergency_restore()
        return 0

    _HANDLER_REF = HANDLER(handler)
    ctypes.windll.kernel32.SetConsoleCtrlHandler(_HANDLER_REF, True)


def _enable_ansi() -> None:
    if sys.platform == "win32":
        k = ctypes.windll.kernel32
        h = k.GetStdHandle(-11)
        mode = ctypes.c_uint()
        if k.GetConsoleMode(h, ctypes.byref(mode)):
            k.SetConsoleMode(h, mode.value | 0x4)


def cmd_restore(cfg: dict) -> int:
    done = svc.restore_from_backup(Path(cfg["_config_path"]).parent / "state",
                                   (cfg["listen_host"], int(cfg["listen_port"])))
    for msg in done:
        log(msg)
    if not done:
        log("没有找到备份（state 目录），系统代理和环境变量未被本工具改动或已恢复")
    return 0


def cmd_env(cfg: dict) -> int:
    svc.ensure_ca(cfg["cert_dir"])
    safe_print("# PowerShell：")
    for k, v in svc.cli_env_values(cfg).items():
        safe_print(f'$env:{k}="{v}"')
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="AI 模型请求 / 回复一致性监控（控制台版）")
    ap.add_argument("command", nargs="?", default="run",
                    choices=["run", "install-cert", "uninstall-cert", "restore-proxy", "env", "diag"])
    ap.add_argument("--config", help="配置文件，默认 config.json")
    ap.add_argument("--port", type=int, help="覆盖 listen_port")
    ap.add_argument("--upstream", help="覆盖 upstream_proxy：auto / none / http://host:port")
    ap.add_argument("--no-system-proxy", action="store_true", help="不修改 Windows 系统代理")
    ap.add_argument("--mitm-arg", action="append", help="原样传给 mitmdump 的参数（可多次）")
    args = ap.parse_args()
    cfg = load_config(args.config)
    _enable_ansi()
    if args.command == "install-cert":
        log("Windows 会弹出安全警告确认安装根证书，请点「是」（装在当前用户名下，不需要管理员权限）")
        ok, msg = svc.install_ca(cfg["cert_dir"])
        log(msg)
        return 0 if ok else 1
    if args.command == "uninstall-cert":
        return svc.uninstall_ca(cfg["cert_dir"])
    if args.command == "restore-proxy":
        return cmd_restore(cfg)
    if args.command == "env":
        return cmd_env(cfg)
    if args.command == "diag":
        from aimon import diag
        log(f"诊断包已导出：{diag.export(cfg, Path.cwd())}（不包含对话内容和证书私钥）")
        return 0
    svc.ensure_ca(cfg["cert_dir"])
    if not svc.ca_installed(cfg["cert_dir"]):
        log("警告：根证书还没有安装，浏览器和 CLI 访问被监控的网站会报证书错误。安装方法（任选其一，均不需要管理员）：")
        log("  1) 运行：.venv\\Scripts\\python.exe run_monitor.py install-cert，在安全警告里点「是」")
        log(f"  2) 运行：{svc.install_command(cfg['cert_dir'])}")
        log(f"  3) 双击 {svc.ca_files(cfg['cert_dir'])[1]} → 安装证书 → 当前用户 → "
            "将所有的证书都放入下列存储 →「受信任的根证书颁发机构」→ 完成 → 是")
        log("  装好后完全退出并重新打开浏览器")
    overrides = {"listen_port": args.port, "upstream_proxy": args.upstream}
    if args.no_system_proxy:
        overrides["set_system_proxy"] = False
    service = svc.MonitorService(args.config, overrides=overrides, extra_args=args.mitm_arg)
    _install_ctrl_handlers(service)
    return service.run_forever()


if __name__ == "__main__":
    sys.exit(main())
