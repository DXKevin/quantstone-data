# QuantStone Data：项目架构、设计原则与开发约定

本文档用于向后续开发者和 Agent 说明 QuantStone Data 的项目定位、已经确定的架构原则、当前实现状态及尚未确定的事项。

阅读时请特别区分：

- **已确定原则**：后续实现应遵守，除非用户明确改变决定。
- **当前实现**：代码库中已经存在并通过测试的功能。
- **规划方向**：可以指导设计，但不代表已经实现。
- **待定事项**：不要擅自固化，应在实现前与用户确认或保持可扩展。

## 1. 项目定位

项目名称：`quantstone-data`  
产品名称：**QuantStone Data**

QuantStone Data 是一套面向个人量化研究的数据基础设施，用于：

- 注册和描述金融数据集；
- 从不同供应商采集数据；
- 对采集结果进行字段对齐和质量校验；
- 管理数据文件、覆盖范围、修订和版本；
- 通过 API 和 SDK 提供稳定的数据发现与读取能力。

QuantStone 可以作为未来一组量化基础设施项目的总品牌。回测系统、因子系统和实盘系统可以成为独立的上层项目，不应直接塞入 `quantstone-data`。

## 2. 最重要的架构结论

### 2.1 统一管理，不强制统一业务结构

本项目遵循：

> 统一管理数据集，但不强制统一不同供应商的数据业务结构。

数据集契约要求单个数据集的字段和语义明确、稳定、可追踪，但不要求不同供应商的数据集具有相同字段。

例如可以同时存在：

```text
tushare.cn.stock.daily
tushare.cn.stock.stk_limit
tushare.cn.stock.stock_basic
ths.cn.stock.daily
```

其中，同花顺日线可以直接包含 ST、涨跌停价等字段；TuShare 可以将这些内容放在不同接口、不同数据集中。本项目不强行将它们合并成一个统一日线表。

### 2.2 供应商接口可以直接决定数据集边界

对于具有明确 API 的供应商，通常采用“一项供应商接口对应一个数据集”的方式。

对于没有标准 API、通过文件交付的数据产品，按照供应商实际提供的数据产品和文件语义划分数据集。

数据集 ID 可以使用供应商 API 名称；频率、接口参数和更新周期等内容作为元数据保存，不必全部重复写入 ID。

### 2.3 统一结构由上层项目按需建立

跨供应商组合和转换不属于数据库层的强制职责。例如回测项目可以自行定义：

```text
tushare.daily
+ tushare.stk_limit
+ tushare.st_status
        ↓
BacktestDailyBar
```

同花顺日线则可能直接转换为 `BacktestDailyBar`。

如果多个上层项目反复使用同一种转换，可将转换器提取为共享库；现阶段不应提前在数据层维护大规模统一金融数据模型。

### 2.4 允许最低限度的技术标准化

不统一业务字段，不代表完全原样保存接口响应。为了可靠存储，可以进行必要的技术处理，例如：

- 将日期字符串转换为 `date`；
- 将时间转换为明确的时间类型；
- 统一字符编码；
- 明确空值表示；
- 转换为 Parquet 支持的数据类型；
- 保证数值精度；
- 记录供应商原字段名和存储字段名。

不得在没有数据集契约说明的情况下，擅自改变字段业务含义或暗中拼接其他数据集。

## 3. 项目职责边界

### 3.1 QuantStone Data 负责

- 数据集注册和 Schema 管理；
- 供应商与数据集元数据管理；
- 首次采集、增量更新和指定范围修复；
- 原始结果进入临时区；
- 字段类型转换和技术标准化；
- 数据契约与质量校验；
- 文件写入、覆盖范围、版本和修订管理；
- 数据目录、运行记录、错误和隔离数据管理；
- 通用 API/SDK：发现数据集、查看 Schema、查看覆盖、读取数据。

Python SDK 位于仓库 `sdk/python/`，以 HTTP API 为稳定边界，不直接读取服务器 SQLite 或拼接物理 Parquet 路径。首版
提供数据集发现、契约描述、覆盖摘要、按日期范围及主键读取，并返回保持契约类型的 PyArrow
Table。分区数据必须至少指定日期范围或一个主键条件，避免误读完整逐笔数据集；快照数据允许
完整读取。主键字符串筛选支持 `*`/`?` 通配符，通配符在分区裁剪后按字符串匹配；无筛选的
快照下载不再向 Parquet 传空 filter 列表。

`GET /api/v1/datasets/contracts` 批量返回数据集完整契约，默认只返回 active 数据集，
支持 `active_only=false` 获取全部；Python SDK 对应 `contracts()`，Rust SDK 对应
`contracts()` / `contracts_with_options()`。这样 AI 和工具无需逐个 `describe`。

Rust SDK 位于仓库 `sdk/rust/`，同样只通过 HTTP API 读取，不直接访问服务器 SQLite 或
Parquet 路径。方法名和参数语义与 Python SDK 对齐：`datasets`、`describe`、`coverage`、
`read`、`download`；`read` 返回本 crate 的 Arrow `Table` 包装，因为 Rust Arrow 没有
PyArrow 同名的 owned Table 类型。Rust 没有 Pandas 对应物，因此不提供 `read_pandas`。

### 3.2 QuantStone Data 暂不负责

- 强制统一不同供应商的业务字段；
- 自动构建跨供应商统一日线；
- 为研究生成大量宽表；
- 因子计算；
- 回测引擎；
- 实盘交易；
- 针对某个上层系统的专用业务数据结构。

## 4. 数据集 ID 规则

固定格式：

```text
<provider>.<region>.<instrument>.<dataset>[.<market>]
```

含义：

- `provider`：实际供应商或数据产品的稳定代号；
- `region`：数据区域，例如 `cn`、`hk`；
- `instrument`：品种，例如 `stock`、`etf`、`futures`、`option`；
- `dataset`：供应商 API 名称或供应商定义的数据集名称；
- `market`：可选，仅在不同市场必须使用不同契约时添加。

规则：

- 全部使用小写 ASCII；
- `.` 表示分类层级；
- 同一层级的复合名称使用 `_`；
- ID 一经创建原则上不修改；
- 已启用契约发生实质变化时创建独立的新数据集，不覆盖原数据集；新 ID 优先使用语义名称，必要时使用 `_v2` 后缀；
- 市场不是固定必填层级，只有需要时才追加。

示例：

```text
tushare.cn.stock.daily
tushare.cn.stock.stk_limit
ths.cn.stock.daily
tb_l2.cn.stock.l2_order.sh
tb_l2.cn.stock.l2_order.sz
tb_l2.cn.stock.l2_trade.sh
tb_l2.cn.stock.l2_trade.sz
```

详细规则见 [数据集 ID 命名规范](dataset-id.md)。

## 5. L2 数据的特殊约定

当前讨论中的 L2 数据：

- 通过淘宝购买；
- 通过百度网盘下载和更新；
- 上海与深圳字段或语义不同；
- 分为逐笔委托和逐笔成交。

约定：

- 淘宝是购买渠道，不是供应商身份；
- 百度网盘是交付方式，不是供应商身份；
- `provider` 应代表具体卖家或具体数据产品的稳定代号；
- 上海、深圳需要不同数据契约，因此拆分数据集；
- 逐笔委托使用 `l2_order`；
- 逐笔成交使用 `l2_trade`，不使用含义不够清晰的 `tran`；
- 上海使用 `sh`，深圳使用 `sz`；
- 供应商文件以基本类型交付时，逐笔时间按整数类型声明（例如 `HHMMSSmmm`、自零点起的
  毫秒/微秒计数），并在字段说明和单位中写明编码，不为了统一转换成 `timestamp`；
  `trade_date` 仍使用 `date`，以支持交易日历、逻辑分区和覆盖计算。

深市 Wind L2 已完成首个实测契约：

```text
tb_xxlpd.cn.stock.l2_order.sz
tb_xxlpd.cn.stock.l2_trade.sz
```

源文件为 `SZ/YYYYMMDD/order.parquet` 和 `SZ/YYYYMMDD/trade.parquet`。`symbol` 和
`exchange_code` 都按字符串保存；`channel_code`（源字段“委托编号”）和 trade 的
`order_code`（源字段“委托代码”）原始规范都是 `char(1)`，必须按字符串保存。`event_time`
为 `HHMMSSmmm` 整数；价格保存为放大 10,000 倍的整数。`l2_order` 主键为
`trade_date + symbol + exchange_order_no`，`l2_trade` 主键为
`trade_date + symbol + trade_no`，两者都按交易日做日分区发布。`channel_code` 只作为
普通字段保留，不进入主键；按实际数据约定，交易所委托号在同一证券同一交易日内唯一。深市两个数据集每日约
1.24 GB / 1.70 GB，分别约 1.16 亿 / 1.04 亿行。沪市字段值域不同且当前样本只有 order
文件，需单独建立契约。

Wind 深市 L2 已接入正式采集器 `l2_sz_baidu`。它按交易日从百度分享目录查找
`YYYYMM/YYYYMMDD.7z`，先转存至个人网盘，再校验远端大小并下载到数据根目录的
`cache/wind_l2/`。服务器使用系统 `7z` 解压，PyArrow 按股票 CSV 批次读取 GBK 文本，只保留
代码首位为 `0/3` 的深市股票，直接生成当前契约的 `l2_order.parquet` 或 `l2_trade.parquet`，不再
生成旧中文字段中间 Parquet，也不把全天数据一次性载入内存。订单与成交任务共享下载、解压目录并
在进程内串行；同一天两种输出都转换完成后删除压缩包和解压目录。下载凭证只从环境变量读取。

原始 Wind 规范还说明：`l2_order.order_type` 深市为 `0=限价、1=市价、U=本方最优`，
与 `side` 组合为 `0B/0S/1B/1S/UB/US`；沪市则使用 `A=正常委托、D=撤单`。
`l2_trade.trade_code` 深市 `C` 表示撤单，空表示成交；9:15 前成交价格为 0。合并后的
Parquet 会出现 `0.0` 浮点、`0` 字符串等类型漂移，后续重写迁移必须按原始 `char(1)`
规范恢复为字符串，不能把合并文件的推断类型当作契约。

中泰证券历史 L2 深市数据也建立了独立契约：

```text
zhongtai.cn.stock.l2_order.sz
zhongtai.cn.stock.l2_trade.sz
```

它们与 Wind 深市 L2 使用完全相同的字段名、类型和主键，转换时做值映射：
`SecurityID -> symbol/exchange_code`、`TransactTime/tradetime -> event_time`、
`ChannelNo -> channel_code`、`ApplSeqNum -> exchange_order_no/trade_no`、
`OrderType` 的 `2/1/U -> 0/1/U`、`Side` 的 `1/2 -> B/S`、`Price*10000 -> int64`、
`ExecType` 的 `F/4 -> 0(成交)/C(撤单)`。中泰 trade 没有 BS 标志，但 trade 记录自带
`BidApplSeqNum` 和 `OfferApplSeqNum`；同一股票同一交易日委托在单一频道，直接比较两个
委托 ID 大小即可还原主动方，不需要 join order 文件：买方 ID 更大为 B，卖方 ID 更大为
S，撤单或任一 ID 为 0 时为空。用 Wind 的 `side` 对照验证，6,987 万笔成交 100% 一致；
`Side 1/2` 的映射同时用委托价与成交价复核。中泰数据设置为 `manual` 更新频率并标记历史数据集，仅作为历史补齐。

最终形成四个数据集：

```text
<provider>.cn.stock.l2_order.sh
<provider>.cn.stock.l2_order.sz
<provider>.cn.stock.l2_trade.sh
<provider>.cn.stock.l2_trade.sz
```

## 6. 数据集契约

每个注册数据集至少应描述：

- 数据集 ID；
- 显示名称和说明；
- 更新频率（日更、周更、月更或手动）；
- 最小时间颗粒（逐笔、3 秒、秒、分钟、小时、日或无）；
- 是否历史数据集（历史数据集不参与覆盖热力图和日更跟踪）；
- 供应商；
- 区域；
- 品种；
- 数据集/API 名称；
- 可选市场；
- Schema 版本；
- 字段名称、类型、含义、单位、供应商原字段名；
- 是否允许为空；
- 主键或唯一键；
- 时间字段；
- 数据粒度；
- 采集参数和时间范围能力；
- 逻辑分区规则；
- 物理文件组织策略；
- 更新和修订策略；
- 完整性与质量规则；
- 供应商接口或产品版本。

当前实现只覆盖其中的核心身份信息、Schema、字段、主键和时间字段。采集、分区、存储和质量策略将在后续模块中增加。

### 6.1 字段类型

字段契约的 `data_type` 是封闭枚举，当前只开放 Parquet 原生支持且语义明确的类型：

- `string` → Parquet BYTE_ARRAY / UTF8；
- `int32`、`int64` → INT32 / INT64；
- `float32`、`float64` → FLOAT / DOUBLE；
- `boolean` → BOOLEAN；
- `date` → DATE（Arrow `date32`，只到天，无时间）；
- `timestamp` → TIMESTAMP(MICROS)，表示无时区的交易所本地时间，例如
  `2026-11-19 09:30:00`；带时区的值会被拒绝，不做静默换算。

Registry 在创建和修改数据集时校验枚举，未知类型直接返回 422。采集器统一调用
`field_types.normalize_value` 把供应商源值转换为契约类型，并由 `field_types.arrow_type`
生成 Parquet Schema，不再各自维护一份类型映射。`date` 当前接受 `YYYYMMDD` 字符串、
`datetime.date` 或 `datetime`，空值保持为空；`timestamp` 接受无时区的 `datetime` 或
ISO 8601 字符串（日期与时间用空格或 `T` 分隔），带时区偏移的值直接拒绝。供应商原生以
整数编码的时间（例如 L2 逐笔时间）保留为 `int32` / `int64`，不强制转换成 `timestamp`；
只有确实表示“日期 + 时间”的字段才使用 `timestamp`。

暂不开放的常见类型：

- `decimal`：Parquet 支持 DECIMAL，但契约还需要精度和小数位定义；当前价格字段使用
  `float64`；
- 嵌套 `struct`、`list`、`map`：Parquet 支持，但当前字段编辑、预览和校验都按单列模型
  设计，暂不开放。

新增类型时必须同时修改共享类型模块、前端字段下拉、测试和本文档，不能只在单个采集器里
增加映射。

## 7. Registry 与 Catalog

这两个概念必须分开：

### 7.1 Dataset Registry

Registry 描述“数据应该是什么”：

- 数据集定义；
- Schema 版本；
- 字段契约；
- 主键和时间字段；
- 采集、存储和校验策略。

Registry 是运行时数据集契约与状态的权威来源。项目同时可以在代码中维护少量经过验证的
“预置契约”，用于把常用契约作为项目资产进行版本管理，并帮助用户快速创建 Registry 草稿。
预置契约只提供创建时的初始值：它不会在服务启动时自动创建数据集，也不会同步或覆盖已经
存在的 Registry 记录。预置契约的变化必须经过代码评审和测试；草稿可直接编辑，已启用数据集
的实质契约变化通过创建独立的新数据集处理。新旧数据集不建立版本、替代或父子关系。

### 7.2 数据集大类

数据集大类是用户维护的目录组织信息，例如“A股数据”“期货数据”。一个数据集最多归入一个
大类，也可以保持未分类。大类不参与数据集 ID、Schema、采集绑定、审核、存储路径或 Catalog
计算；更改大类不会产生契约版本。为避免误操作，仍包含数据集的大类不能删除，必须先将其下
数据集移出或改归其他大类。

### 7.2 Data Catalog

Catalog 描述“实际上已经有什么”：

- 已发布的逻辑分区；
- 日期覆盖范围和缺口；
- 对应物理文件；
- 行数、大小、校验和；
- 数据版本和修订；
- 采集任务和发布时间；
- 数据质量结果。

增量更新不能简单使用“最大日期加一天”，也不能只扫描文件夹。应当计算：

```text
应该存在的逻辑分区
- Catalog 中已经发布且校验通过的逻辑分区
= 本次需要采集的分区
```

对于 A 股日频数据，“应该存在的日期”应来自交易日历，周末不能作为交易日展示或采集。

## 8. 基本业务流程

项目要实现的最小完整闭环：

```text
创建数据集
→ 配置采集器
→ 生成采集计划
→ 采集到临时区
→ 字段对齐与技术标准化
→ 数据质量核验
→ 按存储策略写文件
→ 原子发布
→ 更新 Catalog
```

### 8.1 首次采集

首次采集需要用户选择：

- 数据集；
- 采集器；
- 开始时间；
- 结束时间；
- 必要的供应商参数。

### 8.2 增量更新

增量更新由系统根据预期分区和 Catalog 覆盖情况自动计算未采集部分，包括历史中间缺口，而不只是最新日期之后的数据。

计划支持的任务类型：

```text
INITIAL      首次初始化
INCREMENTAL  新增数据和历史缺口补充
REPAIR       修复指定范围
REPLACE      重建指定范围
```

### 8.3 手动文件入库

手动入库不是绕过采集流程的特殊通道。任务目的与数据获取方式是两个独立维度：

```text
任务目的：INITIAL / INCREMENTAL / REPAIR / REPLACE
输入方式：COLLECTOR / FILE_IMPORT
```

手动文件入库流程：

```text
创建 FILE_IMPORT 任务
→ 上传文件到 staging
→ 记录文件名、大小和 SHA-256
→ 解析与字段对齐
→ 数据质量校验
→ 写入正式文件
→ 更新 Catalog
```

手动入库可以用于首次初始化、缺口修复或范围替换，但同样必须经过后续校验与发布流程。

### 8.4 服务器目录导入与历史迁移

浏览器上传只适合少量临时文件，不作为大规模 L2 历史数据迁移方案。历史数据先使用
`rsync`、SFTP、共享存储等系统工具迁移到 QuantStone 所在 Linux 服务器；文件传输与
QuantStone 入库是两个独立步骤。

服务器目录导入由用户显式创建任务，并调用绑定的专用目录扫描器：

```text
选择目标数据集和扫描操作
→ 扫描服务器允许访问的源目录
→ 按来源规则识别市场、日期和文件
→ 生成不可变的待导入文件清单
→ 审核文件内容和数据集契约
→ 发布或登记正式 Parquet
→ 更新 Catalog
```

不同历史来源可以使用不同扫描器，因为目录层级、文件名、压缩方式和沪深拆分规则可能
不同。扫描器只负责理解外部目录并生成清单，不以目录现状直接推断 Catalog 覆盖，也不在
系统启动时自动遍历磁盘。文件清单生成后，审核和发布继续复用数据集现有流程。

目录扫描器使用显式的 `scanner_key + operation` 注册，operation 声明目标数据集和文件名。
当前已实现 `l2_sz_baidu` 和 `zhongtai_l2_sz` 扫描器，各包含 `import_order` 和
`import_trade` 两个操作；源目录
必须位于数据根目录的 `imports/` 或 `QUANTSTONE_IMPORT_ROOTS` 配置的允许根目录内。
导入任务使用独立 `ImportJob` 状态：

```text
created → scanning → review_ready → importing → succeeded/failed
                                 ↘ cancelled / cancelling
```

产品界面不单独暴露“目录导入”模块。用户在“创建采集任务”中选择“服务器目录”，填写扫描器、
源目录、移动/复制方式和可选日期范围。创建时立即同时建立 CollectionJob 与内部 ImportJob；
CollectionJob 在统一任务表中依次显示 `scanning → review_ready → importing → succeeded/failed`，
确认导入、取消、扫描清单、执行明细和审核报告都从这条任务记录操作。后端保留 ImportJob 作为
Manifest 扫描快照，因为它与 Collection Run 职责不同；它不再有独立产品列表。目录任务目的会
传入 CollectionJob，不再一律记录为首次采集。

扫描阶段按交易日期目录识别 `l2_order.parquet` / `l2_trade.parquet`，检查 Parquet Schema、
行数、分区日期和契约要求的非空字段，生成不可变清单 `imports/jobs/<job_id>/manifest.json`。
已有 Catalog 分区的日期标记为 `duplicate`，导入时跳过。执行导入前重新校验源文件大小和
mtime；目录导入默认将文件原子移动到 staging，再由 L2 审核器复核，最后复用
`publish_partition` 写正式
目录和 Catalog。源目录沿用 `YYYYMMDD` 命名，Manifest、Catalog 和 Collection Run 的日期
分区键统一保存为 ISO `YYYY-MM-DD`，以便与交易日历和覆盖热力图直接匹配；物理文件路径
中的日期目录也统一为 `YYYY-MM-DD`。启动迁移会原子移动历史 `YYYYMMDD` 目录并同步更新
Catalog 和 Collection Run 路径。用户也可选择复制模式以保留源文件。移动模式要求源目录与数据
根目录位于同一文件系统，不能原子移动时明确失败，不自动退化成耗时复制；审核或发布失败时
将尚未成功发布的文件恢复到原路径。受信任的服务器目录导入不计算完整文件 SHA-256，
`catalog_files.sha256` 与 `catalog_partitions.sha256` 保存空字符串表示未计算，避免为每个超大
Parquet 再做一次全文件顺序读取；普通采集、浏览器上传和年度合并仍计算 SHA-256。导入任务和
采集、合并共用同一个后台单工作线程。

当前 L2 审核器检查 Schema、空值、行数和分区日期，不对上亿行的主键组合做全量唯一性扫描；
主键唯一性应在转换脚本或一次性离线校验中确认。

## 9. 采集器原则

- 采集器负责和外部供应商、文件或下载渠道交互；
- 采集器输出先进入 staging，不得直接写正式数据目录；
- 供应商接口和目标数据集通常一一对应；
- 如果一个供应商产品以文件交付，采集器需要负责下载、解压、识别日期和文件清单；
- 百度网盘等交付方式属于采集器配置；
- 密钥、Cookie、网盘账号等敏感配置不得写入 Git；
- 采集结果必须经过对齐和核验后才能发布。

数据集在创建和启用前应已经明确目标 Schema，并绑定对应的采集器与审核器。采集任务
只选择数据集并提供本次运行参数，例如日期或供应商查询范围，不重复描述采集代码。
采集器执行数据集预先约定的获取逻辑并写入 staging；审核器随后打开暂存数据，按照
数据集契约检查字段、主键、空值、完整性和业务异常。公共审核规则可以复用，但每个
数据集允许增加专用规则。

### 9.1 采集器注册模型

采集器必须通过注册模型显式描述，不通过目录或数据集 ID 猜测实现：

```text
collector_key
└── operation
    ├── 参数定义
    ├── 执行入口
    └── 输出数据集 ID 列表
```

一个 operation 对应一个具体的可调用采集函数，注册模型不再对外增加重复的 handler
概念。数据集按照任务目的保存 `collector_key + operation` 绑定，例如首次采集和增量更新
可以分别绑定不同操作。系统根据“数据集 + 任务目的”找到采集入口，并校验 operation 的
目的与绑定一致、输出列表包含当前数据集。一个操作只声明一个输出时独立更新；声明多个
输出时自然形成联合更新，不再保存 `execution_mode`、`run_group` 或重复的 `output_key`。

采集器代码是否放在同一个文件不影响运行关系。例如 TuShare 的日线和股票列表可以由
同一个采集器注册为两个独立操作；Wind 深市 L2 每日压缩包则注册为一个操作并声明逐笔委托、
逐笔成交两个输出数据集。用户从任一输出数据集发起任务，都会创建同一个联合任务；采集器只
下载和解压一次，并生成两个暂存产物。执行器分别按各自契约审核，全部通过后再发布两个输出。
数据集启用时必须完成绑定存在性和输出归属的双向校验。

每个采集器在自己的模块中导出一个 `CollectorDefinition`，总注册表只显式导入并汇总，
不自动扫描目录。系统启动时校验采集器 key、operation key、可调用函数、输出数据集和
参数名称。前端只能查看已经由代码注册的采集器，不能凭空创建 Python 函数。

数据集到采集器的绑定只保存：

```text
purpose + collector_key + operation + parameters
```

其中 `parameters` 是数据集级默认参数；采集任务提供本次运行参数，系统合并后按照
operation 参数定义校验。凭证、限流和重试不属于数据集绑定关系：凭证由采集器自行读取，
限流与重试策略由 operation 注册声明，由执行框架统一执行。

当前实现已经提供代码采集器注册表，并在数据集契约中按任务目的保存操作绑定。TuShare
股票列表目前分别注册 `stock_basic_initial` 和 `stock_basic_incremental` 两个具体入口。每次快照分别
请求 `L`（上市）、`D`（退市）和 `P`（暂停上市）三种状态并合并，不能依赖空状态参数推测
“全部”。首次采集与增量更新都生成包含全部状态的完整快照。项目预置契约保留 TuShare
`stock_basic` 返回的 17 个字段；其中 `list_date` 和 `delist_date` 在落盘时技术标准化为日期类型，
其余字段保持供应商字段名与字符串语义。兼容代理若把退市股票的 `symbol` 序列化为浮点数，
采集器从同一行 `ts_code` 的点号前部分恢复代码，避免产生 `.0` 或丢失前导零；供应商原本返回
的空值保持为空，不用 `ts_code` 补值。

TuShare `index_basic` 同样采用完整快照：每次分别请求 `CSI`、`SSE`、`SZSE`、`SW`
四个市场并按 `ts_code` 去重，避免接口默认只返回 SSE。日期字段转换为
Parquet `date`，其余字段保持供应商语义；首次和增量都替换单个快照文件。单个市场按接口
8,000 行上限使用 `offset` 分页，不能把首批恰好 8,000 行当作完整结果。虽然官方把
`base_date/base_point/list_date` 标为必选，真实历史记录仍存在空值，契约按真实数据允许为空。

TuShare 主要指数日线使用数据集 ID `tushare.cn.index.index_daily`，契约字段为
`ts_code/trade_date/open/high/low/close/pre_close/change/pct_chg/vol/amount`，主键
`ts_code + trade_date`，按交易日分区，存储策略 `yearly_with_delta` 并启用年度合并。
当前清单包含 13 个指数：上证、深证成指、沪深300、中证500/1000/2000、上证50、创业板指、
科创50、创业板综、深证A指、中证800、中证全指。首次采集按年拉取：非 CSI 指数合并成一组、CSI 指数逐个请求，每年 3 次调用，结果按年
缓存在进程内，再逐日写入分区；增量更新才按交易日请求一次 `index_daily(trade_date=...)`。
本地只保留清单内的指数；清单中 `start_date` 之前的指数自动跳过，不参与该日校验；到达
`start_date` 后缺失才失败，不静默少写。

指数清单保存在采集器同目录的 `index_daily_universe.json`，每项包含 `ts_code`、`name` 和
`start_date`，不写死在采集函数里。`start_date` 不能直接取 `index_basic` 的 `base_date` 或
`list_date`，必须以 `index_daily` 实际返回的最早 `trade_date` 为准；代理限制单次日期范围
为 3,000 天，探测时需要分段向前/向后查询。新增指数时先探测并写入准确 `start_date`，再运行
契约和采集器测试，最后提交覆盖历史范围的 repair 任务重建受影响分区；`start_date` 之后
缺失才失败，之前自动跳过。该流程不改变 Schema 和主键，但新增代码仍必须走 Git 审核。

TuShare `etf_basic` 使用数据集 ID `tushare.cn.etf.etf_basic`，存储为单个 snapshot，
主键 `ts_code`。契约保留接口的 14 个基础字段，`setup_date/list_date` 标准化为日期类型，
`mgt_fee` 为 float64，其余保持供应商字符串语义。首次和增量都分别请求 `L`、`D`、`P`
三种状态并按 `ts_code` 去重，不能用默认状态推测“全部”。接口当前同时返回交易所代码
（`.SH/.SZ`）和场外基金代码（`.OF`），也包含带字母后缀的代码（例如 `159908J.SZ`），
采集器按供应商原值保留，不在基础信息层过滤；需要交易所 ETF 时由使用方按代码或交易所筛选。

TuShare `fund_daily` 使用数据集 ID `tushare.cn.etf.fund_daily`，按交易日日分区，
主键 `ts_code + trade_date`，存储策略 `yearly_with_delta` 并支持年度合并。首次、增量
和 repair 都按交易日请求一次，保存接口返回的全部场内基金；接口虽然名为 ETF 日线，
实际也会返回封闭式基金等其他场内基金，因此基础信息层不按 `etf_basic` 反向过滤。
字段保持供应商语义：`vol` 单位为手，`amount` 单位为千元。

TuShare `fund_adj` 使用数据集 ID `tushare.cn.etf.fund_adj`，按交易日日分区，
主键 `ts_code + trade_date`，存储策略 `yearly_with_delta` 并支持年度合并。字段为
`ts_code/trade_date/adj_factor`。接口单次最多返回 2,000 行，采集器使用 `offset`/`limit`
分页，直到返回不足一页为止；不能只取第一页，否则会漏掉超过 2,000 只基金的日期。

TuShare `etf_limit` 使用数据集 ID `tushare.cn.etf.etf_limit`，按交易日日分区，
主键 `ts_code + trade_date`，存储策略 `yearly_with_delta` 并支持年度合并。字段为
`ts_code/trade_date/pre_close/up_limit/down_limit/asset_type/exchange`；单次接口上限
3,000 行，当前每日约 2,200 行，按交易日请求一次即可。交易所字段是 `SSE`/`SZSE`，
不是股票接口常用的 `SH`/`SZ`。

TuShare `stk_limit` 使用数据集 ID `tushare.cn.stock.stk_limit`，按交易日日分区，
主键 `ts_code + trade_date`，存储策略 `yearly_with_delta` 并支持年度合并。字段为
`ts_code/trade_date/pre_close/up_limit/down_limit/asset_type/exchange`；接口单次上限
5,800 行，当前每日约 5,600 行，交易所字段为 `SSE`/`SZSE`/`BSE`。

TuShare `suspend_d` 使用数据集 ID `tushare.cn.stock.suspend_d`，按交易日日分区，
主键 `ts_code + trade_date + suspend_type`，存储策略 `yearly_with_delta` 并支持年度合并。
字段为 `ts_code/trade_date/suspend_timing/suspend_type`；同日同股票可能同时有 S 和 R，
不能只用 `ts_code + trade_date`；`suspend_timing` 仅在日内停牌时有值，供应商可能返回
单个区间、多个区间或带秒的时间，格式不稳定，审核器不做时间格式强校验。`suspend_type`
为 `S`（停牌）或 `R`（复牌）。

THS 板块历史成分使用数据集 ID `tb_lqsj_ths.cn.index.constituent_stocks`，
按交易日日分区，主键 `trade_date + index_code + stock_code`，一行一只股票，
存储策略 `yearly_with_delta` 并支持年度合并。数据源为
`/api/index/ths_constituent_stocks_history`：按交易日返回板块列表，每个板块包含
`stocks` 数组，采集器展开数组并按三元组去重。历史接口不是所有宽基指数都有数据，
不能以当前板块分类快照推断历史成分；不保存股票名称，需要时关联 `stock_basic`。
供应商早期数据会返回无交易所后缀的股票代码（如 `688001`），采集器按代码段补齐为
`688001.SH` 等标准后缀后再审核。历史接口个别日期没有任何板块/成分（返回
`total=0`），采集器将该日标记为 skipped，不发布空分区，任务继续后续日期。

供应商 sbkj2077 的 A 股 1 分钟线使用数据集 ID
`tb_sbkj2077.cn.stock.minute_1m`，范围仅沪深股票，
默认不复权，不保存名称（名称通过 `stock_basic` 关联）。字段为
`ts_code/trade_date/bar_time/open/high/low/close/volume/amount/pct_chg/amplitude`，
主键 `ts_code + trade_date + bar_time`，按交易日日分区，不做年度合并；`bar_time` 是
`HHMMSS` 整数，`volume` 单位为手，`amount` 单位为元。数据源为百度分享链接：首次采集读取分享中的
`沪深股票/1分钟_按年汇总/YYYY_1min.zip`，增量读取
`沪深股票/每日更新/1分钟/YYYY-MM/YYYYMMDD_1min.zip`。采集器按需只转存当前一个
zip 到 `/quant-data/A股分钟数据/年数据` 或 `/quant-data/A股分钟数据/日数据`，下载后保留
该转存文件，分享源不动。首次采集在进程内按年构建日分区
缓存，逐日发布；增量只生成当天分区。发布后清理本地下载包、解压文件和已处理日缓存，
百度网盘转存文件保留。repair 操作复用增量单日实现，不误用按年首次批量。该采集器使用可选 `minute` 依赖中的 DuckDB 处理数万只股票的年度
CSV；同一分钟数据集不添加市场后缀，未来北交所若契约一致可直接并入，只有契约分叉时才
使用 `.bj` 后缀。供应商年度 CSV 的未使用“名称”列可能包含未转义双引号；读取时固定逗号
分隔、禁用引号语义，先按字符串读取，再显式转换契约字段。列数或契约字段类型错误仍须失败，
不得使用 `ignore_errors` 丢弃记录。年度转换成功后清理 zip、解压目录和 DuckDB 临时文件；
转换失败时保留这些现场，供修复后直接重试，避免重复下载数 GB 年度包。

淘宝供应商集合竞价过程数据使用 `tb_lhsjk.cn.stock.auction_process`，按交易日日分区并采用
`yearly_with_delta`。源字段映射为 `ts_code/trade_date/event_time/event_seq/matched_amount/
matched_volume/unmatched_volume/book_side`；主键为
`ts_code + trade_date + event_time + event_seq`。北交所同一证券同一时间可能有多条不同记录，
必须全部保留并以稳定排序生成 `event_seq`。首次采集优先复用 `YYYYMM.zip` 月包，月包不存在时
回退 `YYYYMMDD.csv` 单日文件；范围补采/修复复用相同月包逻辑，增量使用单日文件。首次发布
完成后，历史月份通过“范围补采 / 修复”入口继续采集，不重复开放首次采集。缓存统一位于
`cache/auction_process/{monthly,extracted}`，切换月份时清理旧月份，成功解压后删除月压缩包。

TuShare 股票曾用名使用数据集 ID `tushare.cn.stock.namechange`，保留官方
`ts_code/name/start_date/end_date/ann_date/change_reason` 六个字段，日期字段在落盘时标准化为
日期类型。该接口可以不传股票代码和日期直接返回全部历史记录；首次采集与增量更新都无参数
获取全量，并替换一份完整 snapshot。数据不按股票分区，避免产生数千个小文件。复合主键为
`ts_code + start_date + name`；`end_date` 允许为空，表示该名称当前仍然有效。审核要求非空数据、
契约字段完整、主键非空且唯一。

TuShare A 股交易日历使用数据集 ID `tushare.cn.stock.trade_cal`，默认采集 SSE 日历；TuShare
官方说明沪深北股票交易所日历一致，因此不按市场拆分。该数据集采用完整快照存储，首次采集
接受起止日期，增量更新重新生成完整快照。当前账号的 `trade_cal` 权限限制为每小时一次，
不得按年份拆成高频连续请求。兼容代理将单次日期范围限制为 3,000 天，因此增量更新只请求
截至目标日期的最近 3,000 天，并用该窗口替换当前快照中的同范围记录；窗口之前的历史记录
原样保留，合并后仍发布为一份完整快照。增量更新缺少已有快照或窗口返回 0 行时拒绝发布。

TuShare 历史每日 ST 列表使用数据集 ID `tushare.cn.stock.stock_st`，保留官方
`ts_code/name/trade_date/type/type_name` 五个字段，只将 `trade_date` 技术标准化为日期类型。
数据按交易日分区，主键为 `ts_code + trade_date`，采用 `yearly_with_delta` 布局并引用 A 股
交易日历；首次与增量采集均按交易日调用 `stock_st`，审核 Schema、主键唯一性、分区日期和
TuShare 股票代码格式。该数据集在存储策略中显式配置 `allow_empty_partitions=true`：某交易日
没有 ST 股票时仍发布 0 行分区并计为已覆盖。日 K 等不允许空分区的数据集保持默认值 `false`，
0 行仍审核失败。分区采集由存储策略中的逻辑分区字段和布局识别，不按数据集 ID 硬编码。

TuShare A 股复权因子使用数据集 ID `tushare.cn.stock.adj_factor`，保留官方
`ts_code/trade_date/adj_factor` 三个字段，主键为 `ts_code + trade_date`，并要求复权因子非空且
大于 0。该数据集与日 K 使用同一 A 股交易日历、交易日分区和 `yearly_with_delta` 布局；首次采集
按交易日获取与日 K 相同的历史范围，增量采集从当前水位后的交易日继续。每个交易日通过一次
`adj_factor(trade_date=...)` 获取全市场数据，不按股票代码循环。采集请求通过 TuShare 供应商共享
并发门串行发送；当前代理实测连续约 180 次请求后返回英文限流提示，因此 `adj_factor` 使用每分钟
150 次的保守滑动窗口。中英文限流响应均进入通用等待重试机制。
网络读取超时同样属于可重试错误；`adj_factor` 的单分区请求最多尝试 5 次，避免长历史任务因一次
瞬时超时整体终止。

TuShare 网络入口由可选环境变量 `TUSHARE_API_URL` 统一配置，默认使用官方
`https://api.tushare.pro`。代理入口只改变传输路径，不改变供应商身份；`stock_basic`、`stock_st`、
`daily`、`trade_cal`、`namechange` 和 `adj_factor` 必须共享同一入口配置。运行记录的 provenance 保存实际 API URL，但不得
记录 Token。

所有以日期作为逻辑分区的数据集都必须在存储策略中显式配置 `calendar_dataset_id`。系统不再
用“周一至周五”推测交易日，也不通过数据集名称隐式寻找日历。启用日期分区数据集时，所引用
的交易日历必须已创建、已启用，并且契约至少包含 `cal_date` 与 `is_open` 字段；创建采集或
手动入库任务时，日历还必须已有正式发布的快照。Planner 只为 `is_open = 1` 的日期生成运行，
并在日历缺失、文件缺失或覆盖范围不足时停止任务，向用户说明应先创建、采集或更新哪个日历。

采集器实现归属于采集能力，放在对应采集器模块中，不再放入 `datasets/` 代码目录。例如：

```text
collectors/tushare_cn_stock/
├── definition.py
├── daily.py
└── stock_basic.py
```

运行中的数据集契约保存在 Registry 数据库中。代码只为明确选入项目的常用数据集保存预置
契约，用作显式创建草稿的模板，不作为运行时契约副本。采集器目录名由采集能力决定，一个
采集器可通过多个 operation 输出多个数据集。

### 9.2 执行框架：限流与重试

所有采集调用都经过统一的执行入口，不在各采集器里手写 `sleep` 或重试循环：

```text
operation 声明 RateLimit + RetryPolicy
        ↓
run_operation：限流等待 → 调用 → 限流/网络错误按退避重试
```

- 限流按滑动窗口计算：任意 `period_seconds` 内最多放行 `calls` 次；达到上限时等待最早
  一次调用离开窗口，而不是让任务失败。
- 相同 `scope` 的操作共享同一个窗口。TuShare `daily` 与 `stock_st` 的首次采集和增量更新
  都使用 `scope = "daily"`，合计不超过账号限制（当前为每分钟 50 次）。
- 供应商返回限流错误、超时、`URLError`、底层连接中断（包括
  `ConnectionResetError`）或响应体未传完（`IncompleteRead`）时，执行框架按
  `RetryPolicy` 指数退避，单次等待受
  `max_delay_seconds` 约束；业务校验错误立即失败，不做无效重试。
- 网络、上游 HTTP 和供应商限流错误在重试耗尽后统一转换为中文失败原因，并同时写入任务、
  运行记录和日志。由于执行接口已经异步返回 `202`，供应商故障不再作为该 HTTP 请求的
  `500/502` 返回，而由前端轮询任务状态后展示。
- 每次限流等待和重试调度都写入结构化日志（`rate_limit_wait`、`operation_retry_scheduled`），
  便于排查长任务耗时。
- TuShare 除“每分钟/频率/访问次数”外还会返回“请求额度暂不可用，请稍后重试”；该文本必须
  归入可重试的限流异常，不能按普通采集失败立即终止。`index_daily` 增量采用 20 次/分钟，
  首次按年加载用 15 次/分钟的年度窗口（每年 3 次请求），并保留更长的重试退避。
- 限流器是进程内状态，多进程部署时必须改为共享限流，否则每个进程各自计算额度。
- 所有 TuShare 采集器通过共享 HTTP 客户端请求；供应商级并发门固定为 1，因此不同代码文件、
  不同接口和不同任务不会同时向同一 TuShare 账户发出 HTTP 请求。并发门只覆盖单次网络请求，
  Parquet 转换、审核、退避等待不占用并发槽；每分钟频率限制继续独立生效。

后台执行保持单进程，但不设置统一工作线程上限；每个已提交任务拥有独立线程。不同数据集可以
并行处理，同一数据集的采集、目录导入和年度合并通过资源锁串行执行，避免同时修改 Catalog 和
物理文件。`POST .../execute` 只负责把任务改为 `QUEUED` 并返回 `202`，线程取得数据集资源后
再开始处理；等待同一数据集资源的任务仍可在开始前取消。分区成功即发布并写入 Catalog，因此
任务中断后新任务从 Catalog 水位继续，不会重复采集已发布分区。

## 10. 标准化与质量校验

建议按以下顺序处理：

1. 读取供应商结果；
2. 字段名映射；
3. 类型、日期、时间和编码转换；
4. 供应商特殊值与空值处理；
5. Schema 校验；
6. 主键重复检查；
7. 非空与取值范围检查；
8. 日期覆盖和预期标的覆盖检查；
9. 数据集自定义业务规则检查；
10. 生成 Validation Report。

校验失败的数据应留在 staging 或 quarantine，不得对正式 SDK 查询可见。

每个数据集默认只有一个审核器，系统直接以 `dataset_id` 查询审核器注册表，不保存额外的
`reviewer_key`。审核器代码严格映射数据集 ID，例如：

```text
reviewers/tushare/cn/stock/daily/
├── definition.py
└── reviewer.py
```

字段存在性、主键、非空和分区日期等通用检查放在 `reviewers/checks.py` 复用；每个数据集
审核器负责组合通用检查和自己的业务规则。审核器只读取 staging 文件并返回结构化报告，
不移动正式文件，也不修改 Catalog。

## 11. 逻辑分区与物理文件

必须区分：

- **逻辑分区**：系统理解和管理的最小覆盖单位，例如一个交易日；
- **物理文件**：实际存储文件，一个文件可能包含一天、一个月、一年或多个日期。

因此，即使某个数据集使用“多日单文件”，Catalog 仍应能够按交易日记录覆盖情况。

需要支持的文件组织方向：

- 单日单文件；
- 单月单文件；
- 单年单文件；
- 多日单文件；
- 增量小文件加定期合并。

Parquet 不适合原地修改。发生历史修订时，可选策略包括：

- 重写包含该分区的完整文件；
- 写增量文件，查询时合并；
- 先写增量文件，之后定期压缩合并；
- 写新版本并保留旧版本。

具体策略模型尚未最终确定，实现时应保持可扩展，不要先写死为单一方案。

### 11.1 数据集存储策略

数据集启用前应明确存储策略，至少包括逻辑分区字段、物理布局、写入策略和可选合并策略。
采集器统一产生 staging Parquet，最终文件组织由 Storage Writer 决定。当前支持的策略模型：

```text
daily                单日 Parquet
yearly_with_delta    年度主文件 + 日增量 Parquet
snapshot             完整快照 Parquet
```

TuShare 日 K 当前采用 `trade_date` 逻辑分区、`yearly_with_delta` 布局和
`replace_partition` 写入。每日数据审核通过后立即发布为 delta，Catalog 逐日登记覆盖。

物理文件已与逻辑分区分开建模：`catalog_files` 保存路径、行数、体积和校验和，
`catalog_partitions` 通过 `file_id` 指向文件，因此一个文件可以承载多个分区。统计行数、
体积和缺失文件时按文件去重，不会因为多个分区共用一个文件而重复累加。

多块存储介质的扩展方向是 **storage root**，不是“物理硬盘”或“多个 SQLite 数据库”。
程序只应知道若干可配置的根路径，物理盘、LVM、HDD/SSD 的差异属于部署层。规划中的模型：

```text
storage_roots(id, name, path, enabled, priority)
catalog_files(root_id, relative_path, ...)
真实路径 = storage_roots[root_id].path + catalog_files.relative_path
```

现有数据默认归入第一个 root，不要求搬迁；同一逻辑数据集的不同分区可以选择不同 root，
读取、发布、删除、合并、扫描、预览都必须通过 root 解析路径。旧记录可以继续以
`data_root` 作为默认 root 保持兼容。不得为每块盘建立独立 Catalog 数据库，否则跨数据集的
查询、覆盖统计和删除审查都需要联邦化。该能力尚未实现，具体根路径和分片策略待用户确认。

年度合并由 `POST /api/v1/datasets/{dataset_id}/compact?year=YYYY` 提交为持久化
`MaintenanceJob`，接口立即返回 `202 + queued`。`POST .../compact-all` 会扫描 Catalog 中
尚未指向年度文件的年份，为每个待合并年份创建一个任务；已有排队或执行中任务的年份会被
跳过。前端提供“自动合并全部年份”，不需要逐年在年份输入框中提交。维护任务与采集任务共用同一个单工作线程
后台队列，避免采集和合并同时修改 Catalog 或物理文件。数据集详情负责展示最近维护任务，
前端轮询 `GET /api/v1/maintenance-jobs?dataset_id=...`；排队任务可以取消，合并一旦开始则不
允许中断，以免在文件替换临界区留下不确定状态。

后台任务先冻结该年度全部 Catalog 分区的文件、行数、采集运行和发布时间快照，再按文件分批读取，
只写出当前仍由该文件承载的日期，避免一次性把整年载入内存。候选年度文件必须逐日核对分区集合与
Catalog 行数；发布前在 Catalog 短事务锁内重新读取分区快照，任何日期在合并期间发生变化都拒绝
发布并要求重新提交。验证通过后替换年度文件，在同一事务中把整年分区统一指向它；数据库提交失败时
恢复原年度文件。Catalog 切换成功后才归档不再被引用的 delta，清理失败只记录警告，不回滚已经安全
发布的年度文件。旧文件移动到 `revisions/<dataset_id>/<year>/` 保留而不删除。合并的目的是减少小文件数量和读取时的
文件打开次数，不提供版本回滚或历史快照能力——需要回滚时从 revisions 目录人工恢复。
旧 delta 文件移走后，从原文件目录向上删除空日期、年份和 delta 目录；遇到非空目录立即
停止，且不得越过当前数据集目录边界。空目录不属于 Catalog 内容，不应长期保留。

如果年度文件生成后又有单日或日期范围分区被修复，再次合并必须以 Catalog 当前指向为准：读取已有
年度文件中仍由它承载的日期，排除已改指向新 delta 的旧日期，再加入最新 delta。写入前必须
校验 Catalog 中该年度的每个逻辑分区都能在合并结果中找到，且逐日行数完全一致；不得只合并新增 delta 后让全年
分区共同指向一个不完整文件。已有年度文件覆盖前应先移入 `revisions/`。

按日期分区的数据集在采集任务中提供“缺口修复”。修复必须明确填写开始日期和结束日期，单日修复时
两者相同；系统按交易日逐日重新采集、审核并发布新的 delta，通过 Catalog 替换对应逻辑分区，不直接
修改年度 Parquet。契约存在显式 `repair` 绑定时使用该绑定；没有时复用 `incremental` 绑定，若只有
`initial` 则复用 `initial`。快照数据集不自动获得这一回退能力。

读取时按 `file_id` 分组，每个文件只打开一次，再按分区字段过滤出行；两年数据只会打开
两个文件。合并后总行数不变，体积因减少文件头和重复字典而下降。

读取必须以 Catalog 完整性为前提：查询范围内任一 Catalog 文件不存在时，整个读取请求返回
`409` 并列出缺失路径，不得静默跳过后返回残缺数据。日期过滤应尽量下推到 Parquet/Arrow，
`limit` 在 Arrow 表阶段生效后才能转换为 Python 对象；达到行数上限后不再打开后续文件。

供应商原始文件只作为运行期临时文件。完成 Parquet 转换并记录来源元数据后删除；失败时
可短期保留并由清理策略回收。

## 12. 发布原则

- 正式文件写入成功后，才更新 Catalog；
- Catalog 更新应具有事务性；
- 文件和 Catalog 任一失败，都不能让半成品对外可见；
- 只有校验通过并成功登记 Catalog 的数据才算“已采集”；
- 历史文件被替换时应保留修订或版本线索；
- SDK 只能读取已发布数据。

发布器与审核器分离。审核通过后，通用发布服务根据数据集的 `storage_policy` 选择目标路径，
移动文件并更新 Catalog。发布代码按存储策略组织在 `publishing/`，不为每个数据集复制一套
发布器。当前已拆出路径解析、Catalog 写入和发布服务；完整的跨文件系统原子恢复仍待实现。

### 12.1 结构化日志

应用日志写入 `<data_root>/logs/application.log`，采用 JSON Lines 和大小轮转。所有包含
`job_id` 的记录同时写入 `<data_root>/logs/collection/<job_id>.log`，便于逐任务排查。
采集、审核、发布、文件暂存、API 写请求和未处理异常都应记录明确的事件名称及必要上下文。
Token、密码、Cookie、Authorization 等敏感字段在格式化阶段统一脱敏，禁止写入日志。

日志用于详细运行诊断；数据库任务、Run 和 Catalog 记录用于业务状态与审计，两者不能互相
替代。前端任务详情将两者分为“执行明细”和“运行日志”：前者展示分区状态与业务结果，
后者通过 `GET /api/v1/collection-jobs/{job_id}/logs` 读取最近的 JSON Lines 事件，展示采集、
审核、发布、限流等待和自动重试过程。日志接口只允许读取数据库中存在的任务，默认返回最近
500 条、最多 2,000 条；Token 等敏感字段仍在写入文件前统一脱敏。

## 13. 状态模型

### 13.1 数据集状态

```text
DRAFT       草稿，可修改和删除
ACTIVE      已启用，可创建采集任务
PAUSED      暂停采集
DEPRECATED  停止使用
```

当前已实现 `DRAFT` 和 `ACTIVE` 的主要行为：草稿可以修改完整契约并删除；启用后仍可修改
显示名称和说明，但数据集 ID、供应商、区域、品种、市场、现有 Schema、主键、采集绑定和
存储策略保持不可直接修改。实质契约变化必须创建独立的新数据集，不能覆盖已有契约和已发布
数据；新旧数据集不维护版本关系。

### 13.2 数据集物理删除

数据集删除采用两阶段流程，且所有状态的数据集都必须使用同一流程：

1. 用户可以在目录中批量选择数据集；
2. 后端生成影响审查，汇总任务、运行、Catalog、行数、物理文件数和空间；
3. 存在排队、运行或取消中的任务时禁止删除；
4. 数据集仍被未纳入本次删除的日期分区数据集作为交易日历引用时禁止删除；
5. 审查返回与当前影响快照绑定的令牌和完整确认文字；执行时重新审查，状态变化会使令牌失效；
6. 用户必须原样输入包含全部数据集 ID 的确认文字；
7. 文件先移动到数据根目录内的临时删除区，数据库提交失败时恢复文件，提交成功后再最终清除。

删除范围包括数据集及字段契约、采集任务与运行、维护任务、Catalog 文件与分区记录、任务日志、
staging、正式数据目录和 revisions。应用公共日志不会随单个数据集删除。旧的单数据集直接删除接口
不得绕过审查流程。

### 13.3 采集任务状态（规划）

```text
CREATED
→ PLANNING
→ FETCHING
→ NORMALIZING
→ VALIDATING
→ WRITING
→ PUBLISHING
→ SUCCEEDED
```

任一步失败进入：

```text
FAILED 或 QUARANTINED
```

任务状态和数据分区状态应分别管理。

当前手动文件导入已先实现两个输入准备状态：

```text
AWAITING_FILE  等待用户上传文件
STAGED         文件已进入 staging，尚未校验和发布
```

执行期状态已实现：

```text
QUEUED       已进入后台队列，等待工作线程
RUNNING      正在执行采集
CANCELLING   已请求取消，等待当前分区处理完成
CANCELLED    已取消
```

- 排队任务可以在开始前直接取消；进入执行后采用协作式取消。
- 取消是协作式的：执行器在每个分区开始前检查取消请求，当前分区完成后停止；已发布分区
  保留在 Catalog 中，不会被回滚。取消请求先登记在进程内，再尝试持久化 `cancelling`；
  SQLite 状态写入遇到短暂锁冲突时不阻断取消，工作线程会在分区边界写回 `cancelled`。
  日常执行在调用供应商前提交分区开始状态，避免长事务阻塞取消等写操作。
- 快照类任务只有一次供应商调用，调用期间不持有 SQLite 写事务；取消请求可以同时落库，
  并在供应商调用返回后、审核后和发布前的边界生效。取消后删除本次 staging，不审核、不
  发布，任务和运行记录都进入 `CANCELLED`。任务一旦进入发布临界区则拒绝取消，避免成功
  发布后被覆盖成 `CANCELLING`。
- 任务进度由分区运行记录统计：`GET /api/v1/collection-jobs/{id}/progress` 返回预期分区
  总数（来自交易日历）、已发布数、失败数、最新分区和百分比。进度接口同时返回
  `started_at`、`finished_at`、`elapsed_seconds`、`eta_seconds`、`expected_finish_at` 和
  `eta_basis`：日分区任务按已处理分区的平均耗时估算剩余时间；快照任务使用同一
  `collector_operation` 最近成功任务的中位耗时；样本不足时只标记为 `insufficient_data`，
  不虚构完成时间。
- 任务记录接口使用 `limit` / `offset` 分页并返回 `total`，默认 20 条、最大 200 条；
  分区运行明细同样分页，默认 100 条、按分区倒序，前端通过“加载更多”读取更早分区。
  翻页和轮询只刷新当前页，不重复拉取全部历史记录。
- 任务记录可以删除，但只允许在非执行状态下删除；删除只移除任务和运行记录，不删除已
  发布的 Parquet 文件与 Catalog 记录。
- 任务记录保存任务级 `error`。所有采集执行路径都必须在异常退出时将任务持久化为
  `FAILED`，不能只依赖 HTTP 响应或日志；前端在任务明细中直接展示该错误。
- 应用启动时将上次进程遗留的 `QUEUED`、`RUNNING`、`CANCELLING` 任务标记为 `FAILED`，并说明任务因
  应用重启而中断。已经成功发布的分区仍然保留，后续通过新任务从 Catalog 水位继续。
- “重试”不修改原任务。失败、审核异常或已取消的采集器任务可以复制为一条新的 `CREATED`
  任务，新任务通过 `retry_of_job_id` 指向原任务，并完整保留原任务当时已经解析完成的采集器、
  operation、日期和参数。前端点击一次“重试”后创建该任务并立即执行；原失败任务继续保留
  错误和运行记录用于审计。
- 新启用且尚无已发布 Catalog 分区的数据集必须先完成一次 `initial` 任务。首次任务成功发布
  前，API 拒绝创建 `incremental`、`repair` 和 `replace` 任务；已有正式分区的数据集视为已完成
  初始化，以兼容迁移进来的历史数据。数据集详情直接展示契约中绑定的采集操作，并根据该
  状态启用“首次采集”或后续操作。

## 14. SDK 原则

第一阶段 SDK 应提供通用数据集访问，而不是假装所有供应商可以互换：

```python
client.describe("tushare.cn.stock.daily")
client.schema("tushare.cn.stock.daily")
client.coverage("tushare.cn.stock.daily")
client.read(
    "tushare.cn.stock.daily",
    start="2026-01-01",
    end="2026-11-17",
)
```

SDK 不应暗中拼接其他数据集或补充字段。

如果上层回测或实盘系统需要稳定统一接口，应由上层转换器或 Repository 层实现。是否在未来提供共享语义 SDK 仍为待定事项。

## 15. 代码、元数据与真实数据分离

代码仓库只保存：

- 源代码；
- 数据库迁移；
- 配置模板；
- 文档；
- 测试和少量测试样本。

真实金融数据不放在 Git 仓库中，应存放在用户配置的外部数据根目录或其他存储介质。

建议 Catalog 不保存写死的绝对路径，而保存：

```text
storage_id + relative_path
```

这样可以在不同机器、硬盘或 NAS 之间迁移。

外部数据目录的规划方向：

```text
<data_root>/
├── catalog/
├── datasets/
├── staging/
├── quarantine/
├── revisions/
└── logs/
```

该目录结构尚未正式实现，最终设计应结合 Catalog 和存储策略模块确定。

## 16. 当前代码结构

```text
quantstone-data/
├── docs/
│   ├── architecture-and-decisions.md
│   └── dataset-id.md
├── src/quantstone_data/
│   ├── collectors/               # 按采集能力组织
│   ├── reviewers/                # 按数据集 ID 组织
│   ├── publishing/               # 按存储策略发布
│   ├── collector_registry.py
│   ├── reviewer_registry.py
│   ├── database.py
│   ├── collection.py
│   ├── collection_schemas.py
│   ├── main.py
│   ├── models.py
│   ├── registry.py
│   └── schemas.py
├── tests/
│   ├── test_collection.py
│   └── test_registry.py
├── web/
│   ├── src/
│   ├── package.json
│   └── vite.config.ts
├── pyproject.toml
└── README.md
```

当前技术栈：

- 后端：Python、FastAPI、SQLAlchemy；
- 当前元数据库：SQLite；
- 前端：React、TypeScript、Vite；
- 数据文件规划：Parquet；
- 测试：pytest；
- Python 检查：Ruff。

Linux 常驻部署使用单个 `quantstone-data.service`：Vite 只负责开发和生成 `web/dist`，正式
运行时由 FastAPI 在 API 路由之后挂载构建产物，Uvicorn 同时提供管理界面、`/api/v1`、
`/health` 和 `/docs`，统一监听 5173。服务仍只允许一个 Uvicorn worker；用户级 systemd
服务加入 `default.target`，配合 `quantadmin` linger 实现服务器启动后自动运行。

SQLite 只用于当前单进程后端。每个连接启用 WAL、`busy_timeout=60000`、
`synchronous=NORMAL` 和外键检查。采集发布、目录导入发布与年度合并共享一把进程内 Catalog
短事务锁；文件下载、解析、审核和 Parquet 合并不占用这把锁。分区发布必须在锁内完成文件移动、
Catalog 更新和提交；数据库提交失败时先回滚 Session，再把刚移动的正式文件退回 staging，供
目录导入继续恢复到来源目录。任何失败事务在复用 Session 前必须显式 `rollback()`。这些约束
依赖单 Uvicorn worker；未来若改成多进程或多实例，必须迁移 PostgreSQL 或使用跨进程锁，不能
把当前进程锁当作分布式互斥。

随着模块增加，后端可以逐步拆分为：

```text
quantstone_data/
├── registry/
├── catalog/
├── collection/
├── validation/
├── storage/
├── publishing/
├── sdk/
└── api/
```

不要为了看起来完整而提前创建大量空目录；在模块开始实现时再拆分。

## 17. 当前已实现功能

截至本文档创建时，已经实现：

- Dataset Registry 的 SQLite 数据模型；
- 数据集创建、列表、详情；
- 草稿修改和删除；
- 数据集启用；
- 数据集 ID 结构校验；
- 字段唯一性、主键和时间字段校验；
- Schema v1 和字段保存；
- 中文数据集管理前端；
- 创建数据集表单和字段编辑器；
- 数据集详情、启用、草稿编辑和删除界面；
- 采集任务创建、列表和详情 API；
- `INITIAL`、`INCREMENTAL`、`REPAIR`、`REPLACE` 任务类型；
- `COLLECTOR` 和 `FILE_IMPORT` 两种输入方式；
- 手动文件上传到外部 staging，并记录文件大小与 SHA-256；
- 采集任务列表与创建页面；
- 手动文件选择、上传和 staging 状态展示；
- 后端自动化测试和前端生产构建。
- TuShare daily 按交易日生成 staging Parquet；
- 日 K Schema、主键、交易日期和空数据审核；
- 审核通过后发布到年度 delta 目录；
- Collection Run 与 CatalogPartition 基础记录；
- 数据集存储策略配置与前端展示。

当前 TuShare daily 已走通按交易日的 Parquet、审核、发布和 Catalog 闭环，trade_cal 与
stock_basic 已走通 snapshot 覆盖发布闭环。daily 已支持权威交易日历规划和年度合并；通用
Planner、进程崩溃后的完整发布恢复和 SDK 读取仍未实现。当前已经覆盖数据库提交失败时的文件
回退，但进程在文件移动与提交之间被强制终止时，仍需要后续恢复日志或启动对账机制。

## 18. 前端产品约定

- 左侧导航可以收起为图标栏，状态保存在浏览器本地；收起后鼠标悬停显示文字提示。
- 默认使用中文界面；
- 使用清晰的无衬线字体；
- 数字指标不使用装饰性衬线字体；
- 数据目录按品种组织，不复制其他系统的 L0/L1 数据分级；
- A 股基础信息、日线、分钟、逐笔等本质上都属于 A 股股票数据，应在品种层面保持同组；
- ETF、期货、港股等可以作为不同品种或区域展示；
- 市场只在确实影响数据契约时强调。

存储概览与 Catalog 分区查询保留为后端 API，但前端不再提供“数据存储”入口：物理文件路径
属于实现细节，不应作为产品界面暴露。正式覆盖信息必须来自 Catalog；后端可以检查 Catalog
所指文件是否存在，但不得通过扫描目录反向猜测数据覆盖。将来的覆盖概览应围绕数据集和
交易日展示，而不是罗列 Parquet 文件。

默认首页是“数据概览”，以数据卡形式按数据集聚合：分区数、行数、体积、日期覆盖率和最新
分区。覆盖率由已发布分区数与交易日历中的交易日数共同计算，不读取物理文件目录；分母取
该数据集最早 Catalog 分区到今天之间 `is_open = 1` 的交易日，不使用某次采集任务填写的
日期范围。数据卡可以点开进入数据集详情。

数据概览同时提供“采集概览”：当前执行中、排队中、等待文件、最近 24 小时成功/失败数、
最近完成时间和最近 5 次采集任务；点击任务行进入采集页并自动展开该任务，而不是数据集
详情。该区域直接聚合 `CollectionJob`，不依赖前端加载完整任务列表。采集概览面板常显，
其中“最近采集任务”列表默认收起，点击该行展开。

数据概览还提供“日更数据完成率”：只统计 `update_frequency = daily` 的数据集，按日分区
数据集显示最新交易日状态，以及最近 30 个交易日的完成率、缺失数、失败数和待采集数；
日更快照数据集（如股票列表）按最近一次成功发布/采集是否覆盖最新交易日判断“已更新/需
更新”。月更数据集（如交易日历）不进入该面板。分母排除当天“待采集”状态；完成状态来自
Catalog 与采集运行记录，不扫描物理目录。明细默认收起，点击“完成率明细”展开。

数据集卡片在状态徽标左侧提供快捷操作：尚无已发布分区时显示“首次采集”，已经有
Catalog 分区时只显示“增量更新”；点击后创建任务并立即提交后台执行，不跳转采集页。
需要必填参数的采集操作会先弹出参数对话框。快捷操作仍使用数据集已绑定的采集器与
operation，并遵守任务创建校验，不绕过正常采集流程。快照等不按交易日分区的数据集也显示
覆盖率条：已发布快照显示 100%，尚未初始化显示 0%。标记为历史数据集的数据集不进入
覆盖热力图和日更完成率。

数据集详情提供“数据预览”面板。未填写筛选条件时固定展示 20 行 Catalog 已发布数据；填写
任意主键字段后进入查询模式，允许使用联合主键的部分字段精确筛选，最多返回 100,000 行。
查询结果超过上限时返回准确匹配总数并明确标记截断。预览不得读取 staging 或绕过 Catalog
扫描文件；也不允许使用非主键字段筛选。尚未正式发布的数据集明确显示为空，读取失败时在
面板内显示后端返回的具体原因，包括缺失的 Catalog 文件路径。结果表格使用固定高度的内部
滚动区域和虚拟行，只渲染当前视口附近的数据，避免大结果集生成等量 DOM 节点并撑长页面。
完成主键筛选后可以把全部匹配结果下载为 CSV 或 Parquet；下载不受 100,000 行预览上限影响，
但必须至少提供一个主键条件，禁止从预览面板无条件导出整个数据集。服务端导出文件只作临时
响应文件，下载完成后立即删除，不进入 Catalog。

概览页顶部是覆盖热力图：

- 纵轴：绑定了交易日历、按日分区的数据集；快照数据集不进入热力图；
- 横轴：交易日历中 `is_open = 1` 的日期，默认最近 90 个交易日，可切换 30 / 90 / 250；
- 单元状态与优先级：文件异常 > 完整 > 采集失败 > 缺失；当天尚未采集记为“待采集”；
- 横轴只包含今天及以前的交易日，不展示未来日期；
- 采集失败只统计未取消任务产生的失败运行，取消任务的残留运行不算数据问题；
- 热力图数据必须来自 Catalog、采集运行记录和交易日历，不扫描数据目录。

## 19. 推荐开发顺序

推荐按端到端纵向闭环推进，而不是先把所有模块空壳建完：

1. **Registry**：继续补充采集、分区、存储、质量策略；
2. **Collection Job**：任务模型和首次/增量/修复计划；
3. **一个模拟采集器**：先不依赖外部账号；
4. **Staging 与标准化**：保存采集结果并对齐类型；
5. **Validation**：Schema、主键、空值和覆盖检查；
6. **Storage Writer**：先实现一种简单 Parquet 策略；
7. **Catalog 与原子发布**：登记分区、文件和质量结果；
8. **SDK 读取**：按数据集和时间范围读取已发布数据；
9. **真实采集器**：TuShare、L2 文件/百度网盘等；
10. **概览与覆盖热力图**。

第一个完整样例可以选用：

```text
tb_l2.cn.stock.l2_order.sh
```

但如果真实 L2 文件格式尚不稳定，应先使用模拟采集器跑通闭环，再接入真实数据。

## 20. 后续 Agent 开发约束

后续 Agent 在修改项目前应遵守：

1. 不要擅自引入跨供应商统一业务 Schema；
2. 不要把淘宝或百度网盘直接当成供应商身份；
3. 不要把真实数据文件或密钥提交到 Git；
4. 不要让采集器直接写正式数据目录；
5. 不要通过扫描文件夹代替 Catalog；
6. 不要把逻辑分区和物理文件视为同一个概念；
7. 不要在 SDK 内隐式拼接数据集；
8. 不要将周末当作 A 股交易日；
9. 不得覆盖已启用数据集的实质契约；变化时创建独立的新数据集；
10. 新功能应包含与风险相匹配的测试，并更新相关中文文档；
11. 提交前运行后端测试、Ruff 和前端构建；
12. 保持提交范围清晰，不混入无关改动。

## 21. 尚未最终确定的事项

以下内容仍应保留讨论空间：

- 供应商注册表的具体结构；
- 采集器插件接口；
- 交易日历的权威来源；
- 逻辑分区粒度配置模型；
- 单日、多日、月度和年度文件策略的配置方式；
- 历史修订采用 Copy-on-Write、增量文件还是混合方式；
- Catalog 表结构；
- 原子发布和崩溃恢复方案；
- SDK 的包名、查询接口和返回类型；
- 是否以及何时提取共享数据转换器；
- SQLite 之外是否需要 PostgreSQL；
- 何时将当前单进程后台队列升级为独立 Worker 和持久化消息队列。

Agent 不应把这些待定事项描述成已确定方案。可以先实现最小可替换接口，再根据真实数据和使用体验确定。

## 22. tb_lqsj_ths 板块数据

THS 板块数据通过 `tb_lqsj_ths` 数据产品接口获取，供应商稳定代号使用用户指定的
`tb_lqsj_ths`。第一份数据集为 `tb_lqsj_ths.cn.index.sector_categories`，对应
`/api/index/ths_sector_categories`，保存完整板块分类快照。主键为 `index_code`，每次更新
重新分页获取全部记录并原子替换 snapshot。

契约字段保持接口原始语义：`index_code/name/count/exchange/list_date/type/code`；发布日期
技术标准化为 Parquet `date`。真实全量响应当前 1,676 条，其中 4 条记录未提供 `count`，因此
该字段必须允许为空，不能根据接口示例将其设为必选。审核器校验必需字段、非空快照、主键、
`.TI` 代码后缀、非负成分数量和板块类型域 `N/I/R/S/ST/TH/BB`。

采集器凭证由各 `CollectorDefinition` 自己声明加载器。TuShare 采集器继续读取
`TUSHARE_TOKEN`，`tb_lqsj_ths` 读取 `TB_LQSJ_THS_API_KEY`，不需要凭证的文件采集器使用空值；
执行框架不再令所有供应商依赖 TuShare 配置。

`tb_lqsj_ths.cn.index.daily` 保存 `/api/index/ths_daily` 返回的 THS 板块日线，主键为
`ths_code + trade_date`，按交易日日分区并使用 `yearly_with_delta`。单日板块数量随历史变化，
不能用当前 `sector_categories` 的 1,676 条作为完整性基准；真实抽样从 2008 年已有数据，
2010-01-04 为 68 条、2025-08-13 为 1,523 条、2026-11-25 为 1,871 条。采集器按接口
`total` 校验分页完整性，审核器负责主键、分区日期、代码格式、非负成交量和换手率。

供应商对部分特殊指数存在代码格式漂移：相同指数曾返回 `700012R.TI`，近期返回
`TI.700012R`。日线采集器将明确的 `TI.<代码>` 技术标准化为 `<代码>.TI`，避免同一时间序列
被拆成两个代码；普通 `<代码>.TI` 保持不变。该规则只修正前后缀顺序，不改变代码主体。部分交易日同一指数会同时返回两种写法，
标准化后按 `ths_code` 去重；接口 `total` 是去重前的原始行数，完整性校验按原始行数判断，
发布行数可以少于 `total`。日线采集每页固定 1,000 条，避免供应商大页截断。

真实历史数据中存在供应商自身的 OHLC 口径异常，例如 `864019.TI` 在 2021-02-02 返回
`close=5242.33`、`high=4137.68`，`864027.TI` 在 2021-02-19 返回 `open=7969.33`、
`high=7870.58`。接口复查与原始数据一致，且异常并非固定代码或固定日期。THS 板块日线因此
不把 OHLC 包含关系作为发布阻断条件，避免用不断扩张的逐行白名单裁决供应商原始历史；项目
保留原值，不静默修正价格。Schema、主键、分区日期、代码格式、非负成交量和换手率仍严格
审核。该决定只适用于 `tb_lqsj_ths.cn.index.daily`，不影响其他行情数据集的 OHLC 审核。

`ths_sector_categories` 当前快照与 `ths_daily` 不是同一代码全集。实测分类快照有 1,676 个
代码，而已采集日线包含 2,225 个不同代码，其中 621 个不在当前分类快照；既有仅存在于历史
区间的 `864027.TI`，也有持续返回到当前日期的 `871xxx.TI` 代码。因此不能用当前分类快照
过滤日线，否则既可能误删历史代码，也会丢弃日线接口仍在返回的指数。现阶段
`tb_lqsj_ths.cn.index.daily` 保留 `ths_daily` 的完整原始代码范围；若未来只需要板块日线，必须
先取得带历史有效期和指数类型的基础资料，再另建边界明确的数据集。

`tb_lqsj_ths.cn.index.minute_1m` 保存 `/api/index/ths_minute` 的 1 分钟行情，主键为
`ths_code + trade_date + bar_time`，按交易日日分区并使用纯 `daily` 布局，不生成年度主文件。
单日约 11.5 万行、5 MB，全历史也只有数千个日文件；纯日文件使单日替换、审核和故障排查
更直接，年度合并的收益不足以抵消主文件与 delta 的维护复杂度。`bar_time` 是
K 线结束时间的 `HHMMSS` 整数，正常交易时段为 `09:31:00–11:30:00` 和
`13:01:00–15:00:00`。源 `volume` 单位为股，入湖时除以 100 统一记录为手；源
`turnover` 记录为 `amount`，单位元。

供应商 OpenAPI 将 `ths_code` 标成可选，但真实接口强制要求，同时支持代码数组。分钟采集器
先调用同日 `ths_daily` 得到该日实际代码全集，再按最多 500 个代码分批请求分钟接口；每批
理论上最多 120,000 行，低于接口 `15 × 10,000` 的分页上限。这一设计不依赖当前分类快照，
因此不会漏掉已经退出当前目录的历史代码。某交易日接口完全无分钟数据时标记 run 为
`skipped`，不发布空分区；有数据时审核 Schema、主键、分区日期、代码格式、交易时段以及
成交量、成交额和换手率非负，不用 OHLC 包含关系修改或阻断供应商原始行情。

供应商在个别历史分钟会把 `turnover` 的符号整批翻转。已确认 2022-11-09 09:44 有 296 个
不同板块各出现一条负成交额，而相邻分钟、同一分钟的成交量和换手率均正常，负值绝对值也保留
了各板块原有的不同成交额量级。成交额在该契约中没有负数业务含义，采集器因此将负
`turnover` 的绝对值写入 `amount`，并在任务 provenance 的
`corrected_negative_amounts` 记录修正行数；审核器继续执行非负校验，防止其他异常值直接发布。

## 2026-12-14：持久化定时增量采集

- 定时配置独立存入 `collection_schedules`，不将契约的 `update_frequency` 当成执行计划。
  支持每日、每周、每月，固定 Asia/Shanghai；数据库时间为 UTC，API 明确返回时区。
- 使用当前单 worker 的应用生命周期启动一个调度线程，每 10 秒检查一次。只负责创建和
  提交普通 `CollectionJob`，复用现有后台执行器、资源锁、供应商限流、审核和发布链路，
  不新增外部消息队列、cron 或额外服务。
- 每个数据集（包括联合输出）只允许一个计划。启用前要求全部输出已启用且已完成首次
  采集；定时触发时重新校验。当前仅支持采集器增量，目录导入不加入自动定时。
- 日期分区的结束日期按实际触发当天及偏移计算，开始日期由原增量执行器根据最新分区
  决定；快照沿用原刷新行为。契约绑定含固定起止日期时拒绝创建计划，避免反复采集旧范围。
- 触发游标与任务在同一数据库事务提交。重启错过的触发合并一次，事务提交后尚未入队的
  任务在重启时标记失败。已有运行/排队的关联采集、导入或合并任务时跳过该周期；校验或
  入队失败保留原因，下周期再触发，不立即重试。执行失败由普通任务列表查看及手动重试。
- 暂停或删除计划不取消已提交的任务。历史任务保留 `schedule_id`、`scheduled_for` 来源，
  不建立计划外键以允许删除计划。数据集物理删除前要求清除关联计划；删除与调度共用锁。
- 该方案依赖既有单进程约束，禁止多个 Uvicorn worker；将来多实例部署需换成数据库领取
  或独立调度器，不能直接复制本进程调度线程。

## 2026-12-14：沪深 ETF PCF 四数据集

- 按四个官方接口独立建模，全部按 trade_date 日分区存储；申赎清单主键额外包含 ann_date，
  保留不同披露日记录，不将披露日期改写成交易日期。金额文本、现金替代字段和沪深差异
  保留供应商语义，详见 [ETF PCF 说明](etf-pcf.md)。
- 官方全市场篮子分页实测存在 offset 上限和不稳定页边界。改为从官方 etf_basic 的 L/D/P
  全状态清单取 ETF 代码，逐 ETF、逐交易日采集；不依赖本地快照，不通过丢弃重复记录
  来掩盖分页问题。任何代码失败阻止整日发布。
- 四个采集器采用逐 HTTP 分页限流与重试，外层不再次整日重试，避免重跑已成功的大量请求。
  单个分区完整审核后进入现有发布链路；不引入新存储或读取路径。

## 2026-12-14：中泰上海 L2 盘口历史转换

- 中泰上海盘口只作为一次性历史导入源，不配置在线采集器；后续实时或增量数据由 Wind L2
  独立数据集负责，不通过关系字段连接两个供应商。
- 股票和 ETF 物理分成 `zhongtai.cn.stock.l2_depth.sh` 与
  `zhongtai.cn.etf.l2_depth.sh`，均按 `trade_date` 日分区、`replace_partition` 写入，
  原始压缩包保持只读。
- 转换表以 Snapshot v2 的 201 列为最大兼容字段。v1 缺少的 7 列写为空；2018-12-24
  前的 `Auction.csv` 追加到同一表，盘口字段保持为空，只填集合竞价专用字段，避免伪造十档。
  `source_kind` 和 `source_row_no` 用于区分来源并形成稳定主键。
- 当前转换器按沪市代码前缀筛选股票和 ETF，并输出 `YYYYMMDD/l2_depth_stock.parquet`
  与 `l2_depth_etf.parquet`（扫描根目录本身代表 SH 市场）；不删除源文件。代码前缀分类规则后续如需覆盖更多证券类型，
  应在转换器中显式扩展并重新转换对应日期。
