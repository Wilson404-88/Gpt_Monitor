"""监控服务：管理 mitmdump 子进程、接管 / 跟随 / 恢复系统代理、写入 / 恢复 CLI 环境变量。

控制台启动器（run_monitor.py）和托盘程序（tray_app.py）共用这一个类。
"""
from __future__ import annotations

import ctypes
import fnmatch
import hashlib
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import threading
import time
from collections import deque
from ctypes import wintypes
from datetime import date, datetime
from pathlib import Path
from typing import Callable

from . import codexenv, procinfo, sysproxy, userenv
from . import debuglog, records
from .console import safe_print
from .config import APP_DIR, DEFAULT_CONFIG_PATH, FROZEN, load_config, update_config

CA_NAME = "mitmproxy"
BUNDLE_NAME = "ca-bundle-with-monitor.pem"
GUARD_LIMIT = 3            # 系统代理被改回同一设置达到这个次数，判定为有程序在守护系统代理
GUARD_WINDOW = 180         # 秒
CRASH_LIMIT = 3            # 5 分钟内 mitmdump 崩溃这么多次就停止
CREATE_NO_WINDOW = 0x08000000
REG_SZ = 1
RUNONCE_KEY = r"Software\Microsoft\Windows\CurrentVersion\RunOnce"
RUNONCE_NAME = "AIMonitorRestoreProxy"

CLI_ENV_NAMES = ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "NODE_USE_ENV_PROXY",
                 "NODE_EXTRA_CA_CERTS", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE")
# 子进程 mitmdump 的出口只按 --mode 走，去掉这些环境变量
_PROXY_ENV = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")
# 重启子进程才能生效的配置
_RESTART_KEYS = ("listen_host", "listen_port", "upstream_proxy", "upstream_auth", "intercept_hosts", "cert_dir")


# ------------------------------------------------------------------ 证书

def ca_files(cert_dir: str | Path) -> tuple[Path, Path, Path]:
    d = Path(cert_dir)
    return d / f"{CA_NAME}-ca-cert.pem", d / f"{CA_NAME}-ca-cert.cer", d / BUNDLE_NAME


def ensure_ca(cert_dir: str | Path) -> Path:
    """生成（或复用）根证书，并生成「常用根证书 + 监控根证书」的合并文件，供 Python / Rust CLI 使用。"""
    import certifi

    d = Path(cert_dir)
    d.mkdir(parents=True, exist_ok=True)
    pem, cer, bundle = ca_files(d)
    if not ((d / f"{CA_NAME}-ca.pem").exists() and pem.exists() and cer.exists()):
        # 只在第一次生成证书时加载 mitmproxy（托盘进程因此常驻多占约 6 MB）；之后由 mitmdump 子进程读取
        from mitmproxy.certs import CertStore
        CertStore.from_store(d, CA_NAME, 2048)
    data = Path(certifi.where()).read_text(encoding="utf-8") + "\n# AI Monitor\n" + pem.read_text(encoding="utf-8")
    if not bundle.exists() or bundle.read_text(encoding="utf-8") != data:
        bundle.write_text(data, encoding="utf-8")
    return pem


def ca_installed(cert_dir: str | Path) -> bool:
    """监控根证书是否已在 Windows 信任的根证书里（当前用户或本机）。"""
    pem, _, _ = ca_files(cert_dir)
    if sys.platform != "win32" or not pem.exists():
        return False
    try:
        # 注意：mitmproxy 生成的 .cer 文件内容也是 PEM 文本，系统证书库里存的是 DER，要先转换再比较
        der = ssl.PEM_cert_to_DER_cert(pem.read_text(encoding="ascii"))
        return any(c[0] == der for c in ssl.enum_certificates("ROOT"))
    except (OSError, ValueError):
        return False


def install_ca(cert_dir: str | Path) -> tuple[bool, str]:
    """安装到「当前用户 → 受信任的根证书颁发机构」，不需要管理员权限，Windows 会弹出安全警告要求确认。
    返回 (是否已安装, 说明)。"""
    ensure_ca(cert_dir)
    _, cer, _ = ca_files(cert_dir)
    r = subprocess.run(["certutil", "-user", "-addstore", "Root", str(cer)], capture_output=True,
                       creationflags=CREATE_NO_WINDOW)
    out = (r.stdout + r.stderr).decode("oem", errors="replace").strip()
    if ca_installed(cert_dir):
        return True, "根证书已安装"
    last = out.splitlines()[-1] if out else ""
    if r.returncode != 0 and ("取消" in out or "0x800704c7" in out.lower()):
        return False, "你在 Windows 安全警告里点了「否」，证书没有安装"
    return False, f"certutil 退出码 {r.returncode}：{last}" if last else f"certutil 退出码 {r.returncode}"


def install_command(cert_dir: str | Path) -> str:
    _, cer, _ = ca_files(cert_dir)
    return f'certutil -user -addstore Root "{cer}"'


def uninstall_ca(cert_dir: str | Path) -> int:
    """按指纹只删除本目录这张根证书（同名的其他 mitmproxy 证书，例如另一份安装的，不受影响）。"""
    pem, _, _ = ca_files(cert_dir)
    try:
        der = ssl.PEM_cert_to_DER_cert(pem.read_text(encoding="ascii"))
    except (OSError, ValueError):
        return 0            # 本目录没有证书，也就没有可删的
    return subprocess.call(["certutil", "-user", "-delstore", "Root", hashlib.sha1(der).hexdigest()],
                           creationflags=CREATE_NO_WINDOW)


def safe_restore_settings(s: sysproxy.ProxySettings) -> tuple[sysproxy.ProxySettings, str | None]:
    """要恢复的系统代理如果指向一个已经没有程序监听的本机端口（例如 Clash 已被强制结束），
    恢复后浏览器会断网：改为关闭「使用代理服务器」，地址和绕过列表保持原样。返回 (要写入的设置, 说明)。"""
    dead = sysproxy.dead_local_proxy(s)
    if dead is None:
        return s, None
    off = sysproxy.ProxySettings(s.flags & ~sysproxy.PROXY_TYPE_PROXY | sysproxy.PROXY_TYPE_DIRECT,
                                 s.server, s.bypass, s.autoconfig)
    return off, f"原来的系统代理 {dead} 已经没有程序在运行（代理软件可能已退出），为避免断网改为不使用代理"


def restore_from_backup(state_dir: str | Path, listen: tuple[str, int] | None = None) -> list[str]:
    """异常退出（或卸载、重启后）按 state 目录里的备份恢复系统代理和用户环境变量。返回做了哪些事。

    给出 listen 时，只有系统代理此刻仍指向本工具才恢复（已被用户或其他软件改掉的不动）。
    """
    state = Path(state_dir)
    done: list[str] = []
    f = state / "proxy_backup.json"
    if f.exists():
        try:
            backup = sysproxy.ProxySettings.from_dict(json.loads(f.read_text(encoding="utf-8")))
        except ValueError:
            backup = None
        cur = sysproxy.read()
        if backup is not None and (listen is None or sysproxy.points_to(cur, *listen)):
            s, note = safe_restore_settings(backup)
            sysproxy.write(s)
            done.append(note or "已按备份恢复系统代理")
        f.unlink()
    f = state / "env_backup.json"
    if f.exists():
        orig = json.loads(f.read_text(encoding="utf-8"))
        userenv.set_values({n: (tuple(orig[n]) if orig.get(n) else None) for n in CLI_ENV_NAMES})
        try:
            codexenv.clear()
        except OSError as e:        # 不能影响后面的恢复步骤（卸载时还要删除根证书等）
            done.append(f"没能清理 Codex 的 .env，请手动删除其中「AI Monitor」标记之间的内容：{e}")
        f.unlink()
        done.append("已按备份恢复用户环境变量")
    (state / "mitmdump_pid.json").unlink(missing_ok=True)
    return done


# ------------------------------------------------------------------ 域名规则

def _host_part(h: str) -> tuple[str, str | None]:
    h = h.strip().lower()
    if h.count(":") == 1:
        host, port = h.split(":")
        return host, port
    return h, None


def normalize_host_entry(text: str) -> str | None:
    """把用户粘贴的 "https://api.x.com/v1/" 之类整理成 "api.x.com"；带非默认端口则保留端口。"""
    t = text.strip().lower()
    if not t:
        return None
    scheme = ""
    if "://" in t:
        scheme, t = t.split("://", 1)
    t = t.split("/", 1)[0].split("?", 1)[0].split("@")[-1]
    host, port = _host_part(t)
    if (scheme == "https" and port == "443") or (scheme == "http" and port == "80"):
        port = None
    if not re.fullmatch(r"(\*\.)?[a-z0-9.\-]+|\*", host) or (port is not None and not port.isdigit()):
        return None
    return f"{host}:{port}" if port else host


def allow_host_regexes(hosts: list[str]) -> list[str] | None:
    """intercept_hosts → mitmproxy allow_hosts 正则（匹配 "host:port"）。含 "*" 时返回 None 表示全部解密。"""
    out = []
    for raw in hosts:
        host, port = _host_part(raw)
        if host == "*":
            return None
        port_rx = re.escape(port) if port else r"\d+"
        if host.startswith("*."):
            out.append(rf"(^|\.){re.escape(host[2:])}:{port_rx}$")
        else:
            out.append(rf"^{re.escape(host)}:{port_rx}$")
    return out


def filter_bypass(bypass: str, hosts: list[str]) -> str:
    """从「不走代理的地址」里去掉需要监控的域名，否则这些流量会绕开监控。"""
    keep = []
    for entry in [e for e in bypass.split(";") if e.strip()]:
        eh, _ = _host_part(entry)
        hit = False
        for raw in hosts:
            h, _ = _host_part(raw)
            if h == "*":
                continue
            bare = h[2:] if h.startswith("*.") else h
            if eh == bare or fnmatch.fnmatchcase(bare, eh) or fnmatch.fnmatchcase(eh, h):
                hit = True
                break
        if not hit:
            keep.append(entry)
    return ";".join(keep)


# 开着「检测命令行工具」期间启动的这些程序会一直带着指向本工具的环境变量，本工具停止后它们连不上网
STALE_ENV_PROCS = {"ChatGPT.exe": "ChatGPT 桌面端", "codex.exe": "Codex", "Code.exe": "VS Code",
                   procinfo.VSCODE_CODEX: "VS Code 的 Codex 扩展",
                   "WindowsTerminal.exe": "终端", "powershell.exe": "终端", "pwsh.exe": "终端", "cmd.exe": "终端"}


def cli_env_values(cfg: dict) -> dict[str, str]:
    pem, _, bundle = ca_files(cfg["cert_dir"])
    proxy = f"http://{cfg['listen_host']}:{cfg['listen_port']}"
    return {
        "HTTP_PROXY": proxy,
        "HTTPS_PROXY": proxy,
        "NO_PROXY": "localhost,127.0.0.1,::1",
        "NODE_USE_ENV_PROXY": "1",
        "NODE_EXTRA_CA_CERTS": str(pem),
        "SSL_CERT_FILE": str(bundle),
        "REQUESTS_CA_BUNDLE": str(bundle),
    }


# ------------------------------------------------------------------ Job 对象：父进程退出时 mitmdump 一起结束

class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [(n, ctypes.c_ulonglong) for n in ("r", "w", "o", "rb", "wb", "ob")]


class _BASIC_LIMIT(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD),
    ]


class _EXT_LIMIT(ctypes.Structure):
    _fields_ = [
        ("Basic", _BASIC_LIMIT), ("Io", _IO_COUNTERS), ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def _kill_on_close_job():
    if sys.platform != "win32":
        return None
    k = ctypes.windll.kernel32
    k.CreateJobObjectW.restype = ctypes.c_void_p
    k.SetInformationJobObject.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    k.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    job = k.CreateJobObjectW(None, None)
    if not job:
        return None
    info = _EXT_LIMIT()
    info.Basic.LimitFlags = 0x2000          # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    k.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info))
    return job


# ------------------------------------------------------------------ 服务

class MonitorService:
    def __init__(
        self,
        config_path: str | Path | None = None,
        *,
        overrides: dict | None = None,
        extra_args: list[str] | None = None,
        embedded: bool = False,
        on_change: Callable[[], None] | None = None,
        on_warning: Callable[[str], None] | None = None,
    ):
        self.config_path = Path(config_path) if config_path else DEFAULT_CONFIG_PATH
        self.overrides = overrides or {}
        self.extra_args = extra_args or []
        self.embedded = embedded            # 托盘模式：子进程无窗口，输出写 logs\monitor.log，通知由托盘发
        self.on_change = on_change or (lambda: None)
        self.on_warning = on_warning or (lambda m: None)
        self.cfg = self._load()
        self.state_dir = self.config_path.resolve().parent / "state"
        self.proxy_backup = self.state_dir / "proxy_backup.json"
        self.env_backup = self.state_dir / "env_backup.json"
        self.pid_file = self.state_dir / "mitmdump_pid.json"
        self.lock = threading.RLock()
        self.messages: deque[str] = deque(maxlen=200)

        self.running = False
        self.sysproxy_active = False
        self.cli_env_active = False
        self._cli_env_since: float | None = None    # 本次打开「检测命令行工具」的时间
        self.child: subprocess.Popen | None = None
        self.upstream: str | None = None
        self.user_proxy: sysproxy.ProxySettings | None = None
        self.gave_up = False
        self.last_error: str | None = None
        self._guard_hits: deque[float] = deque()
        self._last_rewrite: dict | None = None
        self._crash_times: deque[float] = deque()
        self._job = None
        self._child_log = None
        self._stop_evt = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_seen: sysproxy.ProxySettings | None = None   # 上次看到的「非本工具」系统代理设置
        self._upstream_down = False
        self._fallback_from: str | None = None   # 上游（本机 Clash 等）连不上而临时改直连时，原来的上游
        self._ticks = 0
        self._purged_on: date | None = None
        # 托盘程序设置：异常断电等来不及恢复时，下次登录由 Windows 执行这条命令恢复系统代理（RunOnce）
        self.restore_cmd: str | None = None

    # ---- 配置

    def _load(self) -> dict:
        cfg = load_config(self.config_path)
        cfg.update({k: v for k, v in self.overrides.items() if v is not None})
        return cfg

    @property
    def host(self) -> str:
        return self.cfg["listen_host"]

    @property
    def port(self) -> int:
        return int(self.cfg["listen_port"])

    @property
    def monitor_log(self) -> Path:
        return Path(self.cfg["log_dir"]) / "monitor.log"

    @property
    def dbg(self):
        """service.log：系统代理读写、上游判断、子进程启动与退出等决策过程。配置不可用时返回不写任何东西的日志器。"""
        cfg = getattr(self, "cfg", None) or {}
        if "log_dir" not in cfg:
            return debuglog.null()
        return debuglog.get("service", cfg["log_dir"], bool(cfg.get("debug_log", True)))

    def log(self, msg: str) -> None:
        line = f"[{datetime.now():%H:%M:%S}] [AI Monitor] {msg}"
        self.messages.append(line)
        self.dbg.info(msg)
        if self.embedded:
            debuglog.append_line(self.monitor_log, line)
        else:
            safe_print(f"[AI Monitor] {msg}")

    def _warn(self, msg: str) -> None:
        self.last_error = msg
        self.log("警告：" + msg)
        self.on_warning(msg)

    def status(self) -> dict:
        return {
            "running": self.running,
            "listen": f"{self.host}:{self.port}",
            "upstream": self.upstream,
            "upstream_fallback": self._fallback_from,
            "sysproxy_active": self.sysproxy_active,
            "cli_env_active": self.cli_env_active,
            "upstream_down": self._upstream_down,
            "gave_up": self.gave_up,
            "last_error": self.last_error,
        }

    # ---- 上游代理

    def _is_self(self, url: str) -> bool:
        hp = url.lower().split("://", 1)[-1].rstrip("/")
        return hp in (f"{self.host}:{self.port}", f"127.0.0.1:{self.port}", f"localhost:{self.port}")

    def _env_proxy_candidates(self) -> list[str]:
        vals: list[str] = []
        if self.env_backup.exists():       # CLI 环境变量开着时，用户原来的值在备份里
            try:
                orig = json.loads(self.env_backup.read_text(encoding="utf-8"))
                vals += [orig[k][0] for k in ("HTTPS_PROXY", "HTTP_PROXY") if orig.get(k)]
            except (OSError, ValueError, KeyError, IndexError):
                pass
        else:
            vals += [v[0] for k in ("HTTPS_PROXY", "HTTP_PROXY") if (v := userenv.get(k))]
        vals += [os.environ.get(k, "") for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy")]
        return vals

    def resolve_upstream(self, user: sysproxy.ProxySettings | None) -> str | None:
        up = self._resolve_upstream(user)
        self.dbg.info("上游判断：配置=%s 系统代理=%s → %s", self.cfg.get("upstream_proxy"),
                      user.to_dict() if user is not None else None, up or "直连")
        return up

    def _resolve_upstream(self, user: sysproxy.ProxySettings | None) -> str | None:
        s = str(self.cfg.get("upstream_proxy") or "auto").strip()
        if s.lower() in ("none", "direct", ""):
            return None
        if s.lower() != "auto":
            return s
        if user is not None:
            url, warn = sysproxy.upstream_from_settings(user)
            if warn:
                self.log("警告：" + warn)
            if url and not self._is_self(url):
                return url
            if user.pac_enabled and not warn:
                return None            # PAC 明确让 OpenAI 直连
        for v in self._env_proxy_candidates():
            v = v.strip()
            if v and not v.lower().startswith("socks"):
                v = sysproxy.normalize_upstream(v)
                if not self._is_self(v):
                    return v
        return None

    # ---- mitmdump 子进程

    def build_cmd(self, upstream: str | None) -> list[str]:
        exe = Path(sys.executable).with_name("mitmdump.exe")
        if FROZEN:      # 打包后的 exe 用 --mitmdump 参数以 mitmdump 方式运行自己（见 tray_app.main）
            cmd = [sys.executable, "--mitmdump"]
        elif exe.exists():
            cmd = [str(exe)]
        else:
            cmd = [sys.executable, "-c", "from mitmproxy.tools.main import mitmdump; mitmdump()"]
        cmd += [
            "--listen-host", self.host, "--listen-port", str(self.port),
            "--mode", f"upstream:{upstream}" if upstream else "regular",
            "--set", f"confdir={self.cfg['cert_dir']}",
            "--set", "flow_detail=0",
            "--set", "termlog_verbosity=warn",
            "--set", "connection_strategy=lazy",
            "-s", str(APP_DIR / "monitor_addon.py"),
            "--set", f"aimon_config={self.config_path.resolve()}",
        ]
        if upstream and self.cfg.get("upstream_auth"):
            cmd += ["--upstream-auth", self.cfg["upstream_auth"]]
        for r in allow_host_regexes(self.cfg["intercept_hosts"]) or []:
            cmd += ["--allow-hosts", r]
        return cmd + self.extra_args

    def _wait_port_free(self, seconds: float) -> bool:
        deadline = time.monotonic() + seconds
        while True:
            if _port_free(self.host, self.port):
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.2)

    def _recorded_pid(self) -> int | None:
        try:
            d = json.loads(self.pid_file.read_text(encoding="utf-8"))
            return int(d["pid"]) if int(d["port"]) == self.port else None
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def _ensure_port_free(self) -> None:
        # mitmdump.exe 只是启动壳，真正监听的 python 进程在壳结束后约 0.5 秒才退出
        if self._wait_port_free(3):
            return
        pid = procinfo.listening_pid(self.port)
        if pid and pid == self._recorded_pid():
            self.log(f"端口 {self.port} 被上次遗留的监控进程（PID {pid}）占用，结束它")
            try:
                os.kill(pid, 9)
            except OSError:
                pass
            if self._wait_port_free(6):
                return
        who = f"{procinfo.client_name(pid)}（PID {pid}）" if pid else "其他程序"
        raise RuntimeError(f"端口 {self.host}:{self.port} 已被 {who} 占用，请在设置里换一个监听端口")

    def _start_child(self, upstream: str | None) -> None:
        self.upstream = upstream
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        for k in _PROXY_ENV:
            env.pop(k, None)
        kwargs: dict = {"cwd": str(APP_DIR), "env": env}
        if self.embedded:
            env["AIMON_PARENT_NOTIFY"] = "1"
            env["AIMON_NO_COLOR"] = "1"
            env["AIMON_LOG_FILE"] = str(self.monitor_log.resolve())
            debuglog.rotate_if_large(self.monitor_log)
            # 子进程的原始输出（mitmproxy 自己的警告、堆栈）单独写 debug\mitmdump.log，只有子进程写这个文件
            raw = debuglog.debug_dir(self.cfg["log_dir"]) / "mitmdump.log"
            raw.parent.mkdir(parents=True, exist_ok=True)
            debuglog.rotate_if_large(raw, 2_000_000)
            self._child_log = open(raw, "ab")
            self._child_log.write(f"\r\n==== {datetime.now():%Y-%m-%d %H:%M:%S} 启动 mitmdump，上游 {upstream or '直连'} ====\r\n".encode())
            self._child_log.flush()
            kwargs.update(stdout=self._child_log, stderr=subprocess.STDOUT, creationflags=CREATE_NO_WINDOW)
        cmd = self.build_cmd(upstream)
        self.dbg.info("启动子进程：%s", " ".join(cmd))
        self.child = subprocess.Popen(cmd, **kwargs)
        if sys.platform == "win32":
            if self._job is None:
                self._job = _kill_on_close_job()
            if self._job:
                ctypes.windll.kernel32.AssignProcessToJobObject(self._job, int(self.child._handle))
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if self.child.poll() is not None:
                code = self.child.returncode
                self._close_child_log()
                self.dbg.error("子进程启动后立即退出，退出码 %s", code)
                raise RuntimeError(f"mitmdump 启动失败（退出码 {code}），详见 logs\\debug\\mitmdump.log 或上方输出")
            try:
                with socket.create_connection((self.host, self.port), timeout=0.5):
                    break
            except OSError:
                time.sleep(0.3)
        else:
            self._stop_child()
            raise RuntimeError("mitmdump 30 秒内没有开始监听")
        real = procinfo.listening_pid(self.port)
        if real:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            self.pid_file.write_text(json.dumps({"pid": real, "port": self.port}), encoding="utf-8")
        self.log(f"监听 {self.host}:{self.port}，上游代理：{upstream or '直连'}")
        # 自动识别出的本机上游连不上时由 check_upstream 处理（几秒后改直连并提醒），这里不重复提醒
        if upstream and not (self._auto_upstream() and sysproxy.is_loopback(upstream)) and not _reachable(upstream):
            self._upstream_down = True
            self._warn(f"上游代理 {upstream} 连不上，经由本工具的请求会失败，请确认代理软件已启动")

    def _stop_child(self) -> None:
        if self.child is not None:
            if self.child.poll() is None:
                self.child.terminate()
                try:
                    self.child.wait(10)
                except subprocess.TimeoutExpired:
                    self.child.kill()
            # 等真正监听端口的进程退出；超时则按记录的 PID 结束它
            if not self._wait_port_free(5):
                pid = procinfo.listening_pid(self.port)
                if pid and pid == self._recorded_pid():
                    try:
                        os.kill(pid, 9)
                    except OSError:
                        pass
                    self._wait_port_free(3)
            self.pid_file.unlink(missing_ok=True)
        self.child = None
        self._close_child_log()

    def _close_child_log(self) -> None:
        if self._child_log:
            self._child_log.close()
            self._child_log = None

    def _restart_child(self, upstream: str | None) -> None:
        if upstream is not None:            # 换成了一个真正的上游：之前的「临时直连」状态作废
            self._fallback_from = None
            self._upstream_down = False
        self._stop_child()
        self._ensure_port_free()
        self._start_child(upstream)

    # ---- 系统代理

    def _ours(self, s: sysproxy.ProxySettings) -> bool:
        return sysproxy.points_to(s, self.host, self.port)

    def _load_proxy_backup(self) -> sysproxy.ProxySettings | None:
        try:
            return sysproxy.ProxySettings.from_dict(json.loads(self.proxy_backup.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            return None

    def _sanitize(self, s: sysproxy.ProxySettings) -> sysproxy.ProxySettings:
        """其他程序只关掉了「使用代理服务器」开关、地址仍是本工具时，不要把本工具的地址当成用户的设置保存，
        否则以后用户在 Windows 设置里重新打开代理，会指向一个已不存在的端口。换回之前记录的真实地址。"""
        if not sysproxy.server_points_to(s.server, self.host, self.port) and not (
                self._prev_port and sysproxy.server_points_to(s.server, self.host, self._prev_port)):
            return s
        prev = self.user_proxy.server if self.user_proxy is not None else ""
        if prev and sysproxy.server_points_to(prev, self.host, self.port):
            prev = ""
        return sysproxy.ProxySettings(s.flags, prev, s.bypass, s.autoconfig)

    def _initial_user_proxy(self) -> sysproxy.ProxySettings:
        cur = sysproxy.read()
        if not self._ours(cur):
            backup = self._load_proxy_backup()
            if backup is not None and sysproxy.server_points_to(cur.server, self.host, self.port):
                self.user_proxy = backup       # 只是开关被关掉：沿用备份里的真实地址
            return self._sanitize(cur)
        backup = self._load_proxy_backup()
        if backup is not None:
            self.log("系统代理仍指向本工具（上次可能异常退出），使用上次保存的原始设置")
            return backup
        self.log("系统代理指向本工具但没有备份，关闭监控时将关闭系统代理")
        return sysproxy.ProxySettings(sysproxy.PROXY_TYPE_DIRECT, "", cur.bypass, "")

    def _save_proxy_backup(self) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.proxy_backup.write_text(json.dumps(self.user_proxy.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")

    def _take_over(self) -> None:
        s = sysproxy.monitor_settings(self.host, self.port, self.user_proxy)
        s.bypass = filter_bypass(s.bypass, self.cfg["intercept_hosts"])
        self.dbg.info("接管系统代理：写入 flags=%s server=%s（用户原设置 %s）", s.flags, s.server,
                      self.user_proxy.to_dict() if self.user_proxy else None)
        sysproxy.write(s)
        self.sysproxy_active = True

    def _enable_sysproxy(self) -> None:
        self.gave_up = False
        self._guard_hits.clear()
        self._last_rewrite = None
        self._save_proxy_backup()
        self._take_over()
        self._last_seen = None
        self._update_runonce()
        self.log("系统代理已指向本工具（浏览器 / 桌面应用经过监控）")

    def _disable_sysproxy(self) -> None:
        """恢复用户的系统代理。系统代理此刻不指向本工具时（被别的程序改了）保持不动。"""
        try:
            cur = sysproxy.read()
            if self.user_proxy is not None and (self._ours(cur) or self._points_to_any_port(cur)):
                s, note = safe_restore_settings(self.user_proxy)
                self.dbg.info("恢复系统代理：写入 %s", s.to_dict())
                sysproxy.write(s)
                self.log(note or "已恢复原系统代理设置")
            else:
                self.dbg.info("退出时系统代理已不指向本工具（%s），保持不动", cur.to_dict())
            self.proxy_backup.unlink(missing_ok=True)
        except OSError as e:
            self.log(f"恢复系统代理失败：{e}")
        self.sysproxy_active = False
        self._update_runonce()

    def _points_to_any_port(self, s: sysproxy.ProxySettings) -> bool:
        """监听端口刚改过时，系统代理可能还指向旧端口。"""
        return bool(self._prev_port) and sysproxy.points_to(s, self.host, self._prev_port)

    _prev_port: int | None = None

    def _recover_sysproxy(self) -> None:
        """设置里没开「检测浏览器」，但上次异常退出把系统代理留在了本工具上：按备份恢复。"""
        backup = self._load_proxy_backup()
        if backup is None:
            return
        if self._ours(sysproxy.read()):
            sysproxy.write(backup)
            self.log("已按备份恢复上次遗留的系统代理设置")
        self.proxy_backup.unlink(missing_ok=True)

    def watch_tick(self) -> None:
        """系统代理被别的程序改了：跟随新的上游，并重新接管（除非判定有程序在反复改回）。"""
        cur = sysproxy.read()
        if self._ours(cur):
            return
        if cur != self._last_seen:          # 没变化（例如已停止抢占）时不重复保存、不重复解析 PAC
            self.dbg.info("系统代理被其他程序改为 %s", cur.to_dict())
            self._last_seen = cur
            old_up = self.upstream
            self.user_proxy = self._sanitize(cur)
            self._save_proxy_backup()
            new_up = self.resolve_upstream(self.user_proxy)
            if new_up != self.upstream or self._fallback_from:
                self.log(f"系统代理已变化，上游代理 {old_up or '直连'} → {new_up or '直连'}，重启监控代理")
                self._fallback_from = None
                self._upstream_down = False
                self._restart_child(new_up)
                self.on_change()
        if not self.cfg["keep_system_proxy"] or self.gave_up:
            return
        now = time.monotonic()
        snap = cur.to_dict()
        if snap == self._last_rewrite:
            self._guard_hits.append(now)
        self._last_rewrite = snap
        while self._guard_hits and now - self._guard_hits[0] > GUARD_WINDOW:
            self._guard_hits.popleft()
        if len(self._guard_hits) >= GUARD_LIMIT - 1:
            self.gave_up = True
            self._warn("系统代理被其他程序反复改回（例如 Clash 的「系统代理守卫」），已停止抢占。"
                       "此时浏览器 / 桌面应用的流量不经过监控，请关闭该守卫功能后重新打开「检测浏览器」。")
            self.on_change()
            return
        self._take_over()
        self.log("已重新把系统代理指向本工具")

    # ---- CLI 环境变量

    def _enable_cli_env(self) -> None:
        if not self.env_backup.exists():
            orig = {n: userenv.get(n) for n in CLI_ENV_NAMES}
            self.state_dir.mkdir(parents=True, exist_ok=True)
            self.env_backup.write_text(json.dumps(orig, ensure_ascii=False, indent=2), encoding="utf-8")
        userenv.set_values({k: (v, REG_SZ) for k, v in cli_env_values(self.cfg).items()})
        if not self.cli_env_active:
            self._cli_env_since = time.time()
        self.cli_env_active = True
        self._update_runonce()
        self.log("已写入用户环境变量（之后新开的终端里的 CLI 经过监控）")
        self._write_codex_env()

    def _write_codex_env(self) -> None:
        try:
            f = codexenv.write(cli_env_values(self.cfg))
        except OSError as e:
            self._warn(f"没能写入 Codex 的 .env（{e}）：VS Code 的 Codex 扩展要完全退出并重新打开 VS Code 才能检测")
            return
        if f is None:
            return
        self.log(f"已写入 {f}（之后启动的 Codex 经过监控，包括 VS Code 的 Codex 扩展）")
        if procinfo.vscode_codex_starts():
            msg = f"VS Code 的 Codex 扩展已经在运行，重新加载窗口后才会被检测：{codexenv.RELOAD_HINT}"
            self.log("提醒：" + msg)
            self.on_warning(msg)

    def _disable_cli_env(self, warn: bool = True) -> None:
        if self.env_backup.exists():
            try:
                orig = json.loads(self.env_backup.read_text(encoding="utf-8"))
                userenv.set_values({n: (tuple(orig[n]) if orig.get(n) else None) for n in CLI_ENV_NAMES})
                codexenv.clear()
                self.env_backup.unlink()
                self.log("已恢复用户环境变量")
            except (OSError, ValueError) as e:
                self.log(f"恢复用户环境变量失败：{e}（备份在 {self.env_backup}）")
                return
        since, self._cli_env_since = self._cli_env_since, None
        self.cli_env_active = False
        self._update_runonce()
        if warn and since is not None:
            self._warn_stale_env(since)

    def _warn_stale_env(self, since: float) -> None:
        """环境变量只在程序启动时读取：期间启动的程序仍指向本工具，本工具停止后它们会连不上网，提醒重新打开。"""
        try:
            found = procinfo.started_after(tuple(STALE_ENV_PROCS), since)
        except OSError as e:
            self.dbg.warning("查找期间启动的程序失败：%s", e)
            return
        # VS Code 本身没有重开过时，扩展只需要重新加载窗口；VS Code 也是期间打开的，就要完全退出
        reload_ext = procinfo.VSCODE_CODEX in found and "Code.exe" not in found
        who = list(dict.fromkeys(STALE_ENV_PROCS[n] for n in found if n != procinfo.VSCODE_CODEX))
        todo = [f"请完全退出并重新打开 {'、'.join(who)}"] if who else []
        if reload_ext:
            who.append(STALE_ENV_PROCS[procinfo.VSCODE_CODEX])
            todo.append("请" + codexenv.RELOAD_HINT)
        if who:       # 只提醒一次，不当成错误留在菜单状态行
            msg = (f"开着「检测命令行工具」时打开的 {'、'.join(who)} 仍按旧的环境变量连接本工具"
                   f"（{self.cfg['listen_host']}:{self.cfg['listen_port']}），本工具停止后会连不上网，{'；'.join(todo)}")
            self.log("提醒：" + msg)
            self.on_warning(msg)

    # ---- 断电 / 蓝屏等来不及恢复时的兜底：下次登录时恢复

    def _update_runonce(self) -> None:
        if not self.restore_cmd or sys.platform != "win32":
            return
        try:
            _set_runonce(self.restore_cmd if (self.sysproxy_active or self.cli_env_active) else None)
        except OSError as e:
            self.log(f"写入登录恢复项失败：{e}")

    # ---- 上游代理（Clash 等）健康检查

    def _auto_upstream(self) -> bool:
        return str(self.cfg.get("upstream_proxy") or "auto").strip().lower() == "auto"

    def check_upstream(self) -> None:
        """上游是本机代理（Clash 等）时，定期确认它还在。

        自动识别的上游连不上（例如 Clash 被关掉但系统代理没改回）：临时改为直连，浏览器可以继续上网，
        端口恢复后切回。手动指定的上游只提醒，不改直连（避免本该走代理的流量直连出去）。
        TCP 探测可能要 2 秒，在锁外做；改状态时在锁内复核上游没有被别的线程换掉。
        """
        target = self._fallback_from or self.upstream
        if not target or not sysproxy.is_loopback(target):
            return
        hp = sysproxy.split_hostport(target)
        ok = bool(hp) and sysproxy.tcp_reachable(hp[0], hp[1], 2.0)
        if ok == self._upstream_down:        # 状态变化时才记
            self.dbg.info("上游健康检查 %s：%s", target, "可连接" if ok else "连不上")
        with self.lock:
            if not self.running or target != (self._fallback_from or self.upstream):
                return
            if self._fallback_from:
                if ok:
                    self.log(f"上游代理 {target} 已恢复，切回经由它转发")
                    self._restart_child(target)
                    self.on_change()
                return
            if ok:
                if self._upstream_down:
                    self._upstream_down = False
                    self.log(f"上游代理 {target} 已恢复")
                    self.on_change()
                return
            if self._auto_upstream():
                self._restart_child(None)
                self._fallback_from, self._upstream_down = target, True
                self._warn(f"上游代理 {target} 连不上（代理软件可能已退出），已临时改为直连，浏览器可以继续上网；"
                           "代理软件重新打开后自动切回")
                self.on_change()
            elif not self._upstream_down:
                self._upstream_down = True
                self._warn(f"上游代理 {target} 连不上（代理软件可能已退出或被关闭），经由本工具的请求会失败。"
                           "重新打开代理软件即可，或在设置里把上游改为自动 / 直连")
                self.on_change()

    # ---- 日志保留

    def _purge_logs(self) -> None:
        """按设置删除过期的判定记录，每天最多一次；没设置保留天数时什么也不做。"""
        self._purged_on = date.today()
        try:
            removed = records.purge(self.cfg["log_dir"], int(self.cfg.get("log_retention_days") or 0))
        except (TypeError, ValueError, OSError) as e:       # 配置写错或目录读不了：不删除，也不影响监控启动
            self.log(f"没有清理过期记录：{e}")
            return
        if removed:
            self.log(f"已删除 {len(removed)} 个超过 {self.cfg['log_retention_days']} 天的记录文件")

    # ---- 对外接口

    def start(self) -> None:
        with self.lock:
            if self.running:
                return
            self.cfg = self._load()
            self.last_error = None
            self._purge_logs()
            self._ensure_port_free()
            ensure_ca(self.cfg["cert_dir"])
            win = sys.platform == "win32"
            self.user_proxy = self._initial_user_proxy() if win else None
            self._crash_times.clear()
            self._fallback_from, self._upstream_down = None, False
            self._start_child(self.resolve_upstream(self.user_proxy))
            self.running = True
            try:
                if win and self.cfg["set_system_proxy"]:
                    self._enable_sysproxy()
                elif win:
                    self._recover_sysproxy()
                if win and self.cfg["cli_env"]:
                    self._enable_cli_env()
                elif win:
                    self._disable_cli_env()     # 上次异常退出留下的环境变量
            except Exception:
                self._shutdown_locked()
                raise
            self._stop_evt.clear()
            self._thread = threading.Thread(target=self._watch_loop, name="aimon-watch", daemon=True)
            self._thread.start()
        self.on_change()

    def stop(self) -> None:
        self._stop_evt.set()
        t = self._thread
        if t and t is not threading.current_thread():
            t.join(5)
            if t.is_alive():
                self.dbg.warning("停止：后台检查线程 5 秒内没有结束")
        # 锁可能被卡住的操作占着：最多等 10 秒，之后把各线程的调用栈记进 service.log，并照常恢复系统设置
        got = self.lock.acquire(timeout=10)
        try:
            if not got:
                self.dump_threads("停止时等锁超过 10 秒")
            self._shutdown_locked()
        finally:
            if got:
                self.lock.release()
        self.dbg.info("停止完成")
        self.on_change()

    def dump_threads(self, why: str) -> None:
        """把所有线程当前的调用栈写进 service.log（排查卡住的问题）。"""
        import traceback
        names = {th.ident: th.name for th in threading.enumerate()}
        parts = [f"{why}，各线程调用栈："]
        for ident, frame in sys._current_frames().items():
            parts.append(f"--- {names.get(ident, ident)}\n" + "".join(traceback.format_stack(frame)))
        self.dbg.warning("\n".join(parts))

    def _shutdown_locked(self) -> None:
        if self.sysproxy_active:
            self._disable_sysproxy()
        if self.cli_env_active or self.env_backup.exists():
            self._disable_cli_env()
        self._stop_child()
        self.running = False

    def emergency_restore(self) -> None:
        """注销 / 关机 / 关闭控制台时调用：尽快恢复系统设置，不等锁。"""
        if self.sysproxy_active:
            self._disable_sysproxy()
        if self.cli_env_active:
            self._disable_cli_env(warn=False)       # 注销 / 关机：所有程序都会退出，不用提醒
        self._stop_child()

    def apply(self, changes: dict) -> None:
        """保存设置并即时生效。规则 / 通知类设置由插件自动重新加载，不需要重启。"""
        with self.lock:
            update_config(self.config_path, changes)
            old = self.cfg
            self.cfg = self._load()
            new = self.cfg
            if old["log_retention_days"] != new["log_retention_days"]:
                self._purge_logs()
            if not self.running:
                self.on_change()
                return
            port_changed = (old["listen_host"], old["listen_port"]) != (new["listen_host"], new["listen_port"])
            self._prev_port = int(old["listen_port"]) if port_changed else None
            if any(old[k] != new[k] for k in _RESTART_KEYS):
                self.log("监听 / 上游 / 监控域名有变化，重启监控代理")
                self._restart_child(self.resolve_upstream(self.user_proxy))
            win = sys.platform == "win32"
            if win:
                want = bool(new["set_system_proxy"])
                if want and (not self.sysproxy_active or port_changed or old["intercept_hosts"] != new["intercept_hosts"]):
                    if self.sysproxy_active:
                        self._take_over()
                    else:
                        self.user_proxy = self._initial_user_proxy()
                        self._enable_sysproxy()
                elif not want and self.sysproxy_active:
                    self._disable_sysproxy()
                want_env = bool(new["cli_env"])
                if want_env and (not self.cli_env_active or port_changed or old["cert_dir"] != new["cert_dir"]):
                    self._enable_cli_env()
                elif not want_env and self.cli_env_active:
                    self._disable_cli_env()
            self._prev_port = None
        self.on_change()

    def _watch_loop(self) -> None:
        while not self._stop_evt.wait(1.5):
            try:
                with self.lock:
                    if not self.running or self._stop_evt.is_set():
                        continue
                    if self.child is None or self.child.poll() is not None:
                        self._handle_crash()
                        continue
                    if self.sysproxy_active and sys.platform == "win32":
                        self.watch_tick()
                self._ticks += 1
                if self._ticks % 7 == 0 and self.running:     # 约每 10 秒；连接检测可能要 2 秒，放在锁外
                    self.check_upstream()
                    if self._purged_on != date.today():
                        self._purge_logs()
            except Exception as e:  # noqa: BLE001  守护线程不能因单次异常退出
                self.dbg.exception("后台检查出错")
                self._warn(f"后台检查出错：{e}（详见 logs\\debug\\service.log）")

    def _handle_crash(self) -> None:
        now = time.monotonic()
        self._crash_times.append(now)
        while self._crash_times and now - self._crash_times[0] > 300:
            self._crash_times.popleft()
        if len(self._crash_times) > CRASH_LIMIT:
            self._warn("mitmdump 反复异常退出，已停止监控并恢复系统代理，详见 logs\\monitor.log")
            self._shutdown_locked()
            self._stop_evt.set()
            self.on_change()
            return
        code = self.child.returncode if self.child is not None else None
        self.dbg.error("子进程异常退出，退出码 %s（5 分钟内第 %d 次）", code, len(self._crash_times))
        self.log(f"mitmdump 异常退出（退出码 {code}），正在重启；原始输出见 logs\\debug\\mitmdump.log")
        try:
            self._restart_child(self.upstream)
        except RuntimeError as e:
            self._warn(str(e))

    # ---- 控制台模式

    def run_forever(self) -> int:
        try:
            self.start()
        except RuntimeError as e:
            self.log(f"错误：{e}")
            return 1
        self.log(f"日志目录：{self.cfg['log_dir']}，按 Ctrl+C 退出")
        try:
            while self.running:
                time.sleep(0.5)
            return 1
        except KeyboardInterrupt:
            self.log("正在退出")
            return 0
        finally:
            self.stop()


def _set_runonce(cmd: str | None) -> None:
    """写入（cmd 非空）或删除当前用户 RunOnce 里的恢复项。Windows 在下次登录时执行一次并自动删除。"""
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUNONCE_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if cmd:
            winreg.SetValueEx(k, RUNONCE_NAME, 0, winreg.REG_SZ, cmd)
        else:
            try:
                winreg.DeleteValue(k, RUNONCE_NAME)
            except FileNotFoundError:
                pass


def _port_free(host: str, port: int) -> bool:
    with socket.socket() as s:
        try:
            s.bind((host, port))
            return True
        except OSError:
            return False


def _reachable(url: str) -> bool:
    hp = url.split("://", 1)[-1].split("@")[-1].rstrip("/")
    host, _, port = hp.rpartition(":")
    try:
        with socket.create_connection((host, int(port)), timeout=2):
            return True
    except (OSError, ValueError):
        return False
