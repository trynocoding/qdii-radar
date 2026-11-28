# QDII 场内外监控雷达

面向个人投资者的 QDII 查询与监控工具：集中展示人民币场外基金在代销及基金公司网上直销渠道的申购状态、个人单日额度和变化，同时展示场内 QDII ETF 的价格、IOPV、折溢价风险、流动性与行情可信状态。非人民币份额、后端份额和已下架基金不进入场外主视图；ETF 联接基金仍属于场外基金。

纳斯达克100、标普500等已确认的跟踪标的使用统一主数据聚合。首页的标的链接进入 `/targets/{slug}`，在同一视图对照场外份额与场内 ETF；未明确识别的指数不会靠名称猜测归类。

## 数据来源与边界

| 层级 | 来源 | 用途 |
|---|---|---|
| 产品清单 | 天天基金 `fundcode_search.js` | 发现公募基金并筛选场外人民币 QDII |
| 代销观测 | 天天基金产品页 + F10 页 | 产品页确认渠道是否销售，F10 页提供申购规则与额度 |
| 官网观测 | 广发、博时、易方达官网 | 易方达明确区分网上直销；广发、博时仅提供未标明渠道的公开规则字段 |
| 官方证据 | 中国证监会基金电子披露网站 | 保存申购公告原文；对已验证版式提取份额、渠道、金额和生效日期 |
| 场内产品与行情 | 上海证券交易所、深圳证券交易所 | 确认跨境 ETF 范围，采集价格、IOPV、成交额、证券状态和官方风险公告 |

不同销售渠道可以执行不同额度，因此界面展示“来源差异”，不把官网规则当作代销数据的补全或真值。广发、博时响应没有销售渠道标记时，页面明确提示“未标明销售渠道”。公告标题也不会被自动推断成结构化规则；只有已验证正文同时给出份额、生效时间、适用口径，以及明确金额或暂停状态时才入库，缺少关键字段则保留原文证据并明确显示数据不足。纳斯达克100公告正文解析器当前覆盖建信、华夏、华安、广发、招商、摩根、汇添富、万家、宝盈、大成和华泰柏瑞人民币份额；标普500覆盖华夏、摩根、博时、大成、天弘和国泰，易方达由官网直销接口提供。全渠道新规会按生效日期覆盖较早的直销专属规则。

页面和 API 将观测拆成正交字段：`purchase_status` 表示申购规则，
`sale_status` 表示对应渠道是否代销，`limit_state` 区分明确金额、来源未披露、
不适用和未知，`quality`/页面 `data_quality` 表示有效、过期、异常或来源冲突。
“可申购但限额未披露”不会作为无限额参与金额排序。

场内行情将当前市场会话 `market_session` 与单只证券状态 `security_status` 分开表达，不再把交易所原始阶段码直接解释为全市场开闭市。常规交易时段只有在当日行情新鲜时才显示为已确认，节假日或数据异常时显示“行情状态待确认”。折溢价仅在最新价与 IOPV 同时存在、观测时间可核对且行情未过期时标为可靠；默认“溢价风险 高→低”会先排可靠数据，高溢价表示二级市场买入成本风险，不代表收益排名。

## 本地运行

需要 Python 3.12+：

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python db.py
.venv/bin/python scheduler.py fundlist
.venv/bin/python scheduler.py quota --limit 20
QDII_DOCS=1 .venv/bin/python app.py
```

浏览器访问 `http://localhost:8000`。常用任务：

| 命令 | 作用 |
|---|---|
| `python scheduler.py fundlist` | 更新基金清单与产品活跃状态 |
| `python scheduler.py quota` | 天天基金代销额度 |
| `python scheduler.py gfquota` | 广发官网公开个人限额 |
| `python scheduler.py boseraquota` | 博时官网公开限额 |
| `python scheduler.py efundsquota` | 易方达网上直销额度 |
| `python scheduler.py announcements --limit 20` | 官方公告元数据 |
| `python scheduler.py officialrules` | 解析已支持公告正文为份额级规则 |
| `python scheduler.py etfmeta` | 更新交易所跨境 ETF 元数据与标准跟踪标的 |
| `python scheduler.py etfquotes` | 更新场内价格、IOPV、成交额与证券状态 |
| `python scheduler.py etfannouncements` | 更新场内 ETF 官方风险与停牌公告 |
| `python scheduler.py maintenance` | 清理过期变化历史与运行日志 |
| `python scheduler.py serve` | 启动定时调度器 |

场内 ETF 行情默认在工作日北京时间 **11:00 和 14:00** 各采集一次。

## GitHub Actions 与 Pages

`.github/workflows/pages.yml` 在工作日 08:23 更新清单和公告，10:07–15:07 每小时更新场外额度，并在 11:00 和 14:00 采集 ETF 行情（均为北京时间）。Actions 的定时启动可能延后，页面会显示实际快照及行情观测时间。数据源无法采集时，沿用现有采集器的失败处理和过期标记。

1. 在仓库 **Settings → Secrets and variables → Actions** 配置 `PAGES_STATE_KEY`，使用随机生成的长密钥。
2. 在 **Settings → Pages** 将 Source 设为 **GitHub Actions**。
3. 首次运行 `采集 QDII 数据并发布 GitHub Pages` 的 `refresh`。之后也可用 `publish` 仅部署已有快照。

工作流从上一次压缩加密的 Actions artifact 恢复 SQLite，以保留额度变化历史。每份 artifact 保留 14 天，密钥需要跨运行保持一致。首次运行或历史 artifact 已过期时会从空库开始。Pages 部署目录只包含静态界面和公开查询数据。现有 Docker/systemd 部署仍可用。

用本地采集数据库预览静态版时，先导出到空目录，然后启动静态文件服务器。

```bash
python scripts/export_pages.py --output site
python -m http.server 8000 --directory site
```

## 数据与架构

- `tracking_targets` 保存场内外共用的标准跟踪标的及别名；`funds` 保存产品范围、交易模式、标准标的关联和清单活跃状态。
- `quota_current` 保存每个基金、来源、渠道、个人投资者和申购操作的当前可信状态。
- `quota_snapshots` 仅在状态或额度变化时追加，避免小时级重复数据；默认保留两年。
- `collect_log` 先写 `running` 批次，再记录成功、无数据和失败数，便于发现中断或解析退化。
- `official_announcements` 是独立证据层，不覆盖渠道实时观测。
- `official_quota_rules` 保存从公告正文提取的份额级规则(目标代码、渠道范围、业务口径与生效日期)，独立于代销观测；同一份额的多份规则查询时按生效日期取最新。
- `etf_metadata`、`etf_quotes`、`etf_daily` 和 `etf_announcements` 分别保存场内产品、当前行情、日线和官方公告；原始行情阶段码只作为审计字段保留。
- `published_*` 表是查询端只读快照：QDII 与 ETF 分域原子发布，失败批次不会覆盖上一版；`dataset_state` 保存 `qdii_snapshot_id`、`etf_snapshot_id` 和组合 `dataset_version`。
- QDII bootstrap、统计、列表和详情共享同一个 QDII 读事务；API 同时返回域快照时间及各来源的 `observed_at`、`effective_at`、`freshness`。`/api/version` 可低成本检查产品组合版本。
- `analytics_visitor_day`/`analytics_daily`/`analytics_dimension_daily` 是默认关闭的第一方访问统计，不保存原始 IP、完整 UA 或 referrer，详见 [docs/visitor-analytics.md](docs/visitor-analytics.md)。
- 项目处于开发阶段，schema 变化后直接重建 `data/` 中的 SQLite 数据库；不维护旧库字段迁移或历史状态回填。

首页以“查额度”为默认任务，并将最新变化、来源差异、场内 ETF 和数据运行说明拆为独立视图；
`/announcements` 提供可检索的官方公告证据索引，`/analytics` 仍仅供认证后的管理端使用，`/privacy` 说明隐私与采集边界。

采集器位于 `collectors/`，快照发布接口在 `snapshots.py`，FastAPI 查询层在 `app.py`，APScheduler 调度在 `scheduler.py`，单页界面在 `templates/index.html`。SQLite 使用 WAL，适合单机的一写多读；不要让多个调度器同时写同一个数据库。

## 测试与部署

```bash
python -m unittest discover -s tests -v
python -m compileall -q .
bash -n deploy/systemd/install.sh
```

部署说明见 [deploy/README.md](deploy/README.md)，2C2G 参数与缓存语义见 [docs/web-performance-2c2g.md](docs/web-performance-2c2g.md)。普通基金页面与查询 API 公开；`/analytics` 及其摘要 API 使用独立管理认证，生产入口必须经过 Caddy HTTPS。systemd 方案包含每日 SQLite 在线备份，Docker Compose 方案需另行安排宿主机定时备份。

## 合规与安全

仅采集无需登录的公开页面，保持低频访问，不绕过鉴权或反爬机制。该项目不是投资建议，也不构成对金融信息服务、数据授权或公开运营资质的法律判断；对外提供服务前应单独评估源站条款、数据许可、隐私和监管要求。
