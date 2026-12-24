"""检查更新：查询 GitHub 上已发布的最新版本。只在用户点「检查更新」时联网，不自动下载、不自动安装。"""
from __future__ import annotations

import json
import re

REPO = "Wilson404-88/Gpt_Monitor"
RELEASES_URL = f"https://github.com/{REPO}/releases"
API_URL = f"https://api.github.com/repos/{REPO}/releases/latest"


def parse_version(text: str) -> tuple[int, ...]:
    m = re.match(r"v?(\d+(?:\.\d+)*)", text.strip())
    return tuple(int(x) for x in m.group(1).split(".")) if m else ()


def is_newer(candidate: str, current: str) -> bool:
    a, b = parse_version(candidate), parse_version(current)
    n = max(len(a), len(b))
    return a + (0,) * (n - len(a)) > b + (0,) * (n - len(b))


def latest(proxy: str | None = None, timeout: float = 10, url: str = API_URL) -> tuple[str, str] | None:
    """返回 (版本号, 发布页网址)；还没有发布过任何版本时返回 None。联网失败抛 OSError / ValueError。"""
    import urllib.error         # 只在检查更新时用到，不在托盘常驻时加载
    import urllib.request
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy, "https": proxy} if proxy else {}))
    req = urllib.request.Request(url, headers={"User-Agent": "AIMonitor", "Accept": "application/vnd.github+json"})
    try:
        with opener.open(req, timeout=timeout) as r:
            data = json.loads(r.read(1_000_000))
    except urllib.error.HTTPError as e:
        if e.code == 404:           # 没有已发布的版本（草稿不算）
            return None
        raise
    tag = str(data.get("tag_name") or "")
    if not parse_version(tag):
        raise ValueError(f"无法识别的版本号：{tag!r}")
    page = str(data.get("html_url") or "")
    return tag.lstrip("v"), page if page.startswith(RELEASES_URL) else RELEASES_URL
