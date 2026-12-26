"""连接自检：逐项检查「为什么没有记录 / 为什么上不了网」，给出结论和处理办法。界面和诊断包共用。"""
from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from . import codexenv, procinfo, sysproxy, userenv
from .records import StatsStore

OK, WARN, FAIL, INFO = "ok", "warn", "fail", "info"
PROBE_HOST, PROBE_PATH = "api.openai.com", "/v1/models"


@dataclass
class Check:
    level: str              # ok / warn / fail / info
    title: str
    detail: str
    fix: str = ""
    action: str = ""        # 界面上对应的按钮：cert / start / settings


def check_service(cfg: dict, status: dict) -> Check:
    addr = f"{cfg['listen_host']}:{cfg['listen_port']}"
    if not status.get("running"):
        return Check(FAIL, "监控服务", "没有在运行" + (f"：{status['last_error']}" if status.get("last_error") else ""),
                     "点「开始监控」；提示端口被占用时，在设置里换一个监听端口", "start")
    if not procinfo.listening_pid(int(cfg["listen_port"])):
        return Check(FAIL, "监控服务", f"服务显示运行中，但 {addr} 没有程序监听", "暂停后重新开始监控；反复出现请导出诊断包")
    return Check(OK, "监控服务", f"正在监听 {addr}")


def check_cert(cfg: dict) -> Check:
    from .service import ca_installed
    if ca_installed(cfg["cert_dir"]):
        return Check(OK, "根证书", "已安装到受信任的根证书颁发机构")
    return Check(FAIL, "根证书", "没有安装，浏览器访问被监控的网站会报证书错误",
                 "安装根证书，然后完全退出并重新打开浏览器", "cert")


def check_sysproxy(cfg: dict, status: dict) -> Check:
    if not cfg["set_system_proxy"]:
        return Check(INFO, "系统代理", "没有打开「检测浏览器 / 桌面应用」，浏览器的流量不经过本工具")
    s = sysproxy.read()
    if not status.get("running"):
        return Check(INFO, "系统代理", "监控没有运行，系统代理保持你原来的设置")
    if not sysproxy.points_to(s, cfg["listen_host"], int(cfg["listen_port"])):
        now = f"当前指向 {s.server}" if s.proxy_enabled else "当前没有启用代理"
        return Check(FAIL, "系统代理", f"没有指向本工具（{now}），浏览器的流量不经过监控",
                     "关闭代理软件里的「系统代理守卫」，再重新打开「检测浏览器 / 桌面应用」")
    from .service import filter_bypass
    kept = set(filter_bypass(s.bypass, cfg["intercept_hosts"]).split(";"))
    skipped = [x for x in s.bypass.split(";") if x.strip() and x not in kept]
    if skipped:
        return Check(WARN, "系统代理", f"已指向本工具，但「不使用代理的地址」里有监控域名：{'; '.join(skipped)}",
                     "在 Windows 的代理设置里删掉这些地址")
    return Check(OK, "系统代理", "已指向本工具，浏览器和桌面应用的流量会经过监控")


def check_upstream(status: dict) -> Check:
    if status.get("upstream_fallback"):
        return Check(WARN, "上游代理", f"{status['upstream_fallback']} 连不上，已临时改为直连", "重新打开代理软件，恢复后会自动切回")
    up = status.get("upstream")
    if not up:
        return Check(OK, "上游代理", "直连（没有使用上游代理）")
    hp = sysproxy.split_hostport(up)
    if hp and sysproxy.tcp_reachable(hp[0], hp[1], 2.0):
        return Check(OK, "上游代理", f"{up} 可以连接")
    return Check(FAIL, "上游代理", f"{up} 连不上，经过本工具的请求都会失败", "确认代理软件已启动，或在设置里修改上游代理", "settings")


def check_cli_env(cfg: dict) -> Check:
    port = int(cfg["listen_port"])
    v = userenv.get("HTTPS_PROXY")
    def points(url: str) -> bool:
        return sysproxy.server_points_to(url.split("://", 1)[-1], cfg["listen_host"], port)
    ours = bool(v) and points(v[0])
    codex = codexenv.current()          # Codex 的 .env（VS Code 的 Codex 扩展靠它）
    codex_ours = codex is not None and points(codex[0])
    if cfg["cli_env"]:
        if not ours or (codexenv.env_file() is not None and not codex_ours):
            return Check(FAIL, "命令行工具", f"开关已打开，但{'Codex 的 .env' if ours else '用户环境变量'}没有指向本工具",
                         "把「检测命令行工具」关掉再打开一次")
        if codex_ours and any(t < codex[1] for t in procinfo.vscode_codex_starts()):
            return Check(WARN, "命令行工具", "VS Code 的 Codex 扩展在开始监控之前就已启动，它的对话可能没有被检测", codexenv.RELOAD_HINT)
        return Check(OK, "命令行工具", "环境变量已写入，之后新开的终端、程序和重新加载的 VS Code 窗口会经过监控（已经开着的需要重开）")
    if ours or codex_ours:
        return Check(WARN, "命令行工具", f"开关是关着的，但{'用户环境变量' if ours else 'Codex 的 .env'}还指向本工具，"
                     f"新开的{'终端' if ours else ' Codex '}可能连不上网", "把「检测命令行工具」打开再关掉，会恢复原来的值")
    return Check(INFO, "命令行工具", "没有打开「检测命令行工具」：Codex 命令行、VS Code 的 Codex 扩展和 ChatGPT 桌面端里的 Codex 对话不会被检测")


def probe(cfg: dict, timeout: float = 15, host: str = PROBE_HOST, port: int = 443, path: str = PROBE_PATH,
          ) -> tuple[int, bytes, bool]:
    """经本工具访问 OpenAI 的一个只读接口（不带密钥，正常应返回 401）。返回 (状态码, 正文开头, 是否经过解密)。"""
    import http.client      # 只在自检时用到，不在托盘常驻时加载
    import ssl
    from .service import ca_files
    ctx = ssl.create_default_context(cafile=str(ca_files(cfg["cert_dir"])[2]))      # 常用根证书 + 本工具根证书
    conn = http.client.HTTPSConnection(cfg["listen_host"], int(cfg["listen_port"]), timeout=timeout, context=ctx)
    try:
        conn.set_tunnel(host, port)
        conn.connect()
        issuer = dict(x[0] for x in conn.sock.getpeercert().get("issuer", ()))
        conn.request("GET", path, headers={"User-Agent": "AIMonitor-selfcheck"})
        r = conn.getresponse()
        return r.status, r.read(4096), issuer.get("commonName", "").lower() == "mitmproxy"
    finally:
        conn.close()


def check_openai(cfg: dict, status: dict, run_probe: Callable[[dict], tuple[int, bytes, bool]] = probe) -> Check:
    import http.client
    import ssl
    title = "访问 OpenAI"
    if not status.get("running"):
        return Check(INFO, title, "监控没有运行，跳过")
    via = f"经上游代理 {status['upstream']} " if status.get("upstream") else "直连"
    node = "在代理软件里换一个能访问 OpenAI 的节点" if status.get("upstream") else "需要代理才能访问时，先打开代理软件的系统代理"
    try:
        code, body, decrypted = run_probe(cfg)
    except ssl.SSLCertVerificationError as e:
        return Check(FAIL, title, f"证书验证失败：{e.verify_message}", "导出诊断包排查")
    except (OSError, http.client.HTTPException) as e:
        return Check(FAIL, title, f"{via}连接 {PROBE_HOST} 失败（{type(e).__name__}: {e}）", node)
    try:
        err = json.loads(body).get("error") or {}
        reason = err.get("code") or err.get("type") or ""
    except (ValueError, AttributeError):
        reason = ""
    if code == 403 and "country" in str(reason):
        return Check(FAIL, title, f"{via}能连上，但当前出口所在地区不受 OpenAI 支持", node)
    if code >= 500:
        return Check(WARN, title, f"{via}能连上，但返回 HTTP {code}", "稍后再试；一直这样时换一个代理节点")
    if not decrypted:
        return Check(WARN, title, f"能访问（HTTP {code}），但这条连接没有被解密，不会产生记录",
                     f"确认监控域名里有 {PROBE_HOST}", "settings")
    return Check(OK, title, f"{via}可以访问，并且能解密检查（HTTP {code}，没带密钥时返回 401 是正常的）")


def check_records(cfg: dict) -> Check:
    store = StatsStore(cfg["log_dir"])
    store.refresh(1)
    n = store.day(date.today()).total
    if n:
        return Check(OK, "今天的记录", f"已有 {n} 条")
    return Check(INFO, "今天的记录", "还没有。在 ChatGPT 里发一条消息后应当出现一条",
                 "上面各项都正常却一直没有记录：检查浏览器是否装了 SwitchyOmega 之类的代理扩展（切到「系统代理」模式），"
                 "或 Firefox 是否设置了自己的代理；然后完全退出浏览器再打开")


def check_log_dir(cfg: dict) -> Check:
    d = Path(cfg["log_dir"])
    f = d / ".write_test"
    try:
        d.mkdir(parents=True, exist_ok=True)
        f.write_bytes(b"")
        f.unlink()
    except OSError as e:
        return Check(FAIL, "日志目录", f"{d} 不能写入：{e.strerror or e}", "检查磁盘空间和目录权限")
    return Check(OK, "日志目录", f"{d} 可以写入")


def run_all(cfg: dict, status: dict, network: bool = True) -> Iterator[Check]:
    """依次产出每一项的结果。某一项自己出错时记为「没能完成检查」，不影响其他项。"""
    items: list[tuple[str, Callable[[], Check]]] = [
        ("监控服务", lambda: check_service(cfg, status)),
        ("根证书", lambda: check_cert(cfg)),
        ("系统代理", lambda: check_sysproxy(cfg, status)),
        ("上游代理", lambda: check_upstream(status)),
        ("命令行工具", lambda: check_cli_env(cfg)),
        ("日志目录", lambda: check_log_dir(cfg)),
        ("今天的记录", lambda: check_records(cfg)),
    ]
    if network:
        items.append(("访问 OpenAI", lambda: check_openai(cfg, status)))
    for title, fn in items:
        try:
            yield fn()
        except Exception as e:  # noqa: BLE001
            yield Check(WARN, title, f"没能完成检查（{type(e).__name__}: {e}）")


_MARK = {OK: "[正常]", WARN: "[注意]", FAIL: "[异常]", INFO: "[说明]"}


def as_text(checks: Iterator[Check] | list[Check]) -> str:
    return "\n".join(f"{_MARK[c.level]} {c.title}：{c.detail}" + (f"\n        处理：{c.fix}" if c.fix else "") for c in checks) + "\n"
