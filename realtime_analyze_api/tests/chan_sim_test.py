#!/usr/bin/env python3
"""
chan_sim_test.py —— 用 QQQ 真实的 12/11 离线数据，造一串“随时间变化”的快照来测试推送和规则。

不改任何服务代码，只是一个独立脚本：
  1. 把离线结果（笔、买卖点、K 线）嵌在脚本里，按 3 分钟一根还原“每个时刻引擎会看到什么”：
       - 最后一笔未确认，下一笔要等“终点之后再过 N 根 K 线”才确认（--lag-bars，默认 4 根 = 12 分钟）；
       - 买卖点在笔的终点出现时是未确认(预警阶段)，笔确认后才变成已确认；
       - 另外人为加 2 个会消失的买卖点：一个出现 2 次后消失（应触发 预警 -> 撤销），
         一个只出现 1 次就消失（应当静默）。
  2. 依次 POST 到本机的 realtime-analyze-api 的 /ingest。
注意：它测的是“规则 + 推送 + 数据库”，不是缠论引擎；快照是按规则推演出来的，不是引擎算的。

用法（在 /root/tools/realtime_analyze_api 目录，用项目的虚拟环境）：
  .venv/bin/python chan_sim_test.py --local          # 只在本地推演，打印“会发什么”，不发请求、不连数据库
  .venv/bin/python chan_sim_test.py --allow-telegram # 真的发送（Telegram 已开启时需要这个参数）
  .venv/bin/python chan_sim_test.py --cleanup        # 测完删除这个测试代码在数据库里的数据

默认测试代码是 QQQTEST（不会碰真实的 QQQ）。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

DATA = json.loads(r'''{"source":"QQQ 3m 离线结果（api_response_cache，截至 2026/12/11 15:57）","klines":[{"time":"2026/12/11 09:30","open":635.03,"high":635.62,"low":633.24,"close":633.84,"volume":3936364.0},{"time":"2026/12/11 09:33","open":633.92,"high":636.58,"low":633.66,"close":634.68,"volume":882276.0},{"time":"2026/12/11 09:36","open":634.68,"high":635.23,"low":631.8,"close":632.94,"volume":761246.0},{"time":"2026/12/11 09:39","open":632.88,"high":633.78,"low":631.78,"close":632.4,"volume":667834.0},{"time":"2026/12/11 09:42","open":632.35,"high":634.04,"low":632.26,"close":633.07,"volume":617806.0},{"time":"2026/12/11 09:45","open":632.93,"high":633.77,"low":632.1,"close":633.55,"volume":793650.0},{"time":"2026/12/11 09:48","open":633.44,"high":635.79,"low":632.52,"close":634.64,"volume":752879.0},{"time":"2026/12/11 09:51","open":634.65,"high":636.34,"low":634.42,"close":634.8,"volume":462431.0},{"time":"2026/12/11 09:54","open":634.87,"high":635.92,"low":634.67,"close":635.02,"volume":432428.0},{"time":"2026/12/11 09:57","open":635.01,"high":635.55,"low":632.07,"close":632.34,"volume":502394.0},{"time":"2026/12/11 10:00","open":632.37,"high":633.91,"low":631.67,"close":632.97,"volume":678066.0},{"time":"2026/12/11 10:03","open":632.98,"high":635.33,"low":632.98,"close":634.4,"volume":515200.0},{"time":"2026/12/11 10:06","open":634.4,"high":635.0,"low":633.76,"close":634.7,"volume":356103.0},{"time":"2026/12/11 10:09","open":634.69,"high":635.5,"low":634.31,"close":634.56,"volume":310133.0},{"time":"2026/12/11 10:12","open":634.5,"high":636.83,"low":634.5,"close":635.09,"volume":578751.0},{"time":"2026/12/11 10:15","open":635.19,"high":635.33,"low":633.7,"close":634.42,"volume":294657.0},{"time":"2026/12/11 10:18","open":634.47,"high":634.9,"low":633.2,"close":634.73,"volume":246589.0},{"time":"2026/12/11 10:21","open":634.81,"high":637.15,"low":634.53,"close":636.93,"volume":426525.0},{"time":"2026/12/11 10:24","open":636.95,"high":637.77,"low":636.6,"close":637.16,"volume":472611.0},{"time":"2026/12/11 10:27","open":637.1,"high":637.8,"low":636.23,"close":637.05,"volume":423124.0},{"time":"2026/12/11 10:30","open":636.91,"high":639.55,"low":636.89,"close":639.27,"volume":541381.0},{"time":"2026/12/11 10:33","open":639.24,"high":639.29,"low":637.65,"close":638.24,"volume":417756.0},{"time":"2026/12/11 10:36","open":638.22,"high":638.25,"low":636.99,"close":637.26,"volume":446718.0},{"time":"2026/12/11 10:39","open":637.29,"high":638.91,"low":637.14,"close":638.88,"volume":263827.0},{"time":"2026/12/11 10:42","open":638.87,"high":638.97,"low":637.21,"close":637.8,"volume":293343.0},{"time":"2026/12/11 10:45","open":637.86,"high":638.91,"low":637.86,"close":638.77,"volume":267485.0},{"time":"2026/12/11 10:48","open":638.77,"high":638.81,"low":638.03,"close":638.55,"volume":201987.0},{"time":"2026/12/11 10:51","open":638.57,"high":639.61,"low":638.57,"close":639.13,"volume":295147.0},{"time":"2026/12/11 10:54","open":639.14,"high":640.69,"low":639.1,"close":639.91,"volume":627899.0},{"time":"2026/12/11 10:57","open":639.88,"high":640.44,"low":639.22,"close":640.21,"volume":520569.0},{"time":"2026/12/11 11:00","open":640.24,"high":640.88,"low":639.83,"close":640.28,"volume":427527.0},{"time":"2026/12/11 11:03","open":640.24,"high":640.53,"low":638.94,"close":639.65,"volume":907358.0},{"time":"2026/12/11 11:06","open":639.66,"high":640.62,"low":639.24,"close":640.38,"volume":259213.0},{"time":"2026/12/11 11:09","open":640.43,"high":640.92,"low":640.23,"close":640.23,"volume":269747.0},{"time":"2026/12/11 11:12","open":640.24,"high":640.62,"low":640.01,"close":640.03,"volume":268859.0},{"time":"2026/12/11 11:15","open":640.04,"high":641.42,"low":639.93,"close":641.41,"volume":307469.0},{"time":"2026/12/11 11:18","open":641.46,"high":641.87,"low":641.07,"close":641.81,"volume":332476.0},{"time":"2026/12/11 11:21","open":641.86,"high":643.28,"low":641.7,"close":643.0,"volume":472170.0},{"time":"2026/12/11 11:24","open":643.08,"high":643.56,"low":642.8,"close":643.23,"volume":345665.0},{"time":"2026/12/11 11:27","open":643.2,"high":643.95,"low":643.05,"close":643.54,"volume":371977.0},{"time":"2026/12/11 11:30","open":643.52,"high":645.08,"low":643.35,"close":644.79,"volume":594588.0},{"time":"2026/12/11 11:33","open":644.83,"high":645.28,"low":644.02,"close":644.29,"volume":555342.0},{"time":"2026/12/11 11:36","open":644.33,"high":644.65,"low":643.66,"close":643.84,"volume":300501.0},{"time":"2026/12/11 11:39","open":643.84,"high":643.98,"low":642.63,"close":642.94,"volume":362312.0},{"time":"2026/12/11 11:42","open":642.92,"high":642.92,"low":642.2,"close":642.51,"volume":295505.0},{"time":"2026/12/11 11:45","open":642.51,"high":642.63,"low":641.04,"close":641.1,"volume":539648.0},{"time":"2026/12/11 11:48","open":641.11,"high":641.74,"low":640.86,"close":641.12,"volume":377411.0},{"time":"2026/12/11 11:51","open":641.12,"high":642.4,"low":640.84,"close":641.76,"volume":293970.0},{"time":"2026/12/11 11:54","open":641.76,"high":643.05,"low":641.69,"close":642.34,"volume":260586.0},{"time":"2026/12/11 11:57","open":642.29,"high":642.59,"low":642.11,"close":642.54,"volume":263150.0},{"time":"2026/12/11 12:00","open":642.51,"high":642.77,"low":641.51,"close":642.15,"volume":222041.0},{"time":"2026/12/11 12:03","open":642.23,"high":643.3,"low":642.09,"close":642.27,"volume":351117.0},{"time":"2026/12/11 12:06","open":642.33,"high":643.21,"low":642.02,"close":643.09,"volume":185283.0},{"time":"2026/12/11 12:09","open":643.08,"high":644.15,"low":643.0,"close":643.61,"volume":288985.0},{"time":"2026/12/11 12:12","open":643.59,"high":643.75,"low":643.21,"close":643.25,"volume":155527.0},{"time":"2026/12/11 12:15","open":643.29,"high":643.63,"low":642.54,"close":642.91,"volume":326763.0},{"time":"2026/12/11 12:18","open":642.91,"high":642.94,"low":642.2,"close":642.51,"volume":149290.0},{"time":"2026/12/11 12:21","open":642.5,"high":642.57,"low":641.82,"close":642.05,"volume":152297.0},{"time":"2026/12/11 12:24","open":642.04,"high":642.08,"low":641.37,"close":641.77,"volume":166974.0},{"time":"2026/12/11 12:27","open":641.73,"high":642.37,"low":641.59,"close":642.22,"volume":295667.0},{"time":"2026/12/11 12:30","open":642.19,"high":643.01,"low":642.04,"close":642.51,"volume":152959.0},{"time":"2026/12/11 12:33","open":642.53,"high":642.95,"low":642.39,"close":642.58,"volume":115913.0},{"time":"2026/12/11 12:36","open":642.54,"high":642.67,"low":642.07,"close":642.28,"volume":182770.0},{"time":"2026/12/11 12:39","open":642.32,"high":642.97,"low":642.07,"close":642.61,"volume":261287.0},{"time":"2026/12/11 12:42","open":642.61,"high":643.4,"low":642.34,"close":643.33,"volume":174483.0},{"time":"2026/12/11 12:45","open":643.27,"high":643.5,"low":642.43,"close":642.93,"volume":428156.0},{"time":"2026/12/11 12:48","open":642.95,"high":643.37,"low":642.78,"close":643.13,"volume":110623.0},{"time":"2026/12/11 12:51","open":643.2,"high":643.88,"low":643.18,"close":643.7,"volume":183579.0},{"time":"2026/12/11 12:54","open":643.71,"high":643.94,"low":643.4,"close":643.75,"volume":153958.0},{"time":"2026/12/11 12:57","open":643.71,"high":643.71,"low":643.16,"close":643.67,"volume":114472.0},{"time":"2026/12/11 13:00","open":643.63,"high":643.9,"low":642.99,"close":643.35,"volume":145419.0},{"time":"2026/12/11 13:03","open":643.37,"high":643.56,"low":643.06,"close":643.14,"volume":97377.0},{"time":"2026/12/11 13:06","open":643.1,"high":643.53,"low":642.91,"close":643.44,"volume":117134.0},{"time":"2026/12/11 13:09","open":643.43,"high":644.27,"low":643.39,"close":644.07,"volume":196247.0},{"time":"2026/12/11 13:12","open":644.03,"high":644.34,"low":643.91,"close":644.1,"volume":131490.0},{"time":"2026/12/11 13:15","open":644.07,"high":644.07,"low":643.09,"close":643.33,"volume":253537.0},{"time":"2026/12/11 13:18","open":643.38,"high":643.43,"low":642.95,"close":643.2,"volume":94476.0},{"time":"2026/12/11 13:21","open":643.19,"high":643.2,"low":642.63,"close":642.99,"volume":148139.0},{"time":"2026/12/11 13:24","open":642.96,"high":643.87,"low":642.94,"close":643.77,"volume":248594.0},{"time":"2026/12/11 13:27","open":643.75,"high":643.83,"low":643.07,"close":643.23,"volume":108846.0},{"time":"2026/12/11 13:30","open":643.23,"high":643.88,"low":643.14,"close":643.65,"volume":97262.0},{"time":"2026/12/11 13:33","open":643.63,"high":643.97,"low":643.57,"close":643.88,"volume":61934.0},{"time":"2026/12/11 13:36","open":643.86,"high":644.28,"low":643.75,"close":643.76,"volume":144517.0},{"time":"2026/12/11 13:39","open":643.74,"high":643.92,"low":643.56,"close":643.72,"volume":96294.0},{"time":"2026/12/11 13:42","open":643.71,"high":643.98,"low":643.5,"close":643.98,"volume":69243.0},{"time":"2026/12/11 13:45","open":643.94,"high":644.16,"low":643.63,"close":643.86,"volume":68887.0},{"time":"2026/12/11 13:48","open":643.84,"high":644.15,"low":643.64,"close":643.78,"volume":68826.0},{"time":"2026/12/11 13:51","open":643.8,"high":644.05,"low":643.54,"close":643.62,"volume":216811.0},{"time":"2026/12/11 13:54","open":643.6,"high":643.71,"low":642.89,"close":643.0,"volume":135918.0},{"time":"2026/12/11 13:57","open":643.02,"high":643.16,"low":642.81,"close":643.05,"volume":245963.0},{"time":"2026/12/11 14:00","open":643.0,"high":643.02,"low":642.41,"close":642.78,"volume":201077.0},{"time":"2026/12/11 14:03","open":642.75,"high":642.78,"low":642.24,"close":642.4,"volume":348064.0},{"time":"2026/12/11 14:06","open":642.44,"high":642.44,"low":641.85,"close":642.07,"volume":240663.0},{"time":"2026/12/11 14:09","open":642.05,"high":642.23,"low":641.46,"close":641.97,"volume":318939.0},{"time":"2026/12/11 14:12","open":641.91,"high":642.26,"low":641.66,"close":642.12,"volume":270232.0},{"time":"2026/12/11 14:15","open":642.12,"high":642.21,"low":641.75,"close":641.89,"volume":143510.0},{"time":"2026/12/11 14:18","open":641.97,"high":642.14,"low":641.15,"close":641.29,"volume":319017.0},{"time":"2026/12/11 14:21","open":641.3,"high":641.3,"low":640.74,"close":640.85,"volume":598281.0},{"time":"2026/12/11 14:24","open":640.85,"high":641.66,"low":640.71,"close":641.63,"volume":233694.0},{"time":"2026/12/11 14:27","open":641.62,"high":642.12,"low":641.62,"close":641.79,"volume":161849.0},{"time":"2026/12/11 14:30","open":641.85,"high":642.21,"low":641.83,"close":641.96,"volume":172803.0},{"time":"2026/12/11 14:33","open":641.95,"high":642.6,"low":641.77,"close":642.32,"volume":170240.0},{"time":"2026/12/11 14:36","open":642.33,"high":642.33,"low":641.52,"close":642.07,"volume":175457.0},{"time":"2026/12/11 14:39","open":642.08,"high":642.41,"low":641.65,"close":641.8,"volume":132141.0},{"time":"2026/12/11 14:42","open":641.83,"high":642.15,"low":641.77,"close":642.01,"volume":70359.0},{"time":"2026/12/11 14:45","open":642.02,"high":642.32,"low":641.77,"close":641.99,"volume":108901.0},{"time":"2026/12/11 14:48","open":642.0,"high":642.04,"low":641.67,"close":641.86,"volume":85588.0},{"time":"2026/12/11 14:51","open":641.81,"high":642.02,"low":641.54,"close":641.6,"volume":111262.0},{"time":"2026/12/11 14:54","open":641.58,"high":641.66,"low":640.68,"close":640.87,"volume":204725.0},{"time":"2026/12/11 14:57","open":640.86,"high":641.22,"low":640.75,"close":641.13,"volume":158673.0},{"time":"2026/12/11 15:00","open":641.1,"high":641.13,"low":640.32,"close":640.53,"volume":195379.0},{"time":"2026/12/11 15:03","open":640.51,"high":640.67,"low":640.12,"close":640.23,"volume":343675.0},{"time":"2026/12/11 15:06","open":640.28,"high":640.31,"low":639.51,"close":640.12,"volume":240780.0},{"time":"2026/12/11 15:09","open":640.12,"high":640.49,"low":639.87,"close":639.99,"volume":157092.0},{"time":"2026/12/11 15:12","open":640.02,"high":640.02,"low":639.16,"close":639.23,"volume":342499.0},{"time":"2026/12/11 15:15","open":639.27,"high":639.71,"low":639.2,"close":639.39,"volume":255529.0},{"time":"2026/12/11 15:18","open":639.47,"high":640.16,"low":639.1,"close":639.89,"volume":550861.0},{"time":"2026/12/11 15:21","open":639.9,"high":640.01,"low":639.65,"close":639.75,"volume":126616.0},{"time":"2026/12/11 15:24","open":639.76,"high":639.96,"low":639.37,"close":639.46,"volume":212599.0},{"time":"2026/12/11 15:27","open":639.5,"high":639.59,"low":638.99,"close":639.08,"volume":192924.0},{"time":"2026/12/11 15:30","open":639.09,"high":640.74,"low":638.98,"close":640.74,"volume":354175.0},{"time":"2026/12/11 15:33","open":640.74,"high":641.11,"low":640.03,"close":640.54,"volume":216364.0},{"time":"2026/12/11 15:36","open":640.52,"high":641.05,"low":640.35,"close":641.05,"volume":343072.0},{"time":"2026/12/11 15:39","open":641.05,"high":641.38,"low":640.48,"close":640.95,"volume":260194.0},{"time":"2026/12/11 15:42","open":640.96,"high":641.16,"low":640.71,"close":640.85,"volume":209270.0},{"time":"2026/12/11 15:45","open":640.88,"high":640.98,"low":640.39,"close":640.53,"volume":205340.0},{"time":"2026/12/11 15:48","open":640.46,"high":641.22,"low":639.81,"close":639.89,"volume":633943.0},{"time":"2026/12/11 15:51","open":639.92,"high":640.07,"low":639.37,"close":639.51,"volume":806777.0},{"time":"2026/12/11 15:54","open":639.53,"high":641.65,"low":639.43,"close":640.6,"volume":2466840.0},{"time":"2026/12/11 15:57","open":640.6,"high":641.47,"low":639.89,"close":640.41,"volume":4033741.0}],"bis":[{"dir":"Down","begin_time":"2026/12/10 15:39","end_time":"2026/12/10 15:57","begin_price":636.39,"end_price":631.67},{"dir":"Up","begin_time":"2026/12/10 15:57","end_time":"2026/12/11 11:33","begin_price":631.67,"end_price":645.28},{"dir":"Down","begin_time":"2026/12/11 11:33","end_time":"2026/12/11 11:51","begin_price":645.28,"end_price":640.84},{"dir":"Up","begin_time":"2026/12/11 11:51","end_time":"2026/12/11 12:09","begin_price":640.84,"end_price":644.15},{"dir":"Down","begin_time":"2026/12/11 12:09","end_time":"2026/12/11 12:24","begin_price":644.15,"end_price":641.37},{"dir":"Up","begin_time":"2026/12/11 12:24","end_time":"2026/12/11 13:12","begin_price":641.37,"end_price":644.34},{"dir":"Down","begin_time":"2026/12/11 13:12","end_time":"2026/12/11 15:30","begin_price":644.34,"end_price":638.98},{"dir":"Up","begin_time":"2026/12/11 15:30","end_time":"2026/12/11 15:54","begin_price":638.98,"end_price":641.65}],"bsp":[{"bi":0,"time":"2026/12/10 15:57","price":632.42,"types":["T1"],"is_buy":true,"real_sure":true},{"bi":2,"time":"2026/12/11 11:51","price":641.76,"types":["T2","T3B"],"is_buy":true,"real_sure":true},{"bi":5,"time":"2026/12/11 13:12","price":644.1,"types":["T1"],"is_buy":false,"real_sure":true},{"bi":7,"time":"2026/12/11 15:54","price":640.6,"types":["T2"],"is_buy":false,"real_sure":false}]}''')

FMT = "%Y/%m/%d %H:%M"
DEFAULT_ENV_FILE = "/etc/default/realtime-analyze.env"
STEP = timedelta(minutes=3)


# ----------------------------------------------------------------------
# 环境变量
# ----------------------------------------------------------------------
def load_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, _, value = line.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key.strip()] = value
    return values


def load_env(env_file: str | None) -> dict[str, str]:
    env: dict[str, str] = {}
    path = Path(env_file or DEFAULT_ENV_FILE)
    if path.exists():
        env.update(load_env_file(path))
    elif env_file:
        sys.exit(f"找不到环境文件 {path}")
    for key, value in os.environ.items():  # 进程环境优先
        env.setdefault(key, value)
    return env


# ----------------------------------------------------------------------
# 推演：每个时刻引擎会看到的快照
# ----------------------------------------------------------------------
def parse(label: str) -> datetime:
    return datetime.strptime(label, FMT)


def label(moment: datetime) -> str:
    return moment.strftime(FMT)


# 人为加的会消失的买卖点：(所属笔的位置, 出现的快照偏移[以笔终点那一刻为 0], 类型)
FAKE_BSP = [
    {"bi": 3, "offsets": (0, 1), "types": ["T3A"], "note": "出现 2 次后消失 -> 预警，然后撤销"},
    {"bi": 4, "offsets": (0,), "types": ["T1"], "note": "只出现 1 次就消失 -> 静默"},
]


def build_snapshot(symbol: str, now: datetime, lag_bars: int, fake: bool, version: int) -> dict:
    klines, bis, real_bsp = DATA["klines"], DATA["bis"], DATA["bsp"]
    lag = STEP * lag_bars
    last = len(bis) - 1

    def sure_at(i: int) -> bool:
        if i == 0:
            return True
        if i == last:
            return False  # 真实数据里最后一笔就是未确认的
        return parse(bis[i]["end_time"]) + lag <= now

    bar_rows = [k for k in klines if parse(k["time"]) <= now]
    shown: list[dict] = []
    for i, b in enumerate(bis):
        if i > 0 and not sure_at(i - 1):
            break  # 上一笔还没确认，这一笔还不存在
        begin, end = parse(b["begin_time"]), parse(b["end_time"])
        if begin > now:
            break
        sure = sure_at(i)
        if sure or now >= end:
            end_label, end_price = b["end_time"], b["end_price"]
        else:  # 进行中的一笔：终点跟着最新价走（取到目前为止的最高/最低）
            since = [k for k in bar_rows if parse(k["time"]) >= max(begin, parse(klines[0]["time"]))]
            if b["dir"] == "Up":
                end_price = max([b["begin_price"], *[k["high"] for k in since]])
            else:
                end_price = min([b["begin_price"], *[k["low"] for k in since]])
            end_label = label(now)
        shown.append({
            "idx": len(shown), "dir": b["dir"], "is_sure": sure, "seg_idx": None,
            "begin_time": b["begin_time"], "end_time": end_label,
            "begin_price": b["begin_price"], "end_price": end_price,
            "begin_klu_idx": 0, "end_klu_idx": 0,
        })

    bsp_rows: list[dict] = []

    def add_bsp(bi_pos: int, time_label: str, price: float, types: list[str], is_buy: bool, sure: bool) -> None:
        bsp_rows.append({
            "idx": len(bsp_rows), "bi_idx": bi_pos, "klu_idx": 0, "time": time_label,
            "price": price, "types": types, "is_buy": is_buy, "is_sure": sure,
        })

    for r in real_bsp:
        j = r["bi"]
        if j < len(shown) and now >= parse(r["time"]):
            add_bsp(j, r["time"], r["price"], r["types"], r["is_buy"], shown[j]["is_sure"])
    if fake:
        for spec in FAKE_BSP:
            j = spec["bi"]
            if j >= len(shown) or shown[j]["is_sure"]:
                continue
            end = parse(bis[j]["end_time"])
            if any(now == end + STEP * off for off in spec["offsets"]):
                add_bsp(j, bis[j]["end_time"], bis[j]["end_price"], spec["types"], bis[j]["dir"] == "Down", False)
    bsp_rows.sort(key=lambda s: s["time"])
    for n, row in enumerate(bsp_rows):
        row["idx"] = n

    return {
        "symbol": symbol,
        "resolution": "3m",
        "version": version,
        "summary": {"raw_kline_count": len(bar_rows), "bi_count": len(shown), "zs_count": 0, "bsp_count": len(bsp_rows)},
        "raw_kline_list": [{"idx": n, **k} for n, k in enumerate(bar_rows)],
        "bi_list": shown,
        "zs_list": [],
        "bsp_list": bsp_rows,
    }


def build_series(args) -> list[tuple[datetime, dict]]:
    day = parse(DATA["klines"][0]["time"]).date()
    start = datetime.combine(day, datetime.strptime(args.start, "%H:%M").time())
    end = datetime.combine(day, datetime.strptime(args.end, "%H:%M").time())
    times = [parse(k["time"]) for k in DATA["klines"] if start <= parse(k["time"]) <= end]
    if not times:
        sys.exit("时间范围内没有 K 线（范围需在 09:30–15:57 之间）")
    return [
        (t, build_snapshot(args.symbol, t, args.lag_bars, not args.no_fake, n + 1))
        for n, t in enumerate(times)
    ]


# ----------------------------------------------------------------------
# 本地推演：用服务自己的规则代码，看“会发什么”
# ----------------------------------------------------------------------
def simulate_local(series, env):
    try:
        from realtime_analyze_api.config import load_settings
        from realtime_analyze_api.rules import RuleConfig
        from realtime_analyze_api.snapshot import trim_snapshot
        from realtime_analyze_api.store_mem import MemStore
    except ImportError:
        return None
    settings = load_settings(env)
    cfg = RuleConfig(
        source="sim", warn_confirm_pushes=settings.warn_confirm_pushes, stale_minutes=settings.stale_minutes,
        resync_gap_minutes=settings.resync_gap_minutes, prefix=settings.message_prefix, extra_tz=settings.display_extra_tz,
    )
    store = MemStore()
    clock = datetime(2026, 12, 14, 15, 0, tzinfo=timezone.utc)
    timeline = []
    for t, raw in series:
        before = len(store.notifications)
        store.run(trim_snapshot(raw), cfg, clock)
        clock += STEP
        timeline.extend((t, n) for n in store.notifications[before:])
    return timeline


def print_timeline(timeline, full: bool) -> None:
    for t, note in timeline:
        mark = "会发送" if note.status == "would_send" else f"跳过({note.skip_reason})"
        print(f"  [{t.strftime('%H:%M')}] {note.ntype:9s} {mark}")
        if full:
            print("      " + note.text.replace("\n", "\n      "))
    sent = [n for _t, n in timeline if n.status == "would_send"]
    kinds = {k: sum(1 for n in sent if n.ntype == k) for k in ("confirmed", "warning", "cancelled")}
    print(f"  合计：会发送 {len(sent)} 条（确认 {kinds['confirmed']}、预警 {kinds['warning']}、撤销 {kinds['cancelled']}）")


# ----------------------------------------------------------------------
def cmd_cleanup(env: dict[str, str], symbol: str) -> int:
    if not symbol.upper().endswith("TEST"):
        print(f"拒绝清理：为防止误删真实数据，--cleanup 只允许以 TEST 结尾的测试代码（当前 {symbol}）。")
        return 2
    import psycopg

    with psycopg.connect(env["DATABASE_URL"], connect_timeout=10, autocommit=True, prepare_threshold=None) as conn:
        notes = conn.execute(
            "SELECT count(*) FROM ra_notification WHERE event_id IN (SELECT id FROM ra_event WHERE symbol = %s)", (symbol,)
        ).fetchone()[0]
        events = conn.execute("DELETE FROM ra_event WHERE symbol = %s", (symbol,)).rowcount
        snaps = conn.execute("DELETE FROM ra_snapshot WHERE symbol = %s", (symbol,)).rowcount
        states = conn.execute("DELETE FROM ra_symbol_state WHERE symbol = %s", (symbol,)).rowcount
    print(f"已清理 {symbol}：事件 {events} 行（连带通知 {notes} 行）、快照 {snaps} 行、处理进度 {states} 行。")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--env-file", help=f"默认 {DEFAULT_ENV_FILE}")
    p.add_argument("--symbol", default="QQQTEST", help="测试代码（默认 QQQTEST，不要用真实的 QQQ）")
    p.add_argument("--from", dest="start", default="11:00", help="起始时刻 HH:MM（美东，默认 11:00）")
    p.add_argument("--to", dest="end", default="15:57", help="结束时刻 HH:MM（默认 15:57）")
    p.add_argument("--lag-bars", type=int, default=4, help="笔的终点之后再过几根 K 线才确认（默认 4）")
    p.add_argument("--no-fake", action="store_true", help="不加人为消失的买卖点，只用真实数据")
    p.add_argument("--local", action="store_true", help="只在本地推演并打印，不发请求、不连数据库")
    p.add_argument("--url", help="默认 http://127.0.0.1:<LISTEN_PORT>")
    p.add_argument("--delay", type=float, default=0.0, help="每份快照之间等待的秒数（默认 0）")
    p.add_argument("--allow-telegram", action="store_true", help="服务已开启 Telegram 时，确认允许真实发送")
    p.add_argument("--yes", action="store_true", help="跳过发送前的确认提问")
    p.add_argument("--cleanup", action="store_true", help="删除该测试代码在数据库里的数据后退出")
    args = p.parse_args()

    env = load_env(args.env_file)
    if args.cleanup:
        return cmd_cleanup(env, args.symbol)

    series = build_series(args)
    print(f"测试代码 {args.symbol}｜{len(series)} 份快照｜美东 {series[0][0]:%H:%M} → {series[-1][0]:%H:%M}｜"
          f"确认延迟 {args.lag_bars} 根｜人为消失的买卖点：{'无' if args.no_fake else '2 个'}")

    timeline = simulate_local(series, env)
    if timeline is None:
        print("（没找到 realtime_analyze_api 包，无法本地推演；请用项目的 .venv/bin/python 运行）")
    else:
        print("\n本地推演（用服务的规则代码，不发送）预期结果：")
        print_timeline(timeline, full=args.local)
    if args.local:
        return 0

    import httpx

    base = args.url or f"http://127.0.0.1:{env.get('LISTEN_PORT') or 8005}"
    secret = env.get("ANALYZE_SHARED_SECRET", "")
    if not secret or "CHANGE_ME" in secret:
        sys.exit("ANALYZE_SHARED_SECRET 未设置或仍是占位值")
    headers = {"Authorization": f"Bearer {secret}"}
    health = httpx.get(f"{base}/health", timeout=10).json()
    print(f"\n服务：{health.get('server_id')}  db={health.get('db')}  telegram_enabled={health.get('telegram_enabled')}  "
          f"discord_enabled={health.get('discord_enabled')}")
    if health.get("telegram_enabled") or health.get("discord_enabled"):
        expected = sum(1 for _t, n in (timeline or []) if n.status == "would_send")
        if not args.allow_telegram:
            print(f"拒绝执行：服务已开启 Telegram / Discord，预计会发送约 {expected} 条真实消息。确认要发请加 --allow-telegram。")
            return 2
        if not args.yes and input(f"将向 Telegram / Discord 发送约 {expected} 条消息，继续？[y/N] ").strip().lower() != "y":
            print("已取消。")
            return 1

    notes_total = 0
    for n, (t, raw) in enumerate(series, 1):
        response = httpx.post(f"{base}/ingest", json=raw, headers=headers, timeout=60)
        if response.status_code != 200:
            print(f"\n[{t:%H:%M}] HTTP {response.status_code}：{response.text[:200]}")
            return 1
        body = response.json()
        notes = [f"{x['ntype']}/{x['status']}" for x in body.get("notifications", [])]
        notes_total += len(notes)
        if notes or body.get("new_events") or body.get("updated_events"):
            print(f"[{t:%H:%M}] ({n}/{len(series)}) 模式={body.get('mode')} 新事件={body.get('new_events')} "
                  f"更新={body.get('updated_events')} 通知={notes}")
        else:
            print(f"[{t:%H:%M}] ({n}/{len(series)}) 模式={body.get('mode')} 无变化", end="\r")
        if args.delay:
            time.sleep(args.delay)
    print(f"\n完成：共发送 {len(series)} 份快照，产生 {notes_total} 条通知记录。")
    print(f"\n查看记录：select n.id, n.ntype, n.status, left(n.text, 40) from ra_notification n "
          f"join ra_event e on e.id = n.event_id where e.symbol = '{args.symbol}' order by n.id;")
    print(f"测完清理：.venv/bin/python chan_sim_test.py --cleanup --symbol {args.symbol}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
