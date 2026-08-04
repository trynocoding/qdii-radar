# QDII 基金额度查询工具

自用工具：收集市场上 QDII / 海外基金的购买额度，小时级更新，提供查询、看板与额度变化追踪。
核心价值：同一 QDII 在不同渠道额度不同（官方直销 vs 三方代销），本工具先做三方公开额度底座。

## 数据覆盖

- 全量公募基金清单来自天天基金 `fundcode_search.js`（约 2.7 万只）
- 筛选 QDII / 海外基金（`type` 含 `QDII` 或 `海外`，或 `name` 含 `QDII`）共 739 只
  - 注：`fundcode_search.js` 把海外指数基金（纳指100、标普500等）归为「指数型-海外股票」，需综合 type 与 name 判定，否则会漏标
- **仅保留人民币可直接购买份额 553 只**：排除美元/港币现汇现钞（名称含 美元/美钞/美汇/现汇/现钞/港币）与后端份额（天天基金无独立额度数据）
- **区分份额类别**（A/C/D/E/I/F/H/无标识）：A 类 196、C 类 195、其他 162。解析规则：去掉 ETF/QDII/LOF/FOF/REITs 等缩写后取独立单字母
- 每只基金的「申购状态 + 单日限额」来自天天基金 `jbgk_<代码>.html` 详情页

## 快速开始

```bash
# 依赖（已安装）
pip install requests beautifulsoup4 lxml fastapi "uvicorn[standard]" apscheduler

# 1. 初始化数据库
python3 db.py

# 2. 拉取基金清单（全量，约 5 秒）
python3 collectors/fund_list.py

# 3. 立即采集一次额度（739 只 × 2s ≈ 25 分钟）
python3 scheduler.py quota

# 4. 启动查询服务
python3 app.py
# 浏览器访问 http://localhost:8000
```

## 使用方式

| 命令 | 作用 |
|---|---|
| `python3 app.py` | 启动 Web 查询服务（http://localhost:8000） |
| `python3 scheduler.py quota` | 立即采集一次全市场 QDII 限额 |
| `python3 scheduler.py quota --limit 20` | 仅采集前 20 只（测试用） |
| `python3 scheduler.py fundlist` | 立即更新基金清单 |
| `python3 scheduler.py serve` | 启动定时调度：清单每日 9:30，限额交易时段每小时 |

### Web 页面功能
- **可买额度 TOP**：开放申购 / 高额度基金优先展示
- **近期额度变化**：最新一次采集与上次有差异的基金
- **异常待复核**：限额突变（>50 倍）自动标记
- **全部 QDII 查询**：按代码/名称/拼音搜索，按可买优先/限额/代码排序，点击行查看历史

## 项目结构

```
qdii/
├── config.py              # 配置：URL、调度、限额单位换算
├── db.py                  # SQLite schema 与连接（funds / quota_snapshots / collect_log）
├── collectors/
│   ├── fund_list.py       # 基金清单采集器（fundcode_search.js -> 筛 QDII -> 入库）
│   └── quota.py           # 限额采集器（jbgk 页 -> 解析状态+限额 -> 入库 + 异常检测）
├── scheduler.py           # APScheduler 调度 + 命令行入口
├── app.py                 # FastAPI 查询服务（API + 页面）
├── templates/index.html   # 查询页面
├── data/qdii.db           # SQLite 数据库
└── PLAN.md                # 实施方案
```

## 数据模型

- `funds`：基金代码、名称、类型、拼音、is_qdii、currency(人民币/非人民币)、share_class(A/C/D/E/I/F/H/-)、更新时间
- `quota_snapshots`：每次采集一条快照（基金代码、数据源、申购状态、单日限额(元)、原始文本、采集时间、异常标记），形成时间序列
- `collect_log`：采集任务日志

**限额语义**：`daily_limit_yuan` = 0 暂停申购；= N 限大额单日上限 N 元；= NULL 开放申购(无限额)或未知

## 数据源与合规

- 数据源：天天基金公开网页（`fund.eastmoney.com`），遵守低频访问
- **仅自用，不对外、不商业化** -> 无需金融信息服务资质
- 不写绕过平台鉴权的逆向脚本；APP 渠道（支付宝/腾讯/银行）额度走自用登录态或人工补充（Phase 4）

## 后续路线（见 PLAN.md）

- **Phase 2**：基金公司官网直销源（广发/华夏/易方达/国泰/博时），体现「官方额度更高」差异化
- **Phase 3**：额度变化提醒推送、历史趋势图
- **Phase 4**：APP 平台额度补充（登录态/人工录入）
