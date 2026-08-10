# 2C2G 公网 Web 性能配置

生产部署使用两个 Uvicorn worker，每个 worker 最多执行 12 个同步任务，并以
`--limit-concurrency 256` 防止连接堆积耗尽内存。Docker Compose 为 Web 设置
768 MiB 内存上限和较高 CPU shares；scheduler 保持单实例、较低 CPU shares，
避免采集与 Web 抢占两个核心。

查询层在应用启动时完成 SQLite schema、WAL 和索引初始化。Web 工作线程复用
只读 autocommit 连接，scheduler 与访问统计继续使用短生命周期写连接。两个
worker 的 schema 初始化通过数据库旁的 `.init.lock` 文件串行化。

以下 GET API 缓存序列化后的完整响应：

| API | 默认 TTL |
|---|---:|
| `/api/qdii` | 30 秒 |
| `/api/bootstrap`、`/api/stats`、`/api/dashboard` | 60 秒 |
| `/api/trends` | 120 秒 |
| 额度详情、来源对比、访问统计摘要 | 60 秒 |

缓存和 IP 限流均为每 worker 独立状态。默认 `QDII_API_RATE_LIMIT=300` 表示每个
worker、每 IP、每 60 秒 300 次，不是两个 worker 的全局总额。缓存响应提供
ETag、`X-QDII-Cache` 和 `Age`。缓存键包含 QDII 或 ETF 的当前
`snapshot_id`，新快照发布后不会命中上一版本响应。普通基金 API 默认使用 public 浏览器缓存；
访问统计摘要始终强制为 private，并且认证检查发生在缓存读取之前。

首页通过 `/api/bootstrap` 一次取得 Stats、Dashboard、Trends 和首个列表页；原
接口继续保留，前端会在滚动升级或 bootstrap 失败时回退。Caddy 提供 TLS 和
隐私脱敏访问日志并启用 zstd/gzip；应用只认证访问统计管理路径，Uvicorn 不重复记录访问日志。

上线后至少检查：

```bash
docker compose config --quiet
docker compose up -d --build
curl -sS -D - -o /dev/null https://域名/api/stats
curl -sS -u qdii:管理密码 -D - -o /dev/null https://域名/api/analytics/summary
```

连续请求应依次出现 `X-QDII-Cache: MISS` 和 `HIT`。同时监控 Web/scheduler
CPU、RSS、P95/P99、429/503、缓存命中率以及 SQLite WAL 大小。容量数字必须在
目标服务器、真实 TLS/Caddy 路径上压测，不能使用本机回环 QPS 代替。
