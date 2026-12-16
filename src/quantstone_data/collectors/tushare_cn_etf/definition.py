from functools import partial

from ...collector_types import (
    CollectorDefinition,
    CollectorOperation,
    CollectorParameter,
    RateLimit,
    RetryPolicy,
)
from ..tushare_cn_stock.stock_basic import load_token
from . import pcf
from .etf_basic import collect_incremental, collect_initial
from .etf_limit import collect_incremental as collect_etf_limit_incremental
from .etf_limit import collect_initial as collect_etf_limit_initial
from .fund_adj import collect_incremental as collect_fund_adj_incremental
from .fund_adj import collect_initial as collect_fund_adj_initial
from .fund_daily import collect_incremental as collect_fund_daily_incremental
from .fund_daily import collect_initial as collect_fund_daily_initial

BASIC_DATASET_ID = "tushare.cn.etf.etf_basic"
FUND_DAILY_DATASET_ID = "tushare.cn.etf.fund_daily"
FUND_ADJ_DATASET_ID = "tushare.cn.etf.fund_adj"
ETF_LIMIT_DATASET_ID = "tushare.cn.etf.etf_limit"
RATE_LIMIT = RateLimit(calls=100, period_seconds=60, scope="etf_basic")
FUND_DAILY_RATE_LIMIT = RateLimit(calls=50, period_seconds=60, scope="fund_daily")
FUND_ADJ_RATE_LIMIT = RateLimit(calls=50, period_seconds=60, scope="fund_adj")
ETF_LIMIT_RATE_LIMIT = RateLimit(calls=100, period_seconds=60, scope="etf_limit")
# 代理在上游抖动时会连续返回 502；保留更长的退避窗口。
FUND_ADJ_RETRY = RetryPolicy(attempts=6, delay_seconds=30, max_delay_seconds=300)
ETF_LIMIT_RETRY = RetryPolicy(attempts=6, delay_seconds=30, max_delay_seconds=300)
DATE_RANGE_PARAMETERS = (
    CollectorParameter("start_date", "date", True, "采集开始日期"),
    CollectorParameter("end_date", "date", True, "采集结束日期"),
)
INCREMENTAL_PARAMETERS = (
    CollectorParameter("end_date", "date", False, "可选的更新截止日期，默认当天"),
)

OPERATIONS = (
    CollectorOperation(
        key="etf_basic_initial",
        name="ETF基础信息首次采集",
        description="分别获取上市、退市、待上市 ETF，建立完整基础信息快照。",
        purpose="initial",
        parameters=(),
        datasets=(BASIC_DATASET_ID,),
        function=collect_initial,
        rate_limit=RATE_LIMIT,
    ),
    CollectorOperation(
        key="etf_basic_incremental",
        name="ETF基础信息增量更新",
        description="重新获取上市、退市、待上市 ETF，替换完整基础信息快照。",
        purpose="incremental",
        parameters=(),
        datasets=(BASIC_DATASET_ID,),
        function=collect_incremental,
        rate_limit=RATE_LIMIT,
    ),
    CollectorOperation(
        key="fund_daily_initial",
        name="场内基金日线首次采集",
        description="按交易日首次采集 TuShare fund_daily 场内基金日线行情。",
        purpose="initial",
        parameters=DATE_RANGE_PARAMETERS,
        datasets=(FUND_DAILY_DATASET_ID,),
        function=collect_fund_daily_initial,
        rate_limit=FUND_DAILY_RATE_LIMIT,
    ),
    CollectorOperation(
        key="fund_daily_incremental",
        name="场内基金日线增量更新",
        description="从数据集当前水位之后补充 TuShare fund_daily 数据。",
        purpose="incremental",
        parameters=INCREMENTAL_PARAMETERS,
        datasets=(FUND_DAILY_DATASET_ID,),
        function=collect_fund_daily_incremental,
        rate_limit=FUND_DAILY_RATE_LIMIT,
    ),
    CollectorOperation(
        key="fund_daily_repair",
        name="场内基金日线修复",
        description="按交易日重新采集指定日期范围的 fund_daily 数据，替换受影响分区。",
        purpose="repair",
        parameters=DATE_RANGE_PARAMETERS,
        datasets=(FUND_DAILY_DATASET_ID,),
        function=collect_fund_daily_incremental,
        rate_limit=FUND_DAILY_RATE_LIMIT,
    ),
    CollectorOperation(
        key="fund_adj_initial",
        name="基金复权因子首次采集",
        description="按交易日首次采集 TuShare fund_adj 基金复权因子。",
        purpose="initial",
        parameters=DATE_RANGE_PARAMETERS,
        datasets=(FUND_ADJ_DATASET_ID,),
        function=collect_fund_adj_initial,
        rate_limit=FUND_ADJ_RATE_LIMIT,
        retry=FUND_ADJ_RETRY,
    ),
    CollectorOperation(
        key="fund_adj_incremental",
        name="基金复权因子增量更新",
        description="从数据集当前水位之后补充 TuShare fund_adj 数据。",
        purpose="incremental",
        parameters=INCREMENTAL_PARAMETERS,
        datasets=(FUND_ADJ_DATASET_ID,),
        function=collect_fund_adj_incremental,
        rate_limit=FUND_ADJ_RATE_LIMIT,
        retry=FUND_ADJ_RETRY,
    ),
    CollectorOperation(
        key="fund_adj_repair",
        name="基金复权因子修复",
        description="按交易日重新采集指定日期范围的 fund_adj 数据，替换受影响分区。",
        purpose="repair",
        parameters=DATE_RANGE_PARAMETERS,
        datasets=(FUND_ADJ_DATASET_ID,),
        function=collect_fund_adj_incremental,
        rate_limit=FUND_ADJ_RATE_LIMIT,
        retry=FUND_ADJ_RETRY,
    ),
    CollectorOperation(
        key="etf_limit_initial",
        name="ETF涨跌停价格首次采集",
        description="按交易日首次采集 TuShare etf_limit ETF 每日涨跌停价格。",
        purpose="initial",
        parameters=DATE_RANGE_PARAMETERS,
        datasets=(ETF_LIMIT_DATASET_ID,),
        function=collect_etf_limit_initial,
        rate_limit=ETF_LIMIT_RATE_LIMIT,
        retry=ETF_LIMIT_RETRY,
    ),
    CollectorOperation(
        key="etf_limit_incremental",
        name="ETF涨跌停价格增量更新",
        description="从数据集当前水位之后补充 TuShare etf_limit 数据。",
        purpose="incremental",
        parameters=INCREMENTAL_PARAMETERS,
        datasets=(ETF_LIMIT_DATASET_ID,),
        function=collect_etf_limit_incremental,
        rate_limit=ETF_LIMIT_RATE_LIMIT,
        retry=ETF_LIMIT_RETRY,
    ),
    CollectorOperation(
        key="etf_limit_repair",
        name="ETF涨跌停价格修复",
        description="按交易日重新采集指定日期范围的 etf_limit 数据，替换受影响分区。",
        purpose="repair",
        parameters=DATE_RANGE_PARAMETERS,
        datasets=(ETF_LIMIT_DATASET_ID,),
        function=collect_etf_limit_incremental,
        rate_limit=ETF_LIMIT_RATE_LIMIT,
        retry=ETF_LIMIT_RETRY,
    ),
)

PCF_NAMES = {
    "etf_sh_cons": "ETF每日篮子组合（沪市PCF）",
    "etf_sz_cons": "ETF每日篮子组合（深市PCF）",
    "etf_bs_sh_detail": "ETF申赎清单明细（沪市）",
    "etf_bs_sz_detail": "ETF申赎清单明细（深市）",
}
OPERATIONS += tuple(
    CollectorOperation(
        key=f"{api_name}_{purpose}", name=f"{name}{label}",
        description=("按交易日分页采集全市场数据，审核通过后发布日分区。"
                     if api_name.endswith("_cons") else
                     "日期范围指披露日；查询前溯交易日期范围，按 ann_date 审核和发布。"),
        purpose=purpose,
        parameters=INCREMENTAL_PARAMETERS if purpose == "incremental" else DATE_RANGE_PARAMETERS,
        datasets=(f"tushare.cn.etf.{api_name}",), function=partial(pcf.collect, api_name),
        retry=RetryPolicy(attempts=1),  # 分页请求内部限流、重试，不重跑整日成功分页。
    )
    for api_name, name in PCF_NAMES.items()
    for purpose, label in (("initial", "首次采集"), ("incremental", "增量更新"), ("repair", "修复"))
)

COLLECTOR = CollectorDefinition(
    key="tushare_cn_etf",
    name="TuShare ETF 采集器",
    description="通过 TuShare Pro API 采集 ETF 基础信息、行情、复权因子及沪深 PCF。",
    operations={operation.key: operation for operation in OPERATIONS},
    credential_loader=load_token,
)
