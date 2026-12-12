"""realtime_analyze_api：接收 realtime_api 推来的近似实时缠论快照，对笔和买卖点做通知。"""

from .cli import main

__all__ = ["main"]
