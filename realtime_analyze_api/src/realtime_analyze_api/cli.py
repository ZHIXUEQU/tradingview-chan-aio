"""命令行入口：

  realtime-analyze-api serve                 启动服务（默认；systemd 用这个）
  realtime-analyze-api replay --symbol QQQ   回放已保存的快照，看规则“会发什么”（不发送、不写库）
  realtime-analyze-api post-sample           向本机运行中的服务发一段合成剧情，端到端检查（需干跑模式）

手工运行时可以加 --env-file /etc/default/realtime-analyze.env 读取同一份环境变量。
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

from .config import ConfigError, load_env_file, load_settings, validate_for_serve

DEFAULT_ENV_FILE = "/etc/default/realtime-analyze.env"


def _load_env(path: str | None) -> None:
    """把环境文件里的值补进进程环境（不覆盖已有的）。"""
    target = Path(path or DEFAULT_ENV_FILE)
    if not target.exists():
        if path:
            raise ConfigError(f"找不到环境文件 {target}")
        return
    for key, value in load_env_file(target).items():
        os.environ.setdefault(key, value)


def _setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(levelname)s %(name)s: %(message)s",
        stream=sys.stdout,
    )
    for noisy in ("httpx", "httpcore", "psycopg.pool"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


# ----------------------------------------------------------------------
def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    from .app import create_app

    settings = load_settings()
    _setup_logging(settings.log_level)
    validate_for_serve(settings)
    uvicorn.run(
        create_app(settings),
        host=settings.listen_host,
        port=settings.listen_port,
        log_level="warning",  # 访问日志太吵，ingest 结果由应用自己记录
        access_log=False,
    )
    return 0


def cmd_replay(args: argparse.Namespace) -> int:
    """从 ra_snapshot 按顺序取出快照，用和线上完全相同的规则在内存里跑一遍。只读数据库。"""
    import psycopg

    from .rules import RuleConfig
    from .store_mem import MemStore
    from .timeutil import fmt_dual

    settings = load_settings()
    _setup_logging("WARNING")
    if not settings.database_url:
        raise ConfigError("DATABASE_URL 未设置")

    sql = "SELECT id, received_at, source, payload FROM ra_snapshot WHERE symbol = %s AND level = %s"
    params: list = [args.symbol, args.level]
    if args.source:
        sql += " AND source = %s"
        params.append(args.source)
    if args.since:
        sql += " AND received_at >= %s"
        params.append(args.since)
    if args.until:
        sql += " AND received_at < %s"
        params.append(args.until)
    sql += " ORDER BY id"
    if args.limit:
        sql += f" LIMIT {int(args.limit)}"

    with psycopg.connect(settings.database_url, connect_timeout=10, autocommit=True, prepare_threshold=None) as conn:
        rows = conn.execute(sql, params).fetchall()
    if not rows:
        print("没有符合条件的快照。")
        return 0

    store = MemStore()
    modes: Counter[str] = Counter()
    print(f"回放 {len(rows)} 份快照（{rows[0][1]} ~ {rows[-1][1]}），参数："
          f"预警需连续 {args.warn_pushes or settings.warn_confirm_pushes} 次，"
          f"过时 {args.stale_minutes or settings.stale_minutes} 分钟，"
          f"重新同步间隔 {args.resync_gap_minutes or settings.resync_gap_minutes} 分钟\n")
    for _id, received_at, source, payload in rows:
        cfg = RuleConfig(
            source=source,
            warn_confirm_pushes=args.warn_pushes or settings.warn_confirm_pushes,
            stale_minutes=args.stale_minutes or settings.stale_minutes,
            resync_gap_minutes=args.resync_gap_minutes or settings.resync_gap_minutes,
            prefix=settings.message_prefix,
            extra_tz=settings.display_extra_tz,
            bi_warn_enabled=settings.bi_warn_enabled,
        )
        before = len(store.notifications)
        plan = store.run(payload, cfg, received_at)
        modes[plan.mode] += 1
        for note in store.notifications[before:]:
            label = "会发送" if note.status == "would_send" else f"跳过({note.skip_reason})"
            print(f"── 快照 #{_id} 来源 {source} 接收于 {fmt_dual(received_at, settings.display_extra_tz)} "
                  f"→ {note.ntype} {label}")
            print(note.text + "\n")

    counts = Counter((n.ntype, n.status if n.status == "would_send" else f"skipped:{n.skip_reason}")
                     for n in store.notifications)
    print("汇总：快照模式", dict(modes))
    for (ntype, status), count in sorted(counts.items()):
        print(f"  {ntype:10s} {status:16s} {count}")
    if not counts:
        print("  （没有任何通知）")
    return 0


def cmd_post_sample(args: argparse.Namespace) -> int:
    """给运行中的服务发一段合成剧情（股票代码 ZZTEST），检查接收 -> 规则 -> 入库 -> 通知记录整条链路。"""
    import httpx

    from .samples import story

    settings = load_settings()
    base = args.url or f"http://127.0.0.1:{settings.listen_port}"
    secret = args.secret or settings.shared_secret
    headers = {"Authorization": f"Bearer {secret}"}

    health = httpx.get(f"{base}/health", timeout=10).json()
    print(f"服务：{health.get('server_id')}  db={health.get('db')}  telegram_enabled={health.get('telegram_enabled')}  "
          f"discord_enabled={health.get('discord_enabled')}")
    if (health.get("telegram_enabled") or health.get("discord_enabled")) and not args.allow_telegram:
        print("拒绝执行：这台服务已开启 Telegram / Discord，合成数据会被真实发送。确需发送请加 --allow-telegram。")
        return 2

    for title, raw in story(args.symbol):
        response = httpx.post(f"{base}/ingest", json=raw, headers=headers, timeout=30)
        try:
            body = response.json()
        except ValueError:
            body = response.text
        notes = [f"{n['ntype']}/{n['status']}" for n in body.get("notifications", [])] if isinstance(body, dict) else body
        print(f"\n[{title}]\n  HTTP {response.status_code} 模式={body.get('mode') if isinstance(body, dict) else '?'} "
              f"新事件={body.get('new_events') if isinstance(body, dict) else '?'} "
              f"更新={body.get('updated_events') if isinstance(body, dict) else '?'} 通知={notes}")
        if response.status_code != 200:
            return 1
    print(
        f"\n完成。查看干跑记录：\n"
        f"  select n.id, n.ntype, n.status, left(n.text, 60) from ra_notification n "
        f"join ra_event e on e.id = n.event_id where e.symbol = '{args.symbol}' order by n.id;\n"
        f"清理测试数据（只删这个测试代码的行）：\n"
        f"  delete from ra_event where symbol = '{args.symbol}';\n"
        f"  delete from ra_snapshot where symbol = '{args.symbol}';\n"
        f"  delete from ra_symbol_state where symbol = '{args.symbol}';"
    )
    return 0


# ----------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="realtime-analyze-api", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--env-file", help=f"环境文件（默认尝试读取 {DEFAULT_ENV_FILE}，已有的环境变量优先）")
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("serve", help="启动服务（默认）").set_defaults(func=cmd_serve)

    replay = sub.add_parser("replay", help="回放已保存的快照（只读，不发送）")
    replay.add_argument("--symbol", required=True)
    replay.add_argument("--level", default="3m")
    replay.add_argument("--source", help="只回放某台服务器（默认所有来源按顺序合并回放）")
    replay.add_argument("--since", help="起始接收时间，如 '2026-12-10 14:00+00'")
    replay.add_argument("--until", help="结束接收时间")
    replay.add_argument("--limit", type=int, help="最多回放多少份")
    replay.add_argument("--warn-pushes", type=int, help="覆盖 WARN_CONFIRM_PUSHES，用来试参数")
    replay.add_argument("--stale-minutes", type=int, help="覆盖 STALE_MINUTES")
    replay.add_argument("--resync-gap-minutes", type=int, help="覆盖 RESYNC_GAP_MINUTES")
    replay.set_defaults(func=cmd_replay)

    sample = sub.add_parser("post-sample", help="向本机服务发一段合成剧情做端到端检查")
    sample.add_argument("--url", help="默认 http://127.0.0.1:<LISTEN_PORT>")
    sample.add_argument("--secret", help="默认取 ANALYZE_SHARED_SECRET")
    sample.add_argument("--symbol", default="ZZTEST")
    sample.add_argument("--allow-telegram", action="store_true", help="即使 Telegram 已开启也照发（不建议）")
    sample.set_defaults(func=cmd_post_sample)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        args = parser.parse_args([*(argv or sys.argv[1:]), "serve"])
    try:
        _load_env(args.env_file)
        return args.func(args)
    except ConfigError as error:
        print(f"配置错误：{error}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
