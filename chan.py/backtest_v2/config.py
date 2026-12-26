# -*- coding: utf-8 -*-
"""backtest_v2 期一统一参数（2026-12-26 拍板初值）。"""
from __future__ import annotations

from dataclasses import dataclass, field

DEFAULT_SYMBOLS = [
    "AAPL", "TSLA", "NVDA", "COIN", "PLTR", "HOOD", "OKLO", "SOXL",
    "AMD", "MU", "AVGO", "ORCL", "MRNA", "QQQ", "SPY",  # 默认15只，去YINN/YANG
]
FOCUS_SYMBOLS = {"TSLA", "NVDA", "COIN", "PLTR", "QQQ", "SPY", "SOXL"}
LEVERAGED_ETF = {"SOXL", "YINN", "YANG"}
# 高波动滑点名单（YINN/YANG 不在名单，PLTR 在名单）
HIGH_VOL_SYMBOLS = {"TSLA", "COIN", "SOXL", "HOOD", "OKLO", "MRNA", "PLTR"}


@dataclass
class BacktestConfig:
    shares: int = 10
    slippage_normal: float = 0.0005      # 0.05%
    slippage_high_vol: float = 0.0015    # 0.15%
    fee_rate: float = 0.0005             # 0.05% 双边（每边各计一次）
    stop_cap_pct: float = 0.05           # 止损上限 5%
    stop_min_distance_pct: float = 0.01  # 最小止损距离 1%（期一只标记）
    enable_2h: bool = True  # 期二测试打开，试2H效果
    chase_pct: float = 0.03        # 远离蓝梯子上沿>3%不追
    rr_enabled: bool = True        # 盈亏比约束开关
    rr_min: float = 1.5            # 盈亏比下限
    # F 组辅助开关（期二F：v8为主、v7/v6辅助）
    f1_enabled: bool = True        # 入场等向上笔起点确认微调
    f1_window: int = 5             # 等待窗口（根）
    f1_drop: bool = False          # 窗口内无确认：False=不丢只延迟，True=放弃
    f2_enabled: bool = True        # 中枢上沿压力否决跳过入场
    f3_enabled: bool = True        # 向下笔确认+跌破蓝下沿提前离场
    legacy_anchor: bool = False    # True=复现期一口径（确认后终点继续改写）
    high_vol_symbols: set = field(default_factory=lambda: set(HIGH_VOL_SYMBOLS))

    def slippage_for(self, code: str) -> float:
        return self.slippage_high_vol if code.upper() in self.high_vol_symbols else self.slippage_normal
