# -*- coding: utf-8 -*-
"""D 组：C + 质量分级/否决/盈亏比（C级单独统计）。"""
from .pipeline import run_pipeline
def run_group_d(code, timeframe, df, config=None, events=None):
    return run_pipeline(code, timeframe, df, "D", config, events)
