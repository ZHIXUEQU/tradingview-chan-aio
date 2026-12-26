# -*- coding: utf-8 -*-
"""环境层 v8：蓝黄梯子+MA 三档分级（方案v2第3节）。"""
from __future__ import annotations
import pandas as pd
from .strategy_b_v8 import prepare_indicators

def classify_environment(df: pd.DataFrame, chase_pct: float = 0.03) -> pd.DataFrame:
    data = prepare_indicators(df)
    data["yellow_slope_up"] = data["yellow_lower"] > data["yellow_lower"].shift(5)
    data["ma_bull"] = (data["ma55"] >= data["ma60"]) & (data["ma60"] >= data["ma65"])
    data["ma_rising"] = (data["ma55"] > data["ma55"].shift(1)) & (data["ma60"] > data["ma60"].shift(1)) & (data["ma65"] > data["ma65"].shift(1))
    data["ma120_down"] = data["ma120"] < data["ma120"].shift(5)
    data["chase_far"] = data["close"] > data["blue_upper"] * (1 + chase_pct)
    grades, reasons = [], []
    for _, r in data.iterrows():
        if bool(r["blue_below_yellow"]) or (pd.notna(r["ma120"]) and r["close"] < r["ma120"] and bool(r["ma120_down"])):
            grades.append("bear"); reasons.append("blue_below_yellow_or_below_ma120_down")
        elif bool(r["blue_over_yellow"]) and bool(r["yellow_slope_up"]) and (bool(r["ma_bull"]) or bool(r["ma_rising"])):
            grades.append("bull"); reasons.append("blue_over_yellow_yellow_up_ma_ok")
        else:
            grades.append("neutral"); reasons.append("tangled_or_yellow_flat")
    data["env_grade"] = grades
    data["env_reason"] = reasons
    return data
