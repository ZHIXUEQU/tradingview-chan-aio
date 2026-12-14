#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
统一的股票/加密货币历史数据下载工具

功能说明:
  使用 yfinance 从 Yahoo Finance 下载指定标的的历史交易数据，
  并保存为标准化的 CSV 文件（列名: datetime, open, high, low, close, volume）

使用方法:
  1. 命令行方式:
     python download_market_data.py --ticker TSLA --start 2024-01-01 --end 2024-12-31 --interval 1d --output TSLA_2024_daily.csv

  2. 作为模块导入:
     from download_market_data import download_and_save
     download_and_save(ticker="BTC-USD", period="60d", interval="1h", output="btc_1h.csv")

参数说明:
  --ticker      股票代码或加密货币代码 (如: TSLA, AAPL, BTC-USD, ETH-USD)
  --start       开始日期 (格式: YYYY-MM-DD，与 --end 配合使用)
  --end         结束日期 (格式: YYYY-MM-DD，与 --start 配合使用)
  --period      时间周期 (如: 1d, 5d, 1mo, 3mo, 6mo, 1y, 2y, 5y, 10y, ytd, max)
                注意: period 与 start/end 二选一
  --interval    数据粒度 (可选: 1m, 2m, 5m, 15m, 30m, 60m, 90m, 1h, 1d, 5d, 1wk, 1mo, 3mo)
  --output      输出 CSV 文件名 (可选，默认自动生成)
  --filter-trading-hours  是否过滤交易时段 (仅保留美股 9:30-16:00，默认 False)
  --timezone    时区转换 (如: America/New_York, Asia/Shanghai，默认不转换)

注意事项:
  1. Yahoo Finance 对分钟级别 (1m, 2m, 5m 等) 数据有历史跨度限制，通常只能下载近期数据
  2. 并非所有 interval 都支持所有标的，如果下载失败请尝试其他粒度
  3. 4h 等非标准 interval 可能不被支持，建议使用 1h 后自行重采样
  4. 加密货币 (如 BTC-USD) 是 24/7 交易，filter-trading-hours 参数对其无意义

示例:
  # 下载特斯拉 2024 年的日线数据
  python download_market_data.py --ticker TSLA --start 2024-01-01 --end 2024-12-31 --interval 1d

  # 下载比特币近 60 天的 1 小时线数据
  python download_market_data.py --ticker BTC-USD --period 60d --interval 1h

  # 下载苹果股票近 30 天的 15 分钟线，过滤交易时段，转换为纽约时区
  python download_market_data.py --ticker AAPL --period 30d --interval 15m --filter-trading-hours --timezone America/New_York

作者: AI Assistant
日期: 2026-07-29
版本: 1.0.0
"""

import argparse
import sys
from datetime import datetime
from pathlib import Path

import yfinance as yf
import pandas as pd


def download_and_save(
  ticker,
  start=None,
  end=None,
  period=None,
  interval="1d",
  output=None,
  filter_trading_hours=False,
  timezone=None,
  auto_adjust=True,
  verbose=True,
):
  """
  下载指定标的的历史数据并保存为 CSV 文件

  参数:
      ticker (str): 股票或加密货币代码
      start (str): 开始日期，格式 YYYY-MM-DD
      end (str): 结束日期，格式 YYYY-MM-DD
      period (str): 时间周期 (如 '60d', '1y')
      interval (str): 数据粒度 (默认 '1d')
      output (str): 输出文件路径，None 则自动生成
      filter_trading_hours (bool): 是否过滤交易时段 (9:30-16:00)
      timezone (str): 时区转换目标 (如 'America/New_York')
      auto_adjust (bool): 是否自动调整价格 (默认 True)
      verbose (bool): 是否打印详细信息 (默认 True)

  返回:
      DataFrame: 下载的数据，如果失败则返回 None
  """

  # 参数校验
  if not ticker:
    print("错误: ticker 参数不能为空")
    return None

  if (start or end) and period:
    print("错误: start/end 与 period 参数不能同时使用，请选择其一")
    return None

  if (start and not end) or (end and not start):
    print("错误: start 和 end 必须同时指定")
    return None

  # 验证 interval 是否为常见的有效值
  valid_intervals = [
    "1m",
    "2m",
    "5m",
    "15m",
    "30m",
    "60m",
    "90m",
    "1h",
    "1d",
    "5d",
    "1wk",
    "1mo",
    "3mo",
  ]
  if interval not in valid_intervals:
    print(f"警告: interval '{interval}' 可能不被 yfinance 支持")
    print(f"常见有效值: {', '.join(valid_intervals)}")

  try:
    # 下载数据
    if verbose:
      print(f"开始下载 {ticker} 数据...")
      if start and end:
        print(f"  时间范围: {start} 至 {end}")
      elif period:
        print(f"  时间周期: {period}")
      print(f"  数据粒度: {interval}")

    # 使用 yf.download 而非 Ticker().history，以便更好地控制参数
    if start and end:
      df = yf.download(
        ticker,
        start=start,
        end=end,
        interval=interval,
        auto_adjust=auto_adjust,
        progress=verbose,
      )
    else:
      df = yf.download(
        ticker,
        period=period if period else "1mo",
        interval=interval,
        auto_adjust=auto_adjust,
        progress=verbose,
      )

    # 检查下载结果
    if df is None or df.empty:
      print(f"错误: 下载失败或无数据返回，请检查参数是否正确")
      print(f"  - ticker: {ticker}")
      print(f"  - start: {start}, end: {end}, period: {period}")
      print(f"  - interval: {interval}")
      return None

    if verbose:
      print(f"下载成功，共 {len(df)} 条数据")

    # 处理多层列索引 (MultiIndex)，拍平为单层
    if isinstance(df.columns, pd.MultiIndex):
      df.columns = [c[0] if isinstance(c, tuple) else c for c in df.columns]

    # 时区处理
    if timezone:
      if df.index.tz is None:
        print(f"警告: 数据索引没有时区信息，无法转换至 {timezone}")
      else:
        if verbose:
          print(f"转换时区至: {timezone}")
        df.index = df.index.tz_convert(timezone)

    # 过滤交易时段 (仅适用于带时间的索引)
    if filter_trading_hours:
      if interval in ["1d", "5d", "1wk", "1mo", "3mo"]:
        print("警告: 日线或更长周期的数据不适合过滤交易时段，已跳过")
      elif df.index.tz is None:
        print("警告: 数据索引没有时区信息，无法过滤交易时段")
      else:
        original_len = len(df)
        df = df.between_time("09:30", "15:59")  # 不包含 16:00
        if verbose:
          print(f"过滤交易时段: 保留 {len(df)}/{original_len} 条数据")

    # 重置索引，将 Datetime/Date 从索引变为普通列
    df = df.reset_index()

    # 统一列名：将首列重命名为 'datetime'
    first_col = df.columns[0]
    if first_col in ["Date", "Datetime", "index"]:
      df = df.rename(columns={first_col: "datetime"})

    # 标准化其他列名为小写
    column_mapping = {
      "Open": "open",
      "High": "high",
      "Low": "low",
      "Close": "close",
      "Volume": "volume",
      "Adj Close": "adj_close",  # 保留复权价格列
    }
    df = df.rename(columns=column_mapping)

    # 格式化 datetime 列为字符串 (移除时区信息)
    if "datetime" in df.columns:
      if pd.api.types.is_datetime64_any_dtype(df["datetime"]):
        # 如果有时区信息，先移除
        if hasattr(df["datetime"].dt, "tz") and df["datetime"].dt.tz is not None:
          df["datetime"] = df["datetime"].dt.tz_localize(None)
        df["datetime"] = df["datetime"].dt.strftime("%Y-%m-%d %H:%M:%S")

    # 选择输出列 (保留 adj_close 如果存在)
    available_cols = ["datetime", "open", "high", "low", "close", "volume"]
    if "adj_close" in df.columns and not auto_adjust:
      available_cols.append("adj_close")

    df = df[[col for col in available_cols if col in df.columns]]

    # 生成输出文件名
    if output is None:
      # 自动生成文件名: TICKER_START_END_INTERVAL.csv 或 TICKER_PERIOD_INTERVAL.csv
      if start and end:
        output = f"{ticker}_{start}_{end}_{interval}.csv"
      else:
        output = f"{ticker}_{period}_{interval}.csv"
      output = output.replace("/", "-")  # 处理加密货币的斜杠

    # 保存 CSV
    output_path = Path(output)
    df.to_csv(output_path, index=False)

    if verbose:
      print(f"✓ 数据已保存至: {output_path.absolute()}")
      print(f"✓ 文件大小: {output_path.stat().st_size / 1024:.2f} KB")
      print(f"\n前 10 行数据预览:")
      print(df.head(10).to_string(index=False))

    return df

  except Exception as e:
    print(f"错误: 下载或处理数据时发生异常")
    print(f"  异常类型: {type(e).__name__}")
    print(f"  异常信息: {str(e)}")
    return None


def main():
  """命令行入口函数"""
  parser = argparse.ArgumentParser(
    description="从 Yahoo Finance 下载股票/加密货币历史数据",
    formatter_class=argparse.RawDescriptionHelpFormatter,
    epilog="""
示例用法:
  %(prog)s --ticker TSLA --start 2024-01-01 --end 2024-12-31 --interval 1d
  %(prog)s --ticker BTC-USD --period 60d --interval 1h --output btc_hourly.csv
  %(prog)s --ticker AAPL --period 30d --interval 15m --filter-trading-hours --timezone America/New_York
        """,
  )

  parser.add_argument(
    "--ticker",
    type=str,
    required=True,
    help="股票代码或加密货币代码 (如: TSLA, BTC-USD)",
  )

  parser.add_argument("--start", type=str, help="开始日期，格式: YYYY-MM-DD")

  parser.add_argument("--end", type=str, help="结束日期，格式: YYYY-MM-DD")

  parser.add_argument("--period", type=str, help="时间周期 (如: 1d, 1mo, 1y, max)")

  parser.add_argument("--interval", type=str, default="1d", help="数据粒度 (默认: 1d)")

  parser.add_argument("--output", type=str, help="输出文件路径 (默认自动生成)")

  parser.add_argument(
    "--filter-trading-hours",
    action="store_true",
    help="过滤交易时段 (仅保留 9:30-16:00)",
  )

  parser.add_argument(
    "--timezone", type=str, help="时区转换目标 (如: America/New_York)"
  )

  parser.add_argument(
    "--no-auto-adjust", action="store_true", help="不自动调整价格 (保留原始价格)"
  )

  parser.add_argument("--quiet", action="store_true", help="静默模式，减少输出信息")

  args = parser.parse_args()

  # 调用下载函数
  result = download_and_save(
    ticker=args.ticker,
    start=args.start,
    end=args.end,
    period=args.period,
    interval=args.interval,
    output=args.output,
    filter_trading_hours=args.filter_trading_hours,
    timezone=args.timezone,
    auto_adjust=not args.no_auto_adjust,
    verbose=not args.quiet,
  )

  # 根据结果设置退出码
  sys.exit(0 if result is not None else 1)


if __name__ == "__main__":
  main()
