"""mitmdump 加载的脚本入口：mitmdump -s monitor_addon.py --set aimon_config=config.json"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from aimon.addon import AIModelMonitor  # noqa: E402

addons = [AIModelMonitor()]
