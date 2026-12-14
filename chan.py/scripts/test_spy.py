import yfinance as yf
import pandas as pd
from datetime import datetime, timedelta

print("yfinance version:", yf.__version__)

def test(label, **kwargs):
    print(f"\n=== {label}: {kwargs} ===")
    try:
        df = yf.download("SPY", progress=False, auto_adjust=False, **kwargs)
        if isinstance(df.columns, pd.MultiIndex):
            df.columns = df.columns.get_level_values(0)
        print("rows:", len(df))
        if not df.empty:
            print(df.head(2))
            print(df.tail(2))
    except Exception as e:
        print("ERROR:", repr(e))

# 1. 日线(最基础,用来确认网络和库本身是否正常)
test("1d / 1 month", period="1mo", interval="1d")

# 2. 15 分钟线,用 period(推荐方式)
test("15m / 5 days", period="5d", interval="15m")
test("15m / 59 days", period="59d", interval="15m")

# 3. 15 分钟线,用 start(你的 kline_store 很可能是这种)
start_ok = (datetime.now() - timedelta(days=30)).strftime("%Y-%m-%d")
start_bad = (datetime.now() - timedelta(days=90)).strftime("%Y-%m-%d")
test("15m / start 30 days ago (should work)", start=start_ok, interval="15m")
test("15m / start 90 days ago (expected to fail)", start=start_bad, interval="15m")

# 4. 用 Ticker.history 再试一次
print("\n=== Ticker.history 15m 5d ===")
try:
    h = yf.Ticker("SPY").history(period="5d", interval="15m")
    print("rows:", len(h))
    print(h.tail(2))
except Exception as e:
    print("ERROR:", repr(e))
