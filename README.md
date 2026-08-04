# QDII 基金额度查询工具

自用工具：收集市场上 QDII / 海外基金的购买额度，小时级更新，提供查询、看板与额度变化追踪。
核心价值：同一 QDII 在不同渠道额度不同（官方直销 vs 三方代销），本工具用「天天基金代销 + 各家官网直销」多源校验，呈现真实可买额度。

## 数据覆盖

### 底座：天天基金代销（全市场）
- 全量公募基金清单来自天天基金 `fundcode_search.js`（约 2.7 万只）
- 筛选 QDII / 海外基金（`type` 含 `QDII` 或 `海外`，或 `name` 含 `QDII`）共 739 只
  - 注：`fundcode_search.js` 把海外指数基金（纳指100、标普500等）归为「指数型-海外股票」，需综合 type 与 name 判定，否则会漏标
- **仅保留人民币可直接购买份额 553 只**：排除美元/港币现汇现钞（名称含 美元/美钞/美汇/现汇/现钞/港币）与后端份额（天天基金无独立额度数据）
- **区分份额类别**（A/C/D/E/I/F/H/无标识）：A 类 196、C 类 195、其他 162。解析规则：去掉 ETF/QDII/LOF/FOF/REITs 等缩写后取独立单字母
- 每只基金的「申购状态 + 单日限额」来自天天基金 `jbgk_<代码>.html` 详情页（728 只有额度数据）

### 多源校验：基金公司官网直销
在天天代销底座之上，对接各家基金公司官网直销额度作为多源校验源，覆盖该公司 QDII 产品：

| 源 | 标识 | 采集模式 | 覆盖 | 说明 |
|---|---|---|---|---|
| 广发基金 | `guangfa` | 逐只 JSON 接口 `fund-person-limit` | 31 只 | 直销 = 代销（代销未限流），官网源作一致性校验 |
| 博时基金 | `bosera` | 批量列表内嵌 JS `fundListJson` | 16 只 | **直销 > 代销**（代销额外限流），官网额度更高 |
| 易方达基金 | `yifangda` | 两步式 `/dates` + `/tradestatus?date=` | 34 只 | 直销 = 代销（合并控），官网源作一致性校验 |

> **关键发现**：部分公司官网直销限额高于天天代销（如博时 050030 直销 1000万 vs 代销 2000元），证实「官方直购额度会多不少」的假设；部分公司直销=代销（统一限购），官网源作一致性校验。
>
> **不可行源（已调研跳过）**：华夏（公开 API 仅布尔 buyAble，无限额金额字段）；嘉实（限额查询接口 funcNo 731820 需登录态，公开端点返回"功能号未定义"，公开页仅布尔按钮状态）；国泰（`e.gtfund.com` WAF JS 挑战反爬，requests 被拦截，绕过违反合规约束）。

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
| `python3 scheduler.py quota` | 立即采集一次全市场 QDII 限额（天天代销） |
| `python3 scheduler.py quota --limit 20` | 仅采集前 20 只（测试用） |
| `python3 scheduler.py fundlist` | 立即更新基金清单 |
| `python3 scheduler.py gfquota` | 立即采集广发官网直销额度 |
| `python3 scheduler.py boseraquota` | 立即采集博时官网直销额度 |
| `python3 scheduler.py efundsquota` | 立即采集易方达官网直销额度 |
| `python3 scheduler.py serve` | 启动定时调度：清单 9:30、代销 10:05、广发 10:35、博时 10:40、易方达 10:45（交易时段每小时） |

### Web 页面功能
- **限额趋势图**：看板全局趋势（近 7 天有变化的基金，对数轴多线折线）；点击基金详情看代销+官网双源限额走势折线，异常点红色高亮
- **可买额度 TOP**：开放申购 / 高额度基金优先展示
- **近期额度变化**：最新一次采集与上次有差异的基金，按变化类型（暂停/恢复/限额调整/状态切换）分类着色
- **异常待复核**：限额突变（>50 倍）自动标记
- **全部 QDII 查询**：按代码/名称/拼音搜索，按可买优先/限额/代码排序；展示代销额度 + 官网限额双源对比（📌官网补全 / ▲官网额度更高 / ⚠不一致），点击行查看历史

## 项目结构

```
qdii/
├── config.py              # 配置：URL、数据源常量、调度、限额单位换算
├── db.py                  # SQLite schema 与连接（funds / quota_snapshots / collect_log）
├── collectors/
│   ├── fund_list.py       # 基金清单采集器（fundcode_search.js -> 筛 QDII -> 入库）
│   ├── quota.py           # 天天代销限额采集器（jbgk 页 -> 状态+限额 -> 入库 + 异常检测）
│   ├── guangfa.py         # 广发官网直销采集器（逐只 JSON 接口）
│   ├── bosera.py          # 博时官网直销采集器（批量列表内嵌 JS）
│   └── efunds.py          # 易方达官网直销采集器（两步式日期驱动）
├── scheduler.py           # APScheduler 调度 + 命令行入口
├── app.py                 # FastAPI 查询服务（API + 页面，多源对比）
├── templates/index.html   # 查询页面（多源展示）
├── data/qdii.db           # SQLite 数据库
└── PLAN.md                # 实施方案
```

## 数据模型

- `funds`：基金代码、名称、类型、拼音、is_qdii、currency(人民币/非人民币)、share_class(A/C/D/E/I/F/H/-)、更新时间
- `quota_snapshots`：每次采集一条快照（基金代码、**数据源 source**、申购状态、单日限额(元)、原始文本、采集时间、异常标记），同一基金可有多源快照，按 source 形成各源时间序列
- `collect_log`：采集任务日志

**限额语义**：`daily_limit_yuan` = 0 暂停申购；= N 限大额单日上限 N 元；= NULL 开放申购(无限额)或未知

**多源对比**：`_direct_join` 自动取最新一条非代销源（`source != 'eastmoney'`）快照，一只基金只属一家公司，新增官网源只需入库即自动纳入对比，无需改 app。

## 数据源与合规

- **天天基金**：公开网页（`fund.eastmoney.com`），全市场代销底座
- **基金公司官网**：广发（`gffunds.com.cn`）、博时（`bosera.com`）、易方达（`efunds.com.cn`）公开接口/页面，直销校验源
- 遵守各源低频访问（2s/只间隔）与 robots.txt
- **仅自用，不对外、不商业化** -> 无需金融信息服务资质
- 不写绕过平台鉴权的逆向脚本；APP 渠道（支付宝/腾讯/银行）额度走自用登录态或人工补充（Phase 4）

## 后续路线（见 PLAN.md）

- **Phase 2 ✅**：基金公司官网直销源多源校验（广发/博时/易方达已接入；华夏/嘉实/国泰调研不可行已跳过）
- **Phase 3 ✅**：额度变化趋势图 + 变化类型分类（看板全局趋势 + 单基金双源折线，对数轴；变化类型着色。暂不做主动推送，预留后续接入）
- **Phase 4**：APP 平台额度补充（登录态/人工录入）
