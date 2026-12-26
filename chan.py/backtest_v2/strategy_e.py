# -*- coding: utf-8 -*-
"""E 组：D + 分档离场（硬止损 broker / 环境转空 / 结构卖点+跌破蓝下沿 / 否决位置向下笔）。"""
from .pipeline import run_pipeline
def run_group_e(code, timeframe, df, config=None, events=None):
    return run_pipeline(code, timeframe, df, "E", config, events)
