# realtime-analyze-api

接收 `realtime_api`（Rust）每根 3 分钟 K 线后推来的近似实时缠论快照，
对**笔**和**买卖点**做降噪、去重，再通知 Telegram（默认干跑，只写库和日志）。

```
realtime_api ──POST /ingest──▶ realtime-analyze-api ──▶ PostgreSQL (ra_* 表)
                                      │
                                      └──▶ Telegram（TELEGRAM_ENABLED=true 才发送）
```

## 代码结构（src/realtime_analyze_api/）

| 文件 | 作用 |
|---|---|
| `app.py` | FastAPI：`POST /ingest`（Bearer 鉴权）、`GET /health` |
| `snapshot.py` | 把完整结果裁剪成最小快照，买卖点内联所属笔 |
| `rules.py` | **规则核心（纯函数）**：基线、新鲜度、预警防抖、确认/撤销、两台服务器的归属 |
| `messages.py` | 消息正文、一买二买三买的映射 |
| `store_db.py` | 数据库读写（批量 SQL、条件更新、兼容连接池事务模式） |
| `store_mem.py` | 内存版存储：回放与单元测试 |
| `notifier.py` | Telegram 发送器（SKIP LOCKED、回复预警、退避重试）、快照清理 |
| `cli.py` | `serve` / `replay` / `post-sample` |
| `samples.py` | 合成快照（测试与 post-sample 共用） |

部署和使用见 `DEPLOY.md`。
