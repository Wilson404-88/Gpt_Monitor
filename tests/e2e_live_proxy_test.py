"""实网测试：在本机代理（Clash for Windows 等）已开启系统代理的情况下启动本工具。

    .venv\\Scripts\\python.exe tests\\e2e_live_proxy_test.py [--assume-proxy 127.0.0.1:7890]

前提：系统代理已开启并指向一个正在运行的本机代理。会真实接管系统代理约 30 秒，退出后恢复。
--assume-proxy：系统代理此刻关着时，先写入与代理软件「系统代理」开关相同的设置（开启并指向该地址），
测试结束后写回测试前的原始设置。
请求不带 API Key，只用来确认链路：本工具 → 本机代理 → 真实的 api.openai.com / chatgpt.com / www.google.com。
"""
from __future__ import annotations

import http.client
import json
import os
import signal
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from aimon import sysproxy  # noqa: E402
from e2e_test import free_port  # noqa: E402


def wait_for(cond, timeout, what):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.2)
    print(f"  超时：{what}")
    return False


def https(proxy: tuple[str, int] | None, host: str, method: str, path: str, ctx, body: bytes | None = None,
          headers: dict | None = None) -> tuple[int | str, bytes]:
    try:
        if proxy:
            conn = http.client.HTTPSConnection(*proxy, context=ctx, timeout=20)
            conn.set_tunnel(host, 443)
        else:
            conn = http.client.HTTPSConnection(host, 443, context=ctx, timeout=8)
        conn.request(method, path, body, {"user-agent": "aimon-test", **(headers or {})})
        r = conn.getresponse()
        data = r.read()
        conn.close()
        return r.status, data
    except (OSError, http.client.HTTPException) as e:
        return f"{type(e).__name__}: {e}", b""


def main() -> int:
    user_orig = orig = sysproxy.read()
    if "--assume-proxy" in sys.argv and not orig.proxy_enabled:
        addr = sys.argv[sys.argv.index("--assume-proxy") + 1]
        orig = sysproxy.ProxySettings(sysproxy.PROXY_TYPE_DIRECT | sysproxy.PROXY_TYPE_PROXY, addr, user_orig.bypass, "")
        sysproxy.write(orig)
        print(f"系统代理原本关闭，已按代理软件的方式临时开启：{addr}（测试结束后写回关闭）")
    up, warn = sysproxy.upstream_from_settings(orig)
    hp = sysproxy.split_hostport(up) if up else None
    print(f"当前系统代理：flags={orig.flags} server={orig.server!r} pac={orig.autoconfig!r} → 上游 {up} {warn or ''}")
    if not hp or not sysproxy.tcp_reachable(*hp):
        print("前提不满足：系统代理没有开启，或指向的本机代理没有运行")
        sysproxy.write(user_orig)
        return 2
    backup = Path(tempfile.gettempdir()) / "aimon_live_test_backup.json"
    backup.write_text(json.dumps(user_orig.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"原系统代理已备份到 {backup}")

    tmp = Path(tempfile.mkdtemp(prefix="aimon_live_"))
    pp = free_port()
    cfg = {"listen_port": pp, "set_system_proxy": True, "keep_system_proxy": True, "upstream_proxy": "auto",
           "log_dir": str(tmp / "logs"), "cert_dir": str(tmp / "certs"), "notify": {"toast": False}}
    cfg_path = tmp / "config.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if "proxy" not in k.lower()}
    env["PYTHONIOENCODING"] = "utf-8"

    out: list[str] = []
    failures: list[str] = []

    def check(cond, msg):
        print(("  通过 " if cond else "  失败 ") + msg)
        if not cond:
            failures.append(msg)

    ours = lambda: sysproxy.points_to(sysproxy.read(), "127.0.0.1", pp)  # noqa: E731
    sys_ctx = ssl.create_default_context()
    proc = subprocess.Popen([sys.executable, str(ROOT / "run_monitor.py"), "--config", str(cfg_path)],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env,
                            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)
    threading.Thread(target=lambda: [out.append(l.decode("utf-8", "replace").rstrip()) for l in proc.stdout],
                     daemon=True).start()
    try:
        check(wait_for(lambda: any("按 Ctrl+C 退出" in l for l in out), 60, "启动"), "启动")
        check(any(f"上游代理：{up}" in l for l in out), f"自动识别上游为本机代理 {up}")
        check(ours(), f"系统代理已指向本工具：{sysproxy.read().server}")
        mitm_ctx = ssl.create_default_context(cafile=str(tmp / "certs" / "mitmproxy-ca-cert.pem"))
        proxy = ("127.0.0.1", pp)

        st, data = https(proxy, "api.openai.com", "POST", "/v1/chat/completions", mitm_ctx,
                         json.dumps({"model": "gpt-4o", "messages": []}).encode(), {"content-type": "application/json"})
        check(st == 401 and b"error" in data, f"api.openai.com 经本工具（解密）→ 本机代理 → OpenAI：HTTP {st}（无 Key，预期 401）")
        st, _ = https(proxy, "chatgpt.com", "GET", "/", mitm_ctx)
        check(isinstance(st, int), f"chatgpt.com 经本工具（解密）→ 本机代理：HTTP {st}")
        st, _ = https(proxy, "www.google.com", "GET", "/generate_204", sys_ctx)
        check(st == 204, f"普通网站 www.google.com 经本工具（不解密，原样转发）→ 本机代理：HTTP {st}")
        st, _ = https(None, "www.google.com", "GET", "/generate_204", sys_ctx)
        print(f"  参考：不经任何代理直连 www.google.com：{st}")

        print("观察 15 秒，确认本机代理没有把系统代理改回去 …")
        time.sleep(15)
        check(ours(), "15 秒后系统代理仍指向本工具")
        check(not any("反复改回" in l or "连不上" in l for l in out), "没有出现「反复改回」或「上游连不上」")
        logs = []
        for f in (tmp / "logs").glob("*.jsonl"):
            logs += [json.loads(l) for l in f.read_text(encoding="utf-8").splitlines()]
        check(any("api.openai.com" in (r.get("host") or r.get("url") or "") for r in logs),
              f"监控日志记录了 api.openai.com 请求：{[(r.get('host'), r.get('status')) for r in logs]}")
    finally:
        proc.send_signal(signal.CTRL_BREAK_EVENT)
        try:
            proc.wait(20)
        except subprocess.TimeoutExpired:
            proc.kill()
            failures.append("启动器没有退出")
        after = sysproxy.read()
        check(after.to_dict() == orig.to_dict(), f"退出后系统代理原样恢复：flags={after.flags} server={after.server}")
        if after.to_dict() != orig.to_dict():
            sysproxy.write(orig)
            print("  已写回测试开始时的系统代理")
    st, _ = https(hp, "www.google.com", "GET", "/generate_204", sys_ctx)
    check(st == 204, f"退出后按系统代理（本机代理）上网正常：HTTP {st}")
    if user_orig.to_dict() != orig.to_dict():
        sysproxy.write(user_orig)
    restored = sysproxy.read()
    check(restored.to_dict() == user_orig.to_dict(), f"测试结束：系统代理已写回测试前的设置（flags={restored.flags} server={restored.server}）")
    if restored.to_dict() == user_orig.to_dict():
        backup.unlink(missing_ok=True)
    print("---- 启动器输出 ----")
    print("\n".join(out))
    print("全部通过" if not failures else f"{len(failures)} 项失败")
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
