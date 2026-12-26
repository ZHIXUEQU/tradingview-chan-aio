# -*- coding: utf-8 -*-
"""C 组：环境过滤 + v7 触发，离场同 A。"""
from .pipeline import run_pipeline
def run_group_c(code, timeframe, df, config=None, events=None):
    return run_pipeline(code, timeframe, df, "C", config, events)
