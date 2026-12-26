# daily_workflow_scheduler 接入改动点（供 review，未直接改原文件）

目标：北京时间早上调度最后一步跑 dry-run 并发日报；三开关独立；
skip-backtest 旧开关保留兼容。以下为最小改动建议，逐处标注位置。

## 1. WorkflowConfig 新增字段（约第 126 行 skip_backtest 旁）
```python
dryrun_enabled: bool = True        # 总开关
dryrun_scan: bool = True           # 信号扫描
dryrun_notify: bool = True         # 日报 Discord+邮件
dryrun_execute: bool = False       # 虚拟成交（验证后再开）
```

## 2. 新增步骤函数（run_notify_step 之后）
```python
def run_dryrun_step(config: WorkflowConfig) -> dict:
    if not getattr(config, "dryrun_enabled", False):
        return {"skipped": True, "reason": "dryrun_enabled=False"}
    from backtest_v2.dryrun import DryRunSwitches, run_dryrun
    from datetime import date, timedelta
    target = (date.today() - timedelta(days=1)).isoformat()
    try:
        out = run_dryrun(target, switches=DryRunSwitches(
            scan=config.dryrun_scan,
            notify=config.dryrun_notify,
            execute=config.dryrun_execute))
        return {"skipped": False, "date": target,
                "scan": out["scan"], "execute": out["execute"],
                "notify": out["notify"]}
    except Exception as e:
        logger.exception("[DRYRUN] failed: %s", e)
        return {"skipped": False, "error": str(e)}
```
注意 target 日期口径：北京时间早上对应上一美股交易日；周一早上应取上周五，
建议用 kline 表最新交易日推导，勿简单减一天（节假日同理）。

## 3. run_daily_workflow 末尾接入（generate_queue_step 之后、finished_at 之前）
```python
    dryrun_result = run_dryrun_step(config)
```
并在 return dict 加 `"dryrun": dryrun_result`。
skip_backtest=True 时 dry-run 照常独立运行（与旧 backtest/notify/queue 解耦）；
若希望 skip 时也停 dry-run，把 dryrun_enabled 一并关。

## 4. 命令行参数（argparse 处对应添加）
--dryrun / --no-dryrun、--dryrun-scan/--no-dryrun-scan、
--dryrun-notify/--no-dryrun-notify、--dryrun-execute/--no-dryrun-execute，
映射到上面四个字段。

## sync_pg.py 清单变更（只写说明，不改用户脚本）
TABLES 加：signal_log、dryrun_trades、dryrun_positions、dryrun_pnl_daily
（注意 dryrun_trades/dryrun_positions 有外键指向 signal_log，
顺序 signal_log 在前；脚本 TRUNCATE ... CASCADE 时顺序不敏感）。
去掉：queue、trades、positions。api_response_cache 继续不同步。
改完重启 postgres_demo 服务生效。
