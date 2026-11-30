# AKShare 资金流接入与验收

核验日期 2026-11-30（北京时间）。同花顺继续为行情、日历、标的目录主来源。资金流单独记录 AKShare 采集层及东方财富上游层。报告仍使用 V3.0 结构。

## 运行方法

在项目根目录使用项目虚拟环境。新建空库会初始化完整模式。升级旧库前停止其他写入，迁移命令要求指定新备份文件。

```powershell
.\.venv\Scripts\python.exe -m pip install -e '.[moneyflow]'
.\.venv\Scripts\python.exe -m stock_analysis --db data/market.duckdb migrate --backup data/market.before-flow.duckdb
.\.venv\Scripts\python.exe -m stock_analysis moneyflow-sync 002709.SZ --start 2026-06-04 --end 2026-11-30
.\.venv\Scripts\python.exe -m stock_analysis moneyflow-sync 002709.SZ --interval snapshot
.\.venv\Scripts\python.exe -m stock_analysis moneyflow-sync --interval snapshot
.\.venv\Scripts\python.exe -m stock_analysis moneyflow-sync 电池 --scope industry --start 2026-11-27 --end 2026-11-30
.\.venv\Scripts\python.exe -m stock_analysis moneyflow-sync --scope concept --interval snapshot
.\.venv\Scripts\python.exe -m stock_analysis moneyflow 002709.SZ --start 2026-06-04 --end 2026-11-30
```

查板块时用东方财富板块名称及相应 `--scope`。个股快照使用 AKShare 榜单，上游请求按页获取，指定个股时在项目内过滤；省略证券代码可批量处理，按同花顺 A 股目录逐条匹配身份。无目录证据或名称不符的记录进入验证日志。 `--refresh` 重新验证指定日期，`--policy <文件>` 从 JSON 读取 `FlowPolicy` 同名配置。日级端点无请求起止日期参数，因此由项目先检查本地缺口，上游有调用时仍会返回其近期窗口，项目只处理目标日期。

## 接入接口与覆盖

| 数据 | AKShare 1.20.70 公共适配器 | 参数及边界 |
| --- | --- | --- |
| 个股日级 | `stock_fund_flow_individual_hist_em` | 六位代码和 `sh/sz/bj`。实测天赐材料返回 121 点，2026-06-04 至 11-30。历史窗口由供应商决定 |
| 个股快照及批量 | `stock_fund_flow_individual_rank_em` | `indicator=今日`。逐次获取榜单；DataFrame 缺独立证券行情时间戳，快照日期只表示采集日 |
| 行业、概念历史 | `stock_fund_flow_sector_hist_em`、`stock_fund_flow_concept_hist_em` | 东方财富板块名称，供应商近期区间 |
| 行业、概念快照 | `stock_fund_flow_sector_rank_em` | `indicator=今日`，`sector_type=行业资金流/概念资金流` |
| 分钟资金流 | 尚无已核实的对应公开适配器 | 当前命令支持日级和快照；榜单快照不生成分钟序列 |

映射资金分类为主力、超大单、大单、中单和小单。金额使用人民币元，净占比、涨跌幅使用百分数值。保存原始 DataFrame 字段与映射版本。日级个股可含收盘价，榜单可含最新价，未返回的流入额、流出额、成交额和精确数据时点保留空值。日级请求收盘后才处理当日候选，盘中和盘后的榜单仍是快照。接口具体更新频率、全市场覆盖上限及快照实际延迟尚未测定。见 [AKShare 接口文档](https://akshare.akfamily.xyz/data/stock/stock_flow.html) 和 [东方财富资金流页面](https://data.eastmoney.com/zjlx)。

## 模式版本与发布

复用既有连接、事务、证券信息、日历、日 K 和盘后数据服务。旧同花顺资金流表 `capital_flow_points` 继续原用途。

| 对象 | 持久化内容 |
| --- | --- |
| `moneyflow_staging` | PARTIAL 和 UNVERIFIED 的原始字段与标准化数据，仅供数据核验 |
| `moneyflow_observations` | VERIFIED 的追加版本，查询只显示同步已成功核验的记录 |
| `moneyflow_validation_log` | 每条候选结果的状态、证据、容限。冲突或无效记录仅保存验证信息 |
| `moneyflow_sync_log` | 批次计划、实际覆盖、缺失交易日、结果数量、失败原因 |

观察记录含证券/板块、交易所、粒度、交易日、可空行情时间戳、获取/验证时点、采集供应商、上游、接口、映射版本、分类定义和验证引用。日级业务键由证券或板块、类别、上游、分类定义、粒度和交易日组成；快照再含采集时点。相同内容复跑去重，新版本追加。提交后复查行数、内容及验证引用，失败批次无法进入正式查询。累计以同上游、同口径、同样本日期的 1/3/5/10/20/60 个有效交易日计算，仅汇总分类净额，窗口缺口显示为空；各天的净占比独立返回。

## 验证规则

- 校验标的/名称、日历、日期范围、数值、缺失字段、同一业务键重复响应，确认当日正式日级股票记录所需的收盘行情。无权威停牌依据的交易日缺行记为状态待核实。
- 主力净额及净占比与超大单加大单分别核对。金额差使用 2 元或 1 ppm 相对容限中的较大值，允许供应商分项舍入及大额精度差。净占比采用 0.02 个百分点，用于两位小数分项的舍入。项目在存在可比字段时用同花顺核对价差 0.01 元、涨跌幅差 0.05 个百分点。独立可比成交额存在时用金额容限。策略随验证日志保存。
- AKShare 东方财富接口与同上游网页为同源。正式发布需要接入可证明独立、同标的日期和分类定义的可比资金证据，逐项覆盖接口提供的金额和比例。同花顺行情只能核验对应价格字段。当前同花顺公开资金流仍属客户端专用，当前生产 CLI 尚无可比的独立资金源。对比对象 `FlowComparison` 用于有证据的数据适配器和测试。缺同源成交额或无明确同口径定义时，暂不以成交额反推百分比，也不强制各分类净额合计为零。
- 真实资金流可达性和许可是不同问题。AKShare 项目声明面向学术研究，东方财富声明对数据复制和传播有约束。本次未取得对外传播、商业使用或长期批量存储的明示许可，生产使用范围须以实际授权为据。见 [AKShare 发布说明](https://pypi.org/project/akshare/) 和 [东方财富法律声明](https://about.eastmoney.com/home/legal)。

## 真实验收与测试

- 直接真实探测成功回读天赐材料 121 行，核对到了日期、收盘价、涨跌幅及五类净额和净占比列。随后项目同步阶段，股票历史、个股快照、指定行业/概念历史均遇到 AKShare 报出的 `Push2RateLimitError`（SDK 对连接被关闭的分类），有限次数重试仍失败。这轮未证明批量及板块快照实际覆盖。
- 默认 DuckDB 升级至版本 2。迁移前备份和迁移后的旧业务表逐表相等，含 2,473 根日 K、55 条其他查询。当前真实同步批次 6 条失败日志，暂存、正式资金流及逐条验证日志都是 0 条。报告数据入口保持资金流缺项。
- 自动化测试运行 27 项，26 项通过，1 项因缺少 000762 原始报告及核验文件跳过。覆盖映射和空值、口径一致的独立来源、同源隔离、无来源隔离、冲突拒绝、重复同步、累积与覆盖、模拟超时和数据库写失败。默认库盘后接口仍成功回读天赐材料 25.05 元，资金流字段提示缺少独立验真的正式数据。模拟数据仅用于测试。

## 文件位置

- 采集和验证位于 `src/stock_analysis/providers/akshare.py`、`src/stock_analysis/moneyflow.py`。
- 模式及存取位于 `src/stock_analysis/moneyflow_store.py`、`src/stock_analysis/storage.py`。
- 命令和盘后服务接入位于 `src/stock_analysis/cli.py`、`src/stock_analysis/services.py`，版本固定在 `pyproject.toml`。
- 资金流回归在 `tests/test_moneyflow.py`。
