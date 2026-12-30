from .reviewer_types import ReviewContext, ReviewerDefinition, ReviewReport
from .reviewers.tb_lhsjk.cn.stock.auction_process import REVIEWER as TB_AUCTION_PROCESS
from .reviewers.tb_lqsj_ths.cn.index.constituent_stocks import REVIEWER as TB_LQSJ_THS_CONSTITUENTS
from .reviewers.tb_lqsj_ths.cn.index.daily import REVIEWER as TB_LQSJ_THS_DAILY
from .reviewers.tb_lqsj_ths.cn.index.minute_1m import REVIEWER as TB_LQSJ_THS_MINUTE_1M
from .reviewers.tb_lqsj_ths.cn.index.sector_categories import (
    REVIEWER as TB_LQSJ_THS_SECTOR_CATEGORIES,
)
from .reviewers.tb_sbkj2077.cn.stock.minute_1m import REVIEWER as TB_MINUTE_1M
from .reviewers.tushare.cn.etf.etf_basic import REVIEWER as TUSHARE_ETF_BASIC
from .reviewers.tushare.cn.etf.etf_limit import REVIEWER as TUSHARE_ETF_ETF_LIMIT
from .reviewers.tushare.cn.etf.fund_adj import REVIEWER as TUSHARE_ETF_FUND_ADJ
from .reviewers.tushare.cn.etf.fund_daily import REVIEWER as TUSHARE_ETF_FUND_DAILY
from .reviewers.tushare.cn.etf.pcf import REVIEWERS as TUSHARE_ETF_PCF
from .reviewers.tushare.cn.index.index_basic import REVIEWER as TUSHARE_INDEX_BASIC
from .reviewers.tushare.cn.index.index_daily import REVIEWER as TUSHARE_INDEX_DAILY
from .reviewers.tushare.cn.index.index_weight import REVIEWER as TUSHARE_INDEX_WEIGHT
from .reviewers.tushare.cn.stock.adj_factor import REVIEWER as TUSHARE_ADJ_FACTOR
from .reviewers.tushare.cn.stock.daily import REVIEWER as TUSHARE_DAILY
from .reviewers.tushare.cn.stock.daily_basic import REVIEWER as TUSHARE_DAILY_BASIC
from .reviewers.tushare.cn.stock.dividend import REVIEWER as TUSHARE_DIVIDEND
from .reviewers.tushare.cn.stock.namechange import REVIEWER as TUSHARE_NAMECHANGE
from .reviewers.tushare.cn.stock.stk_limit import REVIEWER as TUSHARE_STK_LIMIT
from .reviewers.tushare.cn.stock.stock_basic import REVIEWER as TUSHARE_STOCK_BASIC
from .reviewers.tushare.cn.stock.stock_st import REVIEWER as TUSHARE_STOCK_ST
from .reviewers.tushare.cn.stock.suspend_d import REVIEWER as TUSHARE_SUSPEND_D
from .reviewers.tushare.cn.stock.trade_cal import REVIEWER as TUSHARE_TRADE_CAL
from .reviewers.wind.depth import REVIEWERS as WIND_DEPTH
from .reviewers.wind.l2 import ORDER_REVIEWER as WIND_L2_ORDER
from .reviewers.wind.l2 import TRADE_REVIEWER as WIND_L2_TRADE
from .reviewers.wind.l2 import ZHONGTAI_ORDER_REVIEWER as ZHONGTAI_L2_ORDER
from .reviewers.wind.l2 import (
    ZHONGTAI_SH_ETF_DEPTH_REVIEWER,
    ZHONGTAI_SH_STOCK_DEPTH_REVIEWER,
)
from .reviewers.wind.l2 import ZHONGTAI_TRADE_REVIEWER as ZHONGTAI_L2_TRADE
from .reviewers.zhongtai_sz_depth import REVIEWERS as ZHONGTAI_SZ_DEPTH


def _build_registry(
    definitions: tuple[ReviewerDefinition, ...],
) -> dict[str, ReviewerDefinition]:
    registry: dict[str, ReviewerDefinition] = {}
    for reviewer in definitions:
        if reviewer.dataset_id in registry:
            raise RuntimeError(f"duplicate reviewer for dataset: {reviewer.dataset_id}")
        if not callable(reviewer.function):
            raise RuntimeError(f"reviewer is not callable: {reviewer.dataset_id}")
        registry[reviewer.dataset_id] = reviewer
    return registry


REVIEWERS = _build_registry(
    (
        *ZHONGTAI_SZ_DEPTH,
        *WIND_DEPTH,
        TB_AUCTION_PROCESS,
        TB_LQSJ_THS_SECTOR_CATEGORIES,
        TB_LQSJ_THS_CONSTITUENTS,
        TB_LQSJ_THS_DAILY,
        TB_LQSJ_THS_MINUTE_1M,
        *TUSHARE_ETF_PCF,
        TUSHARE_ETF_BASIC,
        TUSHARE_ETF_ETF_LIMIT,
        TUSHARE_ETF_FUND_ADJ,
        TUSHARE_ETF_FUND_DAILY,
        TUSHARE_INDEX_BASIC,
        TUSHARE_INDEX_WEIGHT,
        TUSHARE_INDEX_DAILY,
        TB_MINUTE_1M,
        TUSHARE_ADJ_FACTOR,
        TUSHARE_DAILY,
        TUSHARE_DAILY_BASIC,
        TUSHARE_NAMECHANGE,
        TUSHARE_DIVIDEND,
        TUSHARE_STOCK_BASIC,
        TUSHARE_STK_LIMIT,
        TUSHARE_STOCK_ST,
        TUSHARE_SUSPEND_D,
        TUSHARE_TRADE_CAL,
        WIND_L2_ORDER,
        WIND_L2_TRADE,
        ZHONGTAI_L2_ORDER,
        ZHONGTAI_L2_TRADE,
        ZHONGTAI_SH_STOCK_DEPTH_REVIEWER,
        ZHONGTAI_SH_ETF_DEPTH_REVIEWER,
    )
)


def review_dataset(dataset_id: str, context: ReviewContext) -> ReviewReport:
    reviewer = REVIEWERS.get(dataset_id)
    if reviewer is None:
        raise LookupError(f"reviewer is not registered for dataset: {dataset_id}")
    return reviewer.function(context)
