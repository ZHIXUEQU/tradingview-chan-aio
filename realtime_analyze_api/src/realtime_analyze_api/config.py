"""环境变量 -> Settings。

所有参数都来自环境变量（systemd 的 EnvironmentFile=/etc/default/realtime-analyze.env）。
手工运行 CLI（replay 等）时，可以用 --env-file 读取同一个文件。
"""

from __future__ import annotations

import os
import socket
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path


class ConfigError(Exception):
    """配置缺失或非法。"""


def load_env_file(path: Path) -> dict[str, str]:
    """解析 systemd EnvironmentFile 风格的 KEY=VALUE（不处理行内注释，和 systemd 一致）。"""
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key] = value
    return values


def _text(env: Mapping[str, str], key: str, default: str = "") -> str:
    value = env.get(key)
    return value.strip() if value and value.strip() else default


def _int(env: Mapping[str, str], key: str, default: int, minimum: int = 0) -> int:
    raw = _text(env, key)
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as error:
        raise ConfigError(f"{key} 必须是整数，当前值：{raw!r}") from error
    if value < minimum:
        raise ConfigError(f"{key} 不能小于 {minimum}，当前值：{value}")
    return value


def _bool(env: Mapping[str, str], key: str, default: bool = False) -> bool:
    raw = _text(env, key).lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class Settings:
    database_url: str
    pool_min: int
    pool_max: int
    listen_host: str
    listen_port: int
    shared_secret: str
    max_body_mb: int
    server_id: str
    telegram_enabled: bool
    telegram_bot_token: str
    telegram_chat_id: str
    message_prefix: str
    warn_confirm_pushes: int
    stale_minutes: int
    resync_gap_minutes: int
    levels: tuple[str, ...]
    snapshot_retention_days: int
    tail_bars: int
    tail_bi: int
    tail_bsp: int
    display_extra_tz: str
    log_level: str
    # Discord 渠道（和 Telegram 发同样的内容）。放在最后并带默认值，不影响已有的构造方式。
    discord_webhook_url: str = ""
    discord_enabled: bool = False
    bi_warn_enabled: bool = True  # 虚笔预警，BI_WARN_ENABLED=false 可关

    @property
    def notify_enabled(self) -> bool:
        """至少开启了一个发送渠道；一个都没开 = 干跑（只写库和日志，不发送）。"""
        return self.telegram_enabled or self.discord_enabled


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    env = os.environ if env is None else env
    levels = tuple(part.strip().lower() for part in _text(env, "LEVELS", "3m").split(",") if part.strip())
    pool_min = _int(env, "DB_POOL_MIN", 1, 1)
    pool_max = max(_int(env, "DB_POOL_MAX", 3, 1), pool_min)
    return Settings(
        database_url=_text(env, "DATABASE_URL"),
        pool_min=pool_min,
        pool_max=pool_max,
        listen_host=_text(env, "LISTEN_HOST", "127.0.0.1"),
        listen_port=_int(env, "LISTEN_PORT", 8005, 1),
        shared_secret=_text(env, "ANALYZE_SHARED_SECRET"),
        max_body_mb=_int(env, "MAX_BODY_MB", 20, 1),
        server_id=_text(env, "SERVER_ID") or socket.gethostname(),
        telegram_enabled=_bool(env, "TELEGRAM_ENABLED", False),
        telegram_bot_token=_text(env, "TELEGRAM_BOT_TOKEN"),
        telegram_chat_id=_text(env, "TELEGRAM_CHAT_ID"),
        message_prefix=_text(env, "MESSAGE_PREFIX", "【缠论实时】"),
        warn_confirm_pushes=_int(env, "WARN_CONFIRM_PUSHES", 2, 1),
        stale_minutes=_int(env, "STALE_MINUTES", 45, 1),
        resync_gap_minutes=_int(env, "RESYNC_GAP_MINUTES", 10, 1),
        levels=levels or ("3m",),
        snapshot_retention_days=_int(env, "SNAPSHOT_RETENTION_DAYS", 30, 1),
        tail_bars=_int(env, "SNAPSHOT_TAIL_BARS", 5, 1),
        tail_bi=_int(env, "SNAPSHOT_TAIL_BI", 30, 5),
        tail_bsp=_int(env, "SNAPSHOT_TAIL_BSP", 10, 3),
        display_extra_tz=_text(env, "DISPLAY_EXTRA_TZ", "Asia/Shanghai"),
        log_level=_text(env, "LOG_LEVEL", "INFO").upper(),
        discord_webhook_url=_text(env, "DISCORD_WEBHOOK_URL"),
        # 配置了 DISCORD_WEBHOOK_URL 就默认开启；想暂时关掉但保留地址，设 DISCORD_ENABLED=false
        discord_enabled=bool(_text(env, "DISCORD_WEBHOOK_URL")) and _bool(env, "DISCORD_ENABLED", True),
        bi_warn_enabled=_bool(env, "BI_WARN_ENABLED", True),
    )


def validate_for_serve(settings: Settings) -> None:
    """启动服务前的必填项检查，缺什么直接报出来。"""
    problems: list[str] = []
    if not settings.database_url or "CHANGE_ME" in settings.database_url:
        problems.append("DATABASE_URL 未设置或仍是占位值")
    if not settings.shared_secret or "CHANGE_ME" in settings.shared_secret:
        problems.append("ANALYZE_SHARED_SECRET 未设置或仍是占位值")
    if settings.telegram_enabled:
        if not settings.telegram_bot_token:
            problems.append("TELEGRAM_ENABLED=true 但 TELEGRAM_BOT_TOKEN 为空")
        if not settings.telegram_chat_id:
            problems.append("TELEGRAM_ENABLED=true 但 TELEGRAM_CHAT_ID 为空")
    if settings.discord_enabled:
        url = settings.discord_webhook_url
        if not (url.startswith("https://") and "/api/webhooks/" in url):
            problems.append("DISCORD_WEBHOOK_URL 格式不对（应形如 https://discord.com/api/webhooks/<id>/<token>）")
    if problems:
        raise ConfigError("；".join(problems))
