# /// script
# requires-python = ">=3.12"
# dependencies = ["websockets>=12"]
# ///
"""
td_ws_probe.py —— 探测你的 TwelveData key 能通过 WebSocket 订阅哪些股票。

逐个订阅，打印 TwelveData 返回的结果（成功 / 被拒绝及 fails 原文），成功的会立刻取消订阅，
所以不会占满 8 个名额。只做这一件事，不碰任何服务、不连数据库。

⚠ Basic 套餐只允许 1 个 WebSocket 连接：用同一个 key 的 realtime_api 正在连着时，
  再开一个连接会互相踢线。请先停掉用这个 key 的 realtime_api，探测完再启动：
      systemctl stop rust-realtime-api.service
      uv run td_ws_probe.py QQQ SPY TSLA NVDA COIN SOXL YINN OKLO
      systemctl start rust-realtime-api.service
  最好在收盘后或盘前做，避免盘中丢数据。

用法：
  uv run td_ws_probe.py 代码1 代码2 ...        # key 默认从 /etc/default/chan-realtime.env 的 TWELVEDATA_APIKEY 读取
  uv run td_ws_probe.py --env-file 路径 ...     # 指定环境文件
也可以直接设置环境变量 TWELVEDATA_APIKEY。key 不会被打印。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

import websockets

DEFAULT_ENV_FILE = "/etc/default/chan-realtime.env"
WS_URL = "wss://ws.twelvedata.com/v1/quotes/price?apikey={key}"


def read_key(env_file: str) -> str:
  key = os.environ.get("TWELVEDATA_APIKEY", "").strip()
  if key:
    return key
  path = Path(env_file)
  if path.exists():
    for raw in path.read_text(encoding="utf-8").splitlines():
      line = raw.strip()
      if line.startswith("export "):
        line = line[7:].lstrip()
      if line.startswith("TWELVEDATA_APIKEY="):
        return line.partition("=")[2].strip().strip("\"'")
  sys.exit("找不到 TWELVEDATA_APIKEY（环境变量或 --env-file 里都没有）")


async def probe(url: str, symbols: list[str], timeout: float) -> int:
  ok_symbols: list[str] = []
  async with websockets.connect(url, open_timeout=15) as ws:
    for symbol in symbols:
      await ws.send(json.dumps({"action": "subscribe", "params": {"symbols": symbol}}))
      verdict = None
      try:
        async with asyncio.timeout(timeout):
          while True:
            message = json.loads(await ws.recv())
            if message.get("event") == "subscribe-status":
              verdict = message
              break
      except TimeoutError:
        print(f"{symbol:8s} ? 超时：{timeout:.0f} 秒内没有收到订阅结果")
        continue
      success, fails = verdict.get("success") or [], verdict.get("fails") or []
      if verdict.get("status") == "ok" and success and not fails:
        info = success[0]
        print(
          f"{symbol:8s} ✓ 可订阅  {info.get('exchange', '')} {info.get('type', '')}"
        )
        ok_symbols.append(symbol)
        await ws.send(
          json.dumps({"action": "unsubscribe", "params": {"symbols": symbol}})
        )
      else:
        print(
          f"{symbol:8s} ✗ 被拒绝  status={verdict.get('status')}  返回原文：{json.dumps(verdict, ensure_ascii=False)}"
        )
  print(
    f"\n可订阅 {len(ok_symbols)}/{len(symbols)}：{', '.join(ok_symbols) or '（无）'}"
  )
  return 0


def main() -> int:
  parser = argparse.ArgumentParser(
    description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
  )
  parser.add_argument("symbols", nargs="+", help="要探测的股票代码，如 QQQ SPY TSLA")
  parser.add_argument("--env-file", default=DEFAULT_ENV_FILE)
  parser.add_argument(
    "--timeout", type=float, default=8.0, help="每个代码等待订阅结果的秒数"
  )
  args = parser.parse_args()
  symbols = [s.strip().upper() for s in args.symbols if s.strip()]
  return asyncio.run(
    probe(WS_URL.format(key=read_key(args.env_file)), symbols, args.timeout)
  )


if __name__ == "__main__":
  sys.exit(main())
