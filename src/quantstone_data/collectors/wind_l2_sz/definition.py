from ...collector_types import CollectorDefinition, CollectorOperation, CollectorParameter
from ..wind_l2_joint import DATASET_IDS
from .pipeline import collect_wind_l2

ORDER_DATASET_ID = "tb_xxlpd.cn.stock.l2_order.sz"
TRADE_DATASET_ID = "tb_xxlpd.cn.stock.l2_trade.sz"

DATE_RANGE_PARAMETERS = (
    CollectorParameter("start_date", "date", True, "首次采集开始日期"),
    CollectorParameter("end_date", "date", True, "首次采集结束日期"),
)
INCREMENTAL_PARAMETERS = (
    CollectorParameter("end_date", "date", False, "可选截止日期，默认当天"),
)


def _operation(
    key: str,
    name: str,
    purpose: str,
    parameters: tuple[CollectorParameter, ...],
) -> CollectorOperation:
    return CollectorOperation(
        key=key,
        name=name,
        description="一次日包联合生成深市股票逐笔委托/成交及沪深股票/ETF四类盘口。",
        purpose=purpose,
        parameters=parameters,
        datasets=DATASET_IDS,
        function=collect_wind_l2,
    )


OPERATIONS = (
    _operation(
        "wind_l2_initial",
        "Wind L2 六数据集联合首次采集",
        "initial",
        DATE_RANGE_PARAMETERS,
    ),
    _operation(
        "wind_l2_incremental",
        "Wind L2 六数据集联合增量采集",
        "incremental",
        INCREMENTAL_PARAMETERS,
    ),
    _operation("wind_l2_repair", "Wind L2 联合范围修复", "repair", DATE_RANGE_PARAMETERS),
)

COLLECTOR = CollectorDefinition(
    key="l2_sz_baidu",
    name="Wind 股票/ETF L2 联合采集（百度网盘）",
    description="每个交易日只下载、解压一次，联合输出深市股票逐笔及沪深股票/ETF盘口六个数据集。",
    operations={item.key: item for item in OPERATIONS},
)
