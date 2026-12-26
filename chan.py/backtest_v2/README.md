# backtest_v2（期一 A/B + 期二 C/D/E 流水线 + 期二F v8为主）

统一回测骨架，手动脚本触发，不依赖每日调度，不改现有策略/前端/接口。
未来 C/D/E 对照组与 dry-run 都复用这里的成交与统计口径；
`user_strategy_*` 目录在新体系验证后可删除。

## 手动运行

在 `chan.py/` 目录下（与 `run_v7_bi.py` / `run_v8_byma.py` 相同习惯）：

```bash
# 默认 15 只（去YINN/YANG）、ALL 六组、1H+2H+30M（期二 2H 默认打开）
python -m backtest_v2.run_baseline
# 只跑 C/D/E
python -m backtest_v2.run_baseline --groups C,D,E --timeframes 1H,2H

# F 组（v8 为主 + 三项辅助全开）与单项变体定位增量
python -m backtest_v2.run_baseline --groups B,F --timeframes 2H,1H
python -m backtest_v2.run_baseline --groups B,F --f-variants F,F1,F2,F3,F12,F13,F23 --timeframes 2H,1H
# F1 窗口内无笔确认改为放弃（默认不丢、只延迟）
python -m backtest_v2.run_baseline --groups F --f1-drop --f1-window 5

# 复现期一 A 组口径（见下「口径版本」）
python -m backtest_v2.run_baseline --groups A --legacy-anchor --timeframes 1H

# 指定代码/周期/组别/区间
python -m backtest_v2.run_baseline --groups A --symbols TSLA,NVDA,QQQ \
    --timeframes 1H --start 2023-07-01 --end 2026-12-25

# 也可以直接跑脚本文件
python backtest_v2/run_baseline.py --groups B --symbols QQQ --timeframes 30M

# 启用 2H（默认不启用，未启用时传了 2H 会被跳过）
python -m backtest_v2.run_baseline --timeframes 30M,1H,2H --enable-2h

# 跑前先更新 kline 表（默认只读现有数据，不更新）
python -m backtest_v2.run_baseline --ensure-data
```

参数：`--groups`（A,B,C,D,E,F,ALL）、`--f-variants`（F,F1,F2,F3,F12,F13,F23）、
`--f1-window`、`--f1-drop`、`--legacy-anchor`、`--symbols`（默认 15 只）、
`--timeframes`、`--enable-2h/--disable-2h`、`--start`、`--end`（不含）、
`--output-dir`、`--ensure-data`。

数据经 `kline_loader.load_kline_df` 读 kline 表（VPS 本地 Supabase，
连接走现有环境变量配置，本目录代码不读不写任何凭据）。
结果写到 `backtest_v2/results/`：`report_*.md`、`summary_*.csv`、
`trades_*.csv`、`signals_*.csv`、`events_*.csv`、`shadow_*.csv`（被过滤信号影子统计）（带时间戳，不覆盖旧结果）。

## 合成数据自检（不连数据库）

```bash
python -m backtest_v2.selftest_synthetic
```

验证逐根重放、事件状态机、次日开盘成交、滑点、报告生成。

## 口径（期一拍板）

- **A 组（v7 笔）**：逐根重放，买入确认 = 底分型定型（向下笔 is_sure 翻真，
  或以该底为起点的向上虚笔首次出现，取较早者），卖出镜像 = 顶分型定型。
  未确认虚笔只记预警事件不开仓。结构止损 = 底分型锚点价。
  注意向上笔本身翻真 = 顶分型定型、笔已走完，不作买入触发（只记事件）。
- **B 组（v8 梯子）**：规则与现有 v8 一致（蓝黄梯子 + MA55/60/65，
  指标复用 `shared_indicators`），信号当根收盘确认。
- **成交**：信号确认日收盘后产生，次日开盘价成交；固定 10 股、
  一代码同时一仓位；滑点普通 0.05% / 高波动 0.15%
  （TSLA COIN SOXL HOOD OKLO MRNA PLTR）；手续费 0.05% 双边。
- **止损**：止损位 = max(结构止损, 入场价×(1−5%))；距离 <1% 标记
  噪声区不拦截；收盘跌破止损位次日开盘执行，跳空额外亏损单独统计。
- **统计**：胜率/盈亏比/期望/最大回撤/在场比例/换手/确认延迟分布；
  样本内前 2/3、样本外后 1/3 分开；重点 7 只/其余/杠杆 ETF 分组。
  期末未平仓不强制平仓，单独报浮动盈亏。
- **确认延迟** = 分型定型根 − 分型极值根（信号可知时滞后几根）。

## 文件

| 文件 | 职责 |
|---|---|
| `config.py` | 统一参数与名单 |
| `events.py` | 结构事件（三时间戳）与信号数据结构 |
| `replay.py` | 逐根重放 CChan + 尾部 diff 事件状态机 |
| `broker.py` | 次日开盘成交、滑点/手续费/止损记账 |
| `strategy_a_v7.py` | A 组信号生成 |
| `strategy_b_v8.py` | B 组信号生成 |
| `environment.py` | 环境三档分级（多头/中性/空头，>3%不追） |
| `quality.py` | 中枢质量 A/B/C/否决 + 盈亏比1.5约束 |
| `pipeline.py` | C/D/E 综合决策、影子统计、分档离场 |
| `strategy_c/d/e.py` | C/D/E 组入口 |
| `strategy_f.py` | F 组：B 主体 + F1 入场微调/F2 中枢否决/F3 离场加权 |
| `report.py` | 统一统计与 Markdown 报告 |
| `run_baseline.py` | 手动入口 |
| `selftest_synthetic.py` | 合成数据自检 |

## 与旧 v7/v8 的差异

- 旧 v7 用最终笔列表倒推锚点+2 根成交、未确认笔也提示买入、无费用滑点、
  每笔独立可重叠；A 组逐根确认、次日开盘、统一费用、一仓位。
  预期 A 组成绩低于旧 v7，差值即原未来函数量。
- 旧 v8 当根收盘成交、无费用滑点、期末强制平仓；B 组次日开盘、
  计费用滑点、期末不强制平仓。

## F 组口径（期二F）

主体 = B 组 v8 开仓/离场原样，叠加三项可独立开关的辅助：
- **F1 入场微调**：B 入场信号后等向上笔起点确认（底分型定型，
  A 组 buy 触发口径；不用向上笔 is_sure 翻真，那是顶分型定型）。
  窗口 5 根内已有确认不延迟；否则等窗口内第一次确认；
  无确认默认不丢信号、延迟到窗口末根（`--f1-drop` 改为放弃+影子）。
- **F2 中枢否决**：入场贴近中枢上沿压力未突破
  （near_zg_pressure_unconfirmed_breakout）跳过本次入场，
  本轮 B 周期内不再入场，影子统计被跳过信号假设成绩。
- **F3 离场加权**：持仓中向下笔起点确认（顶分型定型）且
  触发根起 5 根内收盘跌破蓝下沿 → 提前离场
  （exit_f3_down_bi_below_blue 单独统计），本轮周期内不再入场。
主对比 F vs B（2H 主、1H 辅）；`--f-variants` 跑单项/组合定位增量。

## 口径版本（A 组期一 vs 期二差异）

- **期一（legacy）**：replay 对已确认笔的终点继续用后续快照改写，
  A 组买入锚点价 = 笔最终极值（含确认之后才出现的更低低点，
  属未来信息），结构止损更远、止损触发更少，成绩偏高
  （1H 平均 -0.053%）；anchor_time 也会晚于确认时间（时间倒挂）。
- **期二现行（frozen）**：确认根冻结终点，锚点价 = 确认时极值，
  止损更近、触发更多（1H 平均 -0.32%），无未来信息，为正式口径。
- `--legacy-anchor` 可复现期一口径做对照；报告头注明 anchor口径。
  跨期比较 A 组须同口径，组内五/六组比较不受影响。

## 期三 dry-run（B+F2 冻结规则）

2H 执行、1H 只记录；15 只每只 10 股；次日开盘虚拟成交；日报 Discord+邮件。

```bash
# 1. 建表（本地 Supabase 与云端各跑一遍，幂等；RLS 段仅云端）
psql "$DATABASE_URL" -f backtest_v2/migrations/001_dryrun_tables.sql
# 2. 手动补跑某交易日（幂等，重复跑不重复记账）
python -m backtest_v2.dryrun --date 2026-12-24
python -m backtest_v2.dryrun --no-execute   # 只扫描+日报，不成交
python -m backtest_v2.dryrun --no-notify    # 不发 Discord/邮件
# 3. 自检（内存模拟，不连数据库）
python -m backtest_v2.selftest_dryrun
```

调度接入见 SCHEDULER_PATCH.md（未直接改 daily_workflow_scheduler.py）；
sync_pg.py 清单加四张新表、去 queue/trades/positions，说明同在该文件。
