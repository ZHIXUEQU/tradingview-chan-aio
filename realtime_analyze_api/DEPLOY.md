# 部署与使用（每台服务器各做一次）

前提（你已完成）：表已建好、`/etc/default/realtime-analyze.env` 已就位（chmod 600）、
目录 `/root/tools/realtime_analyze_api` 已 `uv init`。

## 1. 放入代码并装依赖

```bash
# 把压缩包传到服务器后（不会动 .git / .python-version / .gitignore，会替换 pyproject.toml、README.md、__init__.py）
tar -xzf realtime_analyze_api_project.tar.gz -C /root/tools/realtime_analyze_api
cd /root/tools/realtime_analyze_api
uv sync            # 生成 .venv 并安装依赖；以后只在 pyproject.toml 的依赖变了时才需要
```

不要在两台之间复制 `.venv`，每台自己 `uv sync`。

## 2. 离线单元测试（不连数据库，几秒钟）

```bash
uv run pytest tests/test_rules.py
```

> 不要对生产库跑 `tests/test_integration.py`（它需要 TEST_DATABASE_URL，会往 ra_ 表写测试行）。

## 3. 前台试跑

```bash
set -a; source /etc/default/realtime-analyze.env; set +a
.venv/bin/python -m realtime_analyze_api serve
# 另开一个终端：
curl -s http://127.0.0.1:8005/health        # 期望 "status":"ok","db":"ok","telegram_enabled":false
```

端到端检查（向本机服务发一段合成剧情，股票代码 ZZTEST；Telegram 已开启时会拒绝执行）：

```bash
.venv/bin/python -m realtime_analyze_api --env-file /etc/default/realtime-analyze.env post-sample
```

期望依次看到：基线(无通知) → 笔确认 → 候选(无) → 预警 → 确认 → 候选 → 预警 → 撤销。
完成后按它最后打印的三条 `delete ... where symbol = 'ZZTEST'` 清理测试数据。
`Ctrl+C` 停掉前台服务。

## 4. 安装 systemd 服务

```bash
cp deploy/realtime-analyze-api.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now realtime-analyze-api.service
systemctl status realtime-analyze-api.service --no-pager
journalctl -u realtime-analyze-api.service -f
```

改了 `/etc/default/realtime-analyze.env` 之后：`systemctl restart realtime-analyze-api.service`。
更新代码之后：覆盖文件，`systemctl restart ...`（依赖有变化才需要先 `uv sync`）。

## 5. 观察干跑结果

```sql
-- 最近的“本来会发”的消息
select n.id, n.created_at, e.symbol, e.kind, n.ntype, n.status, n.skip_reason, left(n.text, 50) as text
from ra_notification n join ra_event e on e.id = n.event_id
order by n.id desc limit 30;

-- 各状态的事件数量
select kind, state, is_baseline, count(*) from ra_event group by 1,2,3 order by 1,2,3;
```

回放（只读，不发送）：用已保存的真实快照试不同参数，不用等开盘：

```bash
.venv/bin/python -m realtime_analyze_api --env-file /etc/default/realtime-analyze.env \
  replay --symbol QQQ --warn-pushes 3 --stale-minutes 30
```


把脚本放到 /root/tools/realtime_analyze_api/,在其中一台服务器上运行(两台共用同一个库,只发一次就够了):

# 1. 先只推演，不发请求、不连数据库，看会发什么（含每条消息全文）
.venv/bin/python chan_sim_test.py --local

# 2. 真的发送。Telegram 已开启，所以必须加 --allow-telegram，并会再问一次 [y/N]
.venv/bin/python chan_sim_test.py --allow-telegram

# 3. 测完删除 QQQTEST 的数据
.venv/bin/python chan_sim_test.py --cleanup

```bash
.venv/bin/python -m realtime_analyze_api --env-file /etc/default/realtime-analyze.env \
  replay --symbol QQQTEST --warn-pushes 3 --stale-minutes 30
```

## 6. 打开 Telegram（干跑观察满意之后）

在 `/etc/default/realtime-analyze.env` 里把 `TELEGRAM_ENABLED=true`（`TELEGRAM_BOT_TOKEN`、`TELEGRAM_CHAT_ID` 已填），
然后 `systemctl restart realtime-analyze-api.service`。只发送开关打开之后产生的消息，不补发干跑期间的记录。

## 7. 接下来（现在还没做）

`realtime_api.rs` 的推送改动：在 `/etc/default/chan-realtime.env` 里加
`REALTIME_ANALYZER_URL=http://127.0.0.1:8005/ingest` 和 `REALTIME_ANALYZER_SECRET=<本机 ANALYZE_SHARED_SECRET 的值>`。
没有这两个变量 Rust 不会推送。

## 常见问题

| 现象 | 原因 / 处理 |
|---|---|
| 启动报“配置错误” | 环境文件里 DATABASE_URL / ANALYZE_SHARED_SECRET 仍是 CHANGE_ME，或开了 Telegram 却没填 token |
| `/health` 返回 503 `db: error` | 数据库连不上：检查 DATABASE_URL、防火墙白名单；服务会自动重连 |
| `/ingest` 返回 401 | Authorization 里的 Bearer 密钥和本机 ANALYZE_SHARED_SECRET 不一致 |
| `/ingest` 返回 413 | 请求体超过 MAX_BODY_MB |
| `/ingest` 返回 503 storage error | 看日志里的异常堆栈（多半是数据库问题） |
| 一直没有通知 | 先看干跑记录；打开页面后第一份快照是“基线”，只记录不通知，之后出现的新笔 / 买卖点才会通知 |
