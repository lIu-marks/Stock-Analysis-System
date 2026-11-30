# 同花顺 API 能力清单

P2 更新（2026-11-30）。当前项目已接入个股热榜排名走势和当日按标的异动两条路径。用天赐材料实测分别回读 30 个自然日排名和当日合法空列表。三张表各取得 20 个季度报告期，2026 年第三季度财务指标返回 5 类，估值确认存在当日观测。这些结果为当前账户有界样例。参见 [P2 验收](数据库测试报告.md)。

核查日 2026-11-30（北京时间），五年探测始于 21:40。范围为本项目 A 股、指数、板块、资讯和全市场数据包。当前项目加载官方固定提交 `130b1e6b983864d8fea358ceb1a9019280937ad7` 的远程客户端，本地安装的 `marketdb` 为 0.1.0。当前账户按端点和样例核实。探测只返回结构、日期和数量摘要。未测端点、全量权限、账户限额和未核实的数据深度仍属未知。

官方交叉核对入口见 [官方仓库](https://github.com/Hithink-Tech-Org/Financial-API)、[服务说明](https://fuyao.aicubes.cn/docs/introduction/)、[开发工具能力](https://fuyao.aicubes.cn/docs/developer-tools/overview/) 和 [指数接口](https://fuyao.aicubes.cn/docs/api-reference/a-share-index/)。

## 已接入入口与当前账户样例

路径相对于 `https://fuyao.aicubes.cn`，均为 GET。认证使用环境变量配置的 Key，经 SDK 发送。SDK 校验业务信封。核心行情由项目解析，辅助查询的成功以信封和返回结构为界。

| 能力与端点 | 请求、字段及上限 | 本次结果 |
| --- | --- | --- |
| 证券检索 `/api/meta/tickers/search` | 关键词、资产类型、limit。回读契约需要完整 thscode、名称、交易所。项目保留代码及名称 | 远程成功，002938.SZ |
| 交易日历 `/api/a-share/calendar/trading-days` | 日期字符串和毫秒戳。文档声明无参数且固定近一年，项目传 `start_date/end_date` | 真实服务返回 2024-11-29。五年请求含 1,212 日，2021-11-29 至 2026-11-27。契约差异待供应商确认 |
| 个股及全市场分页快照 `/api/a-share/prices/snapshot` | `thscodes` 或 offset/limit。timestamp、OHLC/昨收/最新、涨跌幅、量额。文档见行情字段定义 | 单股成功；全市场 offset=0、limit=1 成功 |
| 历史批量 `/api/a-share/prices/historical-batch` | `thscodes,start,end,interval,adjust`，每批至多 10 个原始代码，文档窗口最长 10 个自然年。毫秒时间、OHLC、成交量和成交额，文档另列部分平台统计字段。项目同步窗口另限 3,650 天 | 项目日线 none 和 forward 均成功，五年各 1,212 根，2021-11-29 至 2026-11-27 |
| 指数快照 `/api/a-share-index/prices/snapshot` | thscodes，项目上限 10，含时间戳、行情、点位及量额 | 000300.SH 返回 1 条 |
| 指数/板块历史 `/api/a-share-index/prices/historical` | thscode、interval=1d、start/end 毫秒；文档近 5 自然年，无复权 | **现有命令失败 1001**，漏传 interval。内部补传后 000300.SH 返回 1 根 |
| 板块目录 `/api/a-share-index/catalog/ths-index-list` | tag 为行业、概念、区域或特色，返回代码、名称和数据时点 | industry 返回 320 条，其他 tag 未测 |
| 成分 `/api/a-share-index/constituents/ths-stock-list` | thscode、返回代码、ticker、名称和观测时间 | 000300.SH 返回 300 条，成分历史未证实 |
| 最新估值 `/api/a-share/valuations/snapshot` | thscodes，返回 PE TTM、PE MRQ、PB MRQ、PS TTM、PCF TTM | 1 条，未证实可补历史估值 |
| 三张表 `/api/a-share/financials/{income-statements,balance-sheets,cash-flow-statements}` | thscode、年度/季度、limit 或区间，CLI 提供 limit 1–20。报告期、披露日期、CNY、营收/资产/现金流等，单位逐字段核定 | 各返回一份年度样本 |
| 财务指标 `/api/a-share/financials/indicators` | thscode、report=YYYY-1 至 YYYY-4。五类能力，index_id/value 原值字符串，可空 | 2025-3 返回五类 |
| 集合竞价 `/api/a-share/auction/snapshot` | thscodes、stage=live/final，timestamp/auction_phase/data_status、量价和流通市值等 | final 请求返回 1 条。响应阶段和值域未作终态业务验收 |
| 龙虎榜 `/api/a-share/special-data/dragon-tiger-list` | date、board_type，量额、机构净额及交易区间等 | 2026-11-27 的 all 返回 77 条股票记录 |
| 封板、连板 `/api/a-share/special-data/limit-up-statistics` | date，封板率、板数和进级率 | 当日接口返回统计 |
| 涨停、跌停、炸板 `/api/a-share/special-data/{limit-up-pool,limit-down-pool,limit-break-pool}` | date_ms、page、size，项目 size 上限 200。价格、涨跌幅、封板、开板和连板字段按端点 | 当日期页分别返回 1、0、1 条。跌停为空页 |
| 个股分时新闻 `/api/news/stock/timeline-list` | thscode、原样 offset，文档 size 1–100，项目未暴露 size。id、标题、摘要、时间戳、来源 | 首屏 20 条；180 日覆盖未核实 |
| 资讯详情与公告解读 `/api/news/{article/detail,notice/detail}` | 前者 client_type、encoded_seq，后者合法 seq，内容字段分别见契约 | 已接入，缺已验证可用的样例标识，权限及输出未测 |

## 公开但项目尚未接入的能力

| 业务 | 端点与契约 / 当前账户证据 |
| --- | --- |
| 全市场标的清单、IPO | `/api/meta/tickers/list` 支持 asset_type 和 offset/limit，文档每页至多 10,000，含 list_date、end_date 等。单页 1 条真实成功。另有 `/api/a-share/ipo/calendar-list` 发行申购数据，未测 |
| 单标的历史及其他口径 | `/api/a-share/prices/historical` 单标的且仅日线。现有批量端点支持其他口径和周期。单股 2026-10-01 至 11-27 样例中后复权日K/前复权周K/前复权月K 分别返回 37/9/2 根 |
| 公司行动 | `/api/a-share/corporate-actions/adjustment-factors`，单 thscode，可选 from/to 日期。002938.SZ 返回 8 条事件，核对到 ex_date_ms、每股分红及送股比例。事件是否含配股明细、完整历史及端点有限值待核验 |
| 指数批量历史 | `/api/a-share-index/prices/historical-batch`，共享毫秒窗口、周期和多指数代码，样例未测 |
| 三张表批量 | 三张表端点加 `-batch`，每批至多 10 个原始代码。需检查每个目标组。未测 |
| 竞价扩展 | `/api/a-share/auction/short-term-benchmark` 及 `/api/a-share/special-data/auction-{stock-opportunities,opportunity-dates}`，覆盖基准、机会过滤及可用日期。未测 |
| 龙虎榜明细 | 接口 `special-data/dragon-tiger-stock-institution`、`dragon-tiger-department-classic-record`、`dragon-tiger-department-history`。关注交易日、证券、营业部及成交/净额。未测 |
| 连板天梯 | `special-data/limit-up-ladder`，文档近 30 个交易日矩阵。未测 |
| 热度 | `special-data/{skyrocket-list,hot-stock-list,hot-stock-list-history,hot-stock-rank-trend}`。飙升/热股榜最多 100 条，支持日/小时类窗口，历史按自然日及个股时序。未测 |
| 异动 | `special-data/{abnormal-monitor-list,anomaly-analysis-list,anomaly-analysis-stock}` 与 `/api/news/anomaly/analysis`，按日、标的、标签或日期范围读取信号/解读，端点各有自身窗口。未测 |
| 资讯扩展 | `/api/news/flash/{list,refresh}`、`/api/news/topic/hot-list`，分别用于快讯翻页/增量和专题。公告历史目录及正式公告全文来源尚待确认 |

## 客户端专用、未公开及权限边界

- 个股资金流 `/api/a-share/capital-flow/{snapshot,historical,intraday}`、指数板块主力资金 `/api/a-share-index/capital-flow/intraday`、高频动向 `/api/a-share/high-frequency/{historical,intraday}`、筹码形态、资讯事件库、成交额预测与新增概念属于端内契约。项目仍注册前两种个股资金流查询、高频分时、筹码两项和资讯事件检索。应统一默认门控。本次依据官方开放状态，未调用端内端点。参见 [资金流](https://fuyao.aicubes.cn/docs/api-reference/capital-flow/)、[高频动向](https://fuyao.aicubes.cn/docs/api-reference/high-frequency/) 和 [资讯事件库](https://fuyao.aicubes.cn/docs/api-reference/news-events/)。
- 分钟K、Tick、Level-2、公告原文/PDF 等缺公开接入契约。历史成分全量及历史估值的范围亦无法确认。接口弃用状态逐端点以官方版本记录为准，本次未确认有明确废弃的项目端点。
- 受限网络首次请求报 ProxyError，获准联网后完成上述探测。本次未取得 2003/2004 权限拒绝样例。统一契约中 2003 也可能是 Key 无效，2004 表示该能力未授权。未出现 4001，项目账户的 QPS、日配额和月配额均未确认。个别端内接口所列频率不能外推。
- 股票 OHLC 使用原币价格，额为原币金额，量的股/手口径逐端点确认；日K规范化为股，行情涨跌幅为百分点数值（1.74 表示 1.74%）。财务和竞价单位以各字段契约为准；空指标保留 null，各时间戳使用毫秒且按北京时间解释业务日。
- 路径级参数、字段、枚举、单位与分页细节见仓库的 [行情契约](<../skill/hithink-finance/references/api/a-share/prices.md>)、[A 股接口导航](<../skill/hithink-finance/references/api/a-share/README.md>)、[指数接口导航](<../skill/hithink-finance/references/api/index/README.md>)、[资讯接口导航](<../skill/hithink-finance/references/api/news/README.md>) 和 [通用约定](<../skill/hithink-finance/references/api.md>)。以实际响应、供应商约定与项目受支持输入三者共同验收。

## Market Dumps 与 MarketDB

当前账户可取得 `/api/dump/market-dumps/{daily-k,daily-k-10d,adjustment-factors}/download-url` 的签名元数据。未下载文件，实际大小、完整性和更新节奏未验证。供应商描述分别为约十年全市场不复权日K、最近十个交易日日K、历史公司行动事件。十日包无法独立保证修复更早缺口，十年包也无法保证覆盖每只证券上市以来的全历史。见 [导出契约](<../skill/hithink-finance/references/api/market-dumps.md>)。

官方 MarketDB 提供原始行情和事件表、本地因子表、复权视图及导入批次记录。适合用独立文件验证后作为导入来源。项目默认库使用不同结构。实施时先核对去重覆盖、退市证券、沪深北范围、单位、事件完整性与复权误差，记录校验摘要、磁盘峰值和耗时，再映射至项目库。增量任务间隔应小于十个有效交易日，并制定超窗补缺方案。见 [MarketDB 实现与 Schema](https://github.com/HiThink-Tech/Financial-API/blob/main/python/toolkit/marketdb/README.md)。
