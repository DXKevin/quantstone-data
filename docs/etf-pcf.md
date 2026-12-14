# TuShare ETF 篮子与申赎清单

四个数据集各自保存供应商字段，不合并沪深业务 Schema：

| 数据集 ID | 内容 | 字段数 | 主键 |
| --- | --- | --- | --- |
| `tushare.cn.etf.etf_sh_cons` | 沪市 ETF 每日篮子 | 10 | trade_date、ts_code、con_code |
| `tushare.cn.etf.etf_sz_cons` | 深市 ETF 每日篮子 | 11 | trade_date、ts_code、con_code |
| `tushare.cn.etf.etf_bs_sh_detail` | 沪市 ETF 申赎清单 | 16 | trade_date、ts_code、ann_date |
| `tushare.cn.etf.etf_bs_sz_detail` | 深市 ETF 申赎清单 | 15 | trade_date、ts_code、ann_date |

## 契约与存储

- `trade_date` 为逻辑分区，使用现有 A 股交易日历；物理存储为每日一个 Parquet，不使用年度主文件。
- 篮子保留成分证券与申赎现金记录；成分代码可以为境外证券代码，交易所不限制为沪深。
- 沪市篮子的替代金额为 `sca`，深市为 `sub_cc` / `red_cc`；不合并为统一金额字段。
- 申赎清单的 `ann_date` 与 `trade_date` 分别保存为 date。样本中 2026-12-11 的交易日记录
  披露日为 2026-12-14，读取时不能将其解释为 12 月 11 日已经可知的信息；不同披露日记录
  通过主键区分并保留。
- `qty`、`creation_redemption_unit` 使用 int64，数量含小数时拒绝截断。
- `pre_cash_component`、`navpercu`、申赎上限和申赎状态沿用官方文本类型；支持负现金差额、
  不限额等文本，`etf_class` 保留前导零。其他官方 float 字段使用 float64。
- 数值中的 `-`、`--` 等缺失标记转为 null；不把缺失填成 0。正常零持仓、负现金差额、
  负折溢价不会被统一非负规则误杀。审核检查字段类型、非空约束、主键、交易日期、ETF 市场
  与有限浮点数；篮子数量不允许为负。整日空数据不发布，不以空分区掩盖权限或源数据问题。

## 采集与分页

四个接口均注册 `initial`、`incremental`、`repair` 操作，复用既有审核、原子分区发布、
Catalog、读取 API / SDK、定时调度与供应商并发门。

篮子不能直接按全市场日期使用 offset 翻页：2026-12-11 实测沪市触发官方 offset 超过
100000 的限制；深市全市场翻页出现 186 条跨页重复，逐 ETF 请求同样证券没有重复。
因此篮子采用以下流程：

1. 每日向 `etf_basic` 查询 L、D、P 三种状态，取指定市场的全部代码，包括退市与待上市；
   不依赖本地 ETF 快照是否及时更新，不只采当前上市的 ETF。
2. 每只 ETF 按交易日期分别查询篮子；每次最多 3000 行，按实际返回行数推进 offset，
   直到空页才结束。空 ETF 不产生空分区，所有返回记录合为一个全市场日分区。
3. 任何代码请求失败、字段缺失、过滤条件未生效或分页不推进，整日失败，不跳过后继续发布。
   不通过简单去重掩盖源记录冲突。

申赎清单按交易日查询全市场，每次最多 5000 行，同样持续翻页至空页。每个 HTTP 请求
执行接口级限流及重试（每接口每分钟最多 200 次，临时错误最多 5 次），同供应商请求并发
保持 1。多个 ETF 数据集任务并发时会共享供应商门，篮子遍历耗时比普通日线长。

篮子可覆盖的 ETF 范围取决于供应商 `etf_basic` 全状态清单；不会声称包含供应商清单未提供
的历史代码。篮子进度按每 25 只 ETF 写入应用日志 `etf_pcf_progress`。

## 使用

预置契约位于「数据集 → 预置契约」，采集操作位于「采集 → 采集能力」。已创建的数据集
可直接点击首次采集或范围补采 / 修复；首次成功后可使用增量及定时更新。增量从最新已发布
交易日向后推进，历史缺口使用修复，修复安全替换对应日分区。

目前凭证配置为仓库 `.env` 的 `TUSHARE_TOKEN`，官方地址为
`TUSHARE_API_URL=https://api.tushare.pro`。由代理切换官方时必须同时更新地址和 token，
并在无活动任务时重启用户服务。不要将凭证提交 Git。

官方文档：

- [沪市篮子](https://tushare.pro/document/2?doc_id=471)
- [深市篮子](https://tushare.pro/document/2?doc_id=472)
- [沪市申赎清单](https://tushare.pro/document/2?doc_id=535)
- [深市申赎清单](https://tushare.pro/document/2?doc_id=536)
