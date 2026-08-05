# 2 核 2G 环境下的限额采集性能优化方案（P0/P1）

> 状态：已编码并通过确定性单元测试，待独立数据库真实采集验证
>
> 适用部署：2 核 CPU、2 GiB 内存的单机公网服务
>
> 主要范围：`collectors/quota.py`、`collectors/http_utils.py`、`quota_store.py`、`config.py` 及调度器部署参数
>
> 核心目标：缩短天天基金限额采集时间，同时保持额度判断、可信状态保护、变化快照和异常标记语义不变

---

## 1. 结论摘要

改造前的主要瓶颈不是 CPU 或 SQLite，而是 `collect_quota()` 对每只基金串行发起两次 HTTP 请求，并在基金之间固定等待 2 秒。本次已按以下方式实现：

1. **P0：4 个线程并发抓取和解析，所有请求共享一个聚合速率上限。**
2. **P1：worker 不写数据库，由主线程每 50 条结果提交一个 SQLite 事务。**
3. HTML 只在 worker 内短暂存在，跨线程只传递小型结构化结果。
4. 默认从 4 req/s 起步；连续实测无 429、超时增长或资源压力后，再提高到 5～6 req/s。
5. 保留并发开关；生产回退需要修改环境变量并重启 scheduler。

不采用“全部基金抓完后整轮一次提交”。整轮事务虽然 commit 最少，但会改变当前逐步可见和故障后保留已完成结果的行为，收益与风险不成比例。

---

## 2. 实施前已确认的源码事实（改造基线）

### 2.1 候选基金范围

`get_qdii_codes()` 查询：

- `is_qdii=1`
- `active=1`
- `trade_mode='otc'`
- 默认只取人民币份额
- 默认排除名称含“后端”的份额
- 按基金代码排序

因此单轮数量 `N` 由数据库中的最新基金清单决定，不应在设计中写死为 600。仓库当前运行数据只能作为某一时点样本，正式基线应以每轮日志中的 `len(codes)` 为准。

### 2.2 改造前采集路径

`collectors/quota.py` 中每只基金依次执行：

1. 请求 `jbgk_{code}.html`；
2. 请求基金产品页；
3. 解析申购规则、天天基金渠道可售状态和基金管理人；
4. 调用 `save_observation()` 写额度状态；
5. 解析到 manager 时另开连接更新 `funds.manager`；
6. 除最后一只外，固定 `sleep(2)`。

改造前代码是单线程串行路径。每只基金两次 HTTP 是连续发出的，2 秒间隔发生在一只基金处理完以后，并不是“每次请求等待 2 秒”。

不计 HTTP 和解析耗时，固定等待下限为：

```text
T_sleep = (N - 1) × QUOTA_FETCH_INTERVAL
```

例如 `N=467`、间隔 2 秒时，仅固定等待就约为 15 分 32 秒。实际总时间还要加上两次 HTTP、重试、HTML 解析和数据库操作。

### 2.3 改造前持久化语义

`quota_store.save_observation()` 的行为必须作为改造基线：

- 无效状态直接抛出 `ValueError`。
- “无数据”或“未知”返回 `no_data`，不覆盖 `quota_current`。
- “限大额但金额缺失”且已有精确限额时返回 `no_data`，不降级当前可信状态。
- 首次出现“限大额但金额缺失”时仍写入 `quota_current` 和变化快照，但返回 `no_data`。
- 异常标记只在新旧非空、非零限额的倍数严格大于 50 时置 1。
- 是否新增快照只比较：`subscribe_status`、`daily_limit_yuan`、`daily_limit_raw`。
- `raw_text` 不触发新快照，但可信观测仍会刷新当前表中的 `raw_text`、`observed_at`、`run_id`、`quality` 和 `is_anomaly`。
- 每次调用独立提交；后续基金失败不会回滚此前已提交的基金。

### 2.4 SQLite 和调度事实

- `get_conn()` 当前为每个连接设置 WAL、`synchronous=NORMAL`、外键和 30 秒 busy timeout。
- WAL 允许 Web 读取和 scheduler 写入并发，但同一时刻仍只有一个 writer。
- scheduler 的天天基金任务只在周一至周五 `10:05`～`15:05` 触发，共 6 轮；`max_instances=1` 防止同一任务重入。
- Docker Compose 中 scheduler 当前限制为 1 CPU、512 MiB 内存。

本方案不会让 worker 访问 SQLite，因此不会制造多 writer 竞争。

---

## 3. 目标与非目标

### 3.1 功能目标

- 解析函数和额度业务规则不变。
- `quota_current` 的可信状态保护逻辑不变。
- 变化快照和异常标记规则不变。
- 单只 HTTP/解析异常只影响该基金，其余基金继续处理。
- 在 2 核 2G 主机上保持 scheduler 峰值内存显著低于 512 MiB 容器上限。

### 3.2 性能目标

性能目标由请求数和速率上限共同决定：

```text
requests ≈ 2 × N + retries
T_rate_lower_bound ≈ requests / rate_limit
```

以 467 只、无重试为例：

| 聚合速率 | 请求节奏理论下限 | 目标用途 |
|---|---:|---|
| 4 req/s | 约 3 分 54 秒 | 默认生产参数 |
| 5 req/s | 约 3 分 07 秒 | 稳定后调优 |
| 6 req/s | 约 2 分 36 秒 | 必须有连续实测证据 |

理论下限不是完成时间承诺。最终耗时还受源站响应延迟、重试和最后慢请求影响。首个生产目标定为：

- 默认参数下单轮完成时间 **不超过 5 分钟**；
- 稳定调优后目标为 **3～4 分钟**；
- 不以增加 429、最终失败数或 OOM 风险换取耗时下降。

### 3.3 非目标

- 不把所有采集器改成 asyncio/aiohttp。
- 不修改 `parse_trade_status()`、`parse_sale_status()`、`apply_sale_status()`、`parse_manager()`。
- 不修改数据库 schema。
- 不在本阶段改造 Web 查询 SQL、趋势查询或 `_stale_cutoff()`。
- 不同时并发改造广发、博时、易方达和公告采集器。
- 不承诺固定基金数量或固定源站响应时间。

---

## 4. P0：有界并发抓取

### 4.1 选择线程池

现有 HTTP 客户端是同步 `requests`，SQLite 也是同步接口。该任务的主要时间消耗在 HTTP 等待和固定 sleep，使用小型线程池可以在不重写 HTTP/解析层的前提下并发等待网络。

默认使用：

```text
QDII_CONCURRENCY=4
```

4 个线程适合当前 2 核2G环境：

- 网络等待期间线程不会持续占用 CPU；
- BeautifulSoup/lxml 解析仍会消耗 CPU，4 个线程比 8～16 个线程更容易控制峰值；
- scheduler 只有 1 CPU 配额，继续增加线程主要增加内存和调度开销，不会线性提速；
- 实际吞吐最终由聚合请求速率限制，而不是线程数决定。

### 4.2 单基金 worker 边界

worker 只负责一只基金的抓取和解析：

```text
code
  -> fetch_html
  -> fetch_fund_page
  -> parse_trade_status
  -> parse_sale_status
  -> apply_sale_status
  -> parse_manager
  -> FetchResult
```

`FetchResult` 只包含：

- `code`
- `parsed` 或错误信息
- `manager`
- 抓取解析完成时生成的 `observed_at`

不得把 HTML、Response 或 BeautifulSoup 对象放入结果队列。这样同时驻留的大页面数量大致受 `max_workers` 限制，而不是随基金总数增长。

### 4.3 Session 管理

不跨线程共享同一个 `requests.Session`。每个工作线程使用自己的 Session，并在整个线程池结束后显式关闭所有 Session。

实现可使用 collector 局部的 thread-local Session 注册器：

- 首次在某个线程执行任务时创建 Session；
- 同一线程后续任务复用连接池和 keep-alive；
- Session 注册到受锁保护的列表；
- `ThreadPoolExecutor` 完成并停止所有 worker 后统一关闭。

Session 生命周期必须有测试，不能依赖垃圾回收隐式关闭。

### 4.4 聚合速率限制

两个天天基金页面请求必须共享同一个限速器。限速器限制整个采集任务的请求启动速率，而不是每个线程各自限速。

默认参数：

```text
QDII_RATE_LIMIT=4.0
```

优先使用基于 `time.monotonic()` 的“下一个可用时隙”实现，避免令牌桶初始容量造成 4～8 个请求瞬时突发：

```python
def acquire():
    with lock:
        now = monotonic()
        slot = max(now, next_allowed)
        next_allowed = slot + 1 / rate
    delay = slot - now
    if delay > 0:
        sleep(delay)
```

锁内只分配时隙，sleep 必须在锁外执行。

限速器应作为可选参数传到 `http_get()` / `_http_request()`，并在 `_http_request()` 的**每次实际请求尝试前**调用。这样首次请求和所有重试都受同一聚合速率约束；现有重试条件、指数退避、抖动和 `Retry-After` 语义不变。

### 4.5 异常隔离与计数

- HTTP 最终失败或渠道/规则解析结果为 `None`：该基金计入 `fail`。
- worker 内未预期异常：记录基金代码和异常，计入 `fail`，不终止其他 worker。
- `parsed` 有效但存储层返回 `no_data`：计入 `no_data`。
- 其他成功持久化结果计入 `success`。
- 正常返回时必须满足 `success + no_data + fail == len(codes)`。

这比当前“未预期异常会终止整轮”更具韧性，属于明确接受的运行行为改进，不应描述成现状完全不变。

---

## 5. P1：单写入者、小批量事务

### 5.1 为什么不让 worker 写库

SQLite WAL 仍只有一个 writer。worker 直接调用 `save_observation()` 会让网络并发线程同时竞争写锁，也使 HTTP 和 DB 故障相互影响。

因此 worker 只产出结果，主线程使用 `as_completed()` 消费完成项并写库：

```text
[4 个 HTTP worker]
        |
        v
[小型结构化结果]
        |
        v
[主线程累计最多 50 条]
        |
        v
[一个 SQLite 事务]
```

### 5.2 为什么不用整轮单事务

整轮单事务会改变当前行为：

- 当前数据逐只提交，采集过程中 Web 可以看到进度；
- 当前进程中断时，已提交基金仍保留；
- 整轮事务会把故障损失扩大到整轮；
- 必须等最后一只基金完成才有任何新数据可见。

数据库连接优化只有秒级收益，没有必要用整轮故障半径换取极少量额外性能。

默认批次大小：

```text
QDII_DB_BATCH_SIZE=50
```

若约 467 只全部成功，额度保存事务约为 10 次，而不是每只 1～2 次连接；同时任一事务失败最多回滚当前 50 条，之前批次保持已提交。

### 5.3 复用现有保存语义

不能分别维护“单条版”和“批量版”两套额度判断。应将当前逻辑抽成接收现有连接的内部函数，例如：

```python
def _save_observation_with_conn(
        conn, code, source, parsed, *, run_id, observed_at,
        channel=None, investor_type="individual", operation="subscription"):
    ...
```

然后：

- `save_observation()` 保持原公开签名，自行取得连接后调用内部函数；
- `save_observations_batch()` 取得一次连接，在同一事务内逐条调用内部函数；
- 批量版传入 worker 记录的 `observed_at`；
- 单条版未传时间时继续调用 `now_bjt()`。

第一版批量保存不需要构造巨大的 `IN (...)` 或在 Python 重新实现 `_quality()`、`_anomaly()`、`semantic_changed`。在一个事务中逐条 SELECT/UPSERT 已经消除了主要的连接和 commit 开销，并最大化降低语义漂移风险。只有 profiling 证明逐条 SELECT 成为瓶颈后，才考虑批量预取旧状态。

### 5.4 manager 更新

manager 更新应和对应额度保存放在同一小批事务中，并避免值未变化时写页：

```sql
UPDATE funds
SET manager=?
WHERE code=?
  AND (manager IS NULL OR manager != ?)
```

参数为 `(manager, code, manager)`。仅当：

- 渠道和规则解析成功；
- `manager` 非空；

才执行更新。这保持当前“解析失败时不更新 manager”的边界。

### 5.5 数据库异常

- 当前小批事务失败：该批回滚并向上抛出，停止本轮。
- 之前已经提交的小批次不回滚，接近当前逐只提交的故障语义。
- scheduler 继续通过现有 `_run_task()` 将未处理异常记录为失败批次。

若未来要求 collect_log 精确记录异常前已提交的数量，需要单独调整 collector 与 `_run_task()` 的返回/异常契约，不混入本次性能改造。

---

## 6. 配置、部署和回退

### 6.1 新增配置

`config.py` 从环境变量读取并校验：

| 环境变量 | 默认值 | 含义 |
|---|---:|---|
| `QDII_CONCURRENCY` | `4` | 天天基金抓取线程数；设为 `1` 走串行回退路径 |
| `QDII_RATE_LIMIT` | `4.0` | 首次请求和重试共享的聚合 req/s |
| `QDII_DB_BATCH_SIZE` | `50` | 主线程单次事务最多保存的结果数 |

配置必须拒绝非数字、负 batch size 等无效值，避免生产启动后静默使用危险参数。

### 6.2 部署文件

环境变量只有传入 scheduler 进程才生效，因此实现范围应包括：

- `docker-compose.yml` 的 scheduler `environment`；
- `deploy/systemd/qdii-scheduler.service`，推荐增加可选的 `EnvironmentFile=-/etc/qdii-radar.env`；
- `deploy/README.md` 中的参数和重启说明。

Web 进程不需要这些参数。

### 6.3 回退方式

设置：

```text
QDII_CONCURRENCY=1
```

然后重启 scheduler，恢复串行抓取路径。串行路径继续使用 `QUOTA_FETCH_INTERVAL=2`，用于故障回退和语义对照。

回退不是“无需操作即时生效”：Docker Compose 需要重新创建 scheduler 容器，systemd 需要重启服务。

---

## 7. 文件级改造范围

| 文件 | 改动 |
|---|---|
| `config.py` | 新增并校验并发、聚合速率和 DB batch size 配置 |
| `collectors/http_utils.py` | 接受可选限速器；每次真实请求尝试前限速 |
| `collectors/quota.py` | 单基金 worker、线程本地 Session、并发编排、结果计数和小批 flush |
| `quota_store.py` | 抽取基于现有连接的保存函数；增加小批保存；合并 manager 条件更新 |
| `docker-compose.yml` | 向 scheduler 注入三项配置 |
| `deploy/systemd/qdii-scheduler.service` | 支持可选环境文件 |
| `deploy/README.md` | 增加参数、调优和回退说明 |
| `tests/` | 增加并发、限速和批量等价测试 |

`db.py` 不作为本次必要改动。批量提交后连接数已大幅下降，每次连接重复执行 `PRAGMA journal_mode=WAL` 的开销不再值得扩大初始化改造范围。

若后续单独优化 `get_conn()`：只能把 WAL 设置移到每个进程的首次初始化路径，不能简单删除并假设生产入口一定调用 `init_db()`；`synchronous`、外键和 busy timeout 仍需按连接设置。

---

## 8. 测试计划

### 8.1 确定性单元测试

所有网络测试使用 mock，不访问真实源站。

1. **保存等价性**
   - 单条与 batch 对相同输入生成相同的 `quota_current` 业务字段；
   - 生成相同数量和语义的 `quota_snapshots`；
   - 覆盖开放、限额、暂停、暂不销售、无数据、未知；
   - 覆盖首次 partial、已有精确值后的 partial；
   - 覆盖异常倍数等于 50 和大于 50；
   - 覆盖 `raw_text` 改变但不新增快照。

2. **时间语义**
   - batch 使用 worker 提供的 `observed_at`；
   - 不因晚提交而改成批次提交时间。

3. **manager 语义**
   - manager 相同不产生实际更新；
   - manager 为空不更新；
   - 解析失败不更新。

4. **并发失败隔离**
   - 注入一只 HTTP 异常，其余基金成功；
   - 结果满足 `success + no_data + fail == total`。

5. **限速器**
   - 使用 fake clock，不依赖真实 sleep；
   - 多线程取得的请求时隙符合聚合速率；
   - retry 同样经过限速器；
   - sleep 不持有内部锁。

6. **Session 生命周期**
   - Session 不跨线程复用；
   - 线程池结束后全部关闭。

7. **事务边界**
   - 第二个小批注入 DB 失败时，第一个小批仍存在，失败批回滚。

8. **串行回退**
   - `QDII_CONCURRENCY=1` 使用原有顺序和间隔语义。

### 8.2 回归测试

```bash
.venv/bin/python -m unittest discover -s tests -v
```

必须在项目声明的 Python 3.12+ 环境执行。当前仓库已有解析和保存测试作为基线，但不能仅以“测试全绿”证明真实源站速率安全。

### 8.3 有界真实采集

真实验证使用独立数据库副本，避免污染生产数据：

1. 20 只，2 req/s，验证功能和日志；
2. 100 只，4 req/s，观察失败、429、耗时和峰值 RSS；
3. 全量，4 req/s，连续至少 3 轮；
4. 只有前三步稳定后，才尝试 5 req/s；
5. 6 req/s 必须单独评估，不作为初始默认值。

不得用两次不同时刻的真实页面结果直接证明业务等价；源站内容可能在两次运行之间变化。业务等价由固定 fixture/mock 测试证明，真实采集只验证兼容性和运行表现。

---

## 9. 可观测性和验收标准

每轮至少输出以下汇总日志：

- 基金总数、成功、无数据、失败；
- 实际 HTTP 尝试数、重试数、429 数；
- worker 数、配置速率、batch size；
- 总耗时；
- 可选：scheduler 峰值 RSS。

验收标准：

| 类别 | 标准 |
|---|---|
| 正确性 | 全部单元测试通过；单条和 batch 的业务字段及变化快照等价 |
| 完整性 | 正常返回时 `success + no_data + fail == total` |
| 性能 | 默认参数下全量单轮不超过 5 分钟；调优目标 3～4 分钟 |
| 源站安全 | 相比串行基线，最终失败率不升高；无持续 429 |
| 资源 | scheduler 不触发 512 MiB 限制或 OOM；Web 延迟无明显恶化 |
| 数据库 | 无 `database is locked`；Web 在采集期间仍可读 |
| 故障恢复 | 并发可通过环境变量和重启切回串行路径 |

如果默认 4 req/s 无法满足 5 分钟目标，应先依据请求统计判断是源站延迟、重试还是 CPU 解析导致，再决定提高 rate 或 worker。不得在没有证据时同时提高两个参数。

---

## 10. 风险与控制

| 风险 | 控制措施 |
|---|---|
| 源站 429 或封禁 | 无突发的聚合限速；重试也限速；从 4 req/s 分阶段调优 |
| 2 核环境解析争用 | 默认 4 worker；监控耗时、CPU 和 RSS，不盲目提高线程数 |
| Session 线程安全 | 每线程独立 Session；线程池结束后显式关闭 |
| 保存语义漂移 | 单条和 batch 共用同一个内部保存函数，不复制业务判断 |
| DB 失败损失扩大 | 每 50 条提交，禁止整轮单事务；此前批次保留 |
| 看板短暂显示部分新数据 | 与当前逐只提交一致，批次粒度最多延迟约 50 条 |
| 参数无法在线调整 | Docker/systemd 明确注入环境变量；修改后重启 scheduler |
| 性能数字随基金数量变化 | 日志记录 `N` 和 HTTP 尝试数；用公式和实测而非固定数量推断 |

---

## 11. 实施顺序

1. 增加配置解析和汇总耗时日志。
2. 实现可测试的聚合限速器，并接入每次 HTTP attempt。
3. 实现线程本地 Session 和单基金 worker。
4. 抽取共享保存函数，实现 50 条小批事务和 manager 条件更新。
5. 接入并发编排与串行回退。
6. 完成单元测试和 Python 3.12+ 回归。
7. 使用独立数据库执行 20、100、全量分级真实验证。
8. 以 4 req/s 上线观察；满足稳定条件后再评估 5 req/s。

只有完成正确性、源站安全、资源和故障恢复四类验收后，才能把状态从“待审核/待验证”改为“已完成”。
