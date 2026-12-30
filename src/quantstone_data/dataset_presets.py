import json
from importlib.resources import files

from fastapi import APIRouter
from pydantic import BaseModel, Field

from .collectors.wind_depth.schema import ALL_DATASET_IDS as WIND_DEPTH_IDS
from .collectors.wind_depth.schema import fields_for as wind_depth_fields
from .schemas import DatasetCreate

router = APIRouter(prefix="/dataset-presets", tags=["dataset-presets"])


class DatasetPreset(BaseModel):
    key: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    category: str
    contract: DatasetCreate


def field(
    name: str,
    data_type: str,
    description: str,
    *,
    nullable: bool = True,
    unit: str | None = None,
    source_name: str | None = None,
) -> dict[str, str | bool | None]:
    return {
        "name": name,
        "data_type": data_type,
        "nullable": nullable,
        "description": description,
        "unit": unit,
        "source_name": source_name or name,
    }


def _etf_pcf_presets() -> tuple[DatasetPreset, ...]:
    names = {
        "etf_sh_cons": "ETF每日篮子组合（沪市PCF）",
        "etf_sz_cons": "ETF每日篮子组合（深市PCF）",
        "etf_bs_sh_detail": "ETF申赎清单明细（沪市）",
        "etf_bs_sz_detail": "ETF申赎清单明细（深市）",
    }
    presets = []
    for api_name, name in names.items():
        basket = api_name.endswith("_cons")
        fields = [
            field("trade_date", "date", "供应商交易日期；与披露日期分别保留", nullable=False),
            field("ts_code", "string", "ETF代码，保留市场后缀", nullable=False),
        ]
        if basket:
            fields += [
                field("con_code", "string", "成分证券或申赎现金代码", nullable=False),
                field("con_name", "string", "成分名称"),
                field("qty", "int64", "成分数量；允许为零", unit="股"),
                field("sub_flag", "string", "现金替代标志，原样保留"),
                field("cpr", "float64", "申购现金替代溢价比率（沪）/保证金率（深）", unit="%"),
                field("rdr", "float64", "赎回现金替代折价比率（沪）/保证金率（深）", unit="%"),
            ]
            if api_name == "etf_sh_cons":
                fields += [field("sca", "float64", "替代金额", unit="元")]
            else:
                fields += [
                    field("sub_cc", "float64", "申购替代金额", unit="元"),
                    field("red_cc", "float64", "赎回替代金额", unit="元"),
                ]
            fields += [field("exchange", "string", "成分交易所代码，含 HK/SH/SZ/OTH/BJ/IB/SGEX")]
            primary_key = ["trade_date", "ts_code", "con_code"]
        else:
            fields = [
                field("ann_date", "date", "披露日期，不等同于交易日期", nullable=False)
            ] + fields
            fields += [
                field("etf_name", "string", "基金名称"),
                field("comp_name", "string", "基金管理公司名称"),
                field(
                    "pre_cash_component", "string", "现金差额，保留官方文本；允许负值", unit="元"
                ),
                field("navpercu", "string", "最小申赎单位净值，保留官方文本", unit="元"),
                field("nav", "float64", "基金份额净值", unit="元"),
                field("estimated_cash_component", "float64", "预估现金差额；允许负值", unit="元"),
                field("max_cash_ratio", "float64", "现金替代比例上限", unit="%"),
                field("creation_limit", "string", "申购上限，保留不限额等原始文本"),
                field("redemption_limit", "string", "赎回上限，保留不限额等原始文本"),
                field("publish_iopv", "string", "是否需要公布IOPV"),
                field("creation_redemption_unit", "int64", "最小申购赎回单位", unit="份"),
                field("creation_redemption", "string", "申购赎回允许情况"),
            ]
            if api_name == "etf_bs_sh_detail":
                fields += [field("etf_class", "string", "ETF分类代码，保留前导零")]
            primary_key = ["trade_date", "ts_code", "ann_date"]
        presets.append(
            DatasetPreset(
                key=f"tushare_{api_name}",
                category="TuShare · ETF",
                contract=DatasetCreate(
                    id=f"tushare.cn.etf.{api_name}",
                    provider="tushare",
                    region="cn",
                    instrument="etf",
                    dataset_name=api_name,
                    display_name=name,
                    description=(
                        f"TuShare {api_name}，按{'交易日' if basket else '披露日'}保存记录；"
                        "数值缺失标记转为空值。"
                    ),
                    update_frequency="daily",
                    time_granularity="day",
                    collection_bindings=[
                        {
                            "purpose": purpose,
                            "collector_key": "tushare_cn_etf",
                            "operation": f"{api_name}_{purpose}",
                            "parameters": {},
                        }
                        for purpose in ("initial", "incremental", "repair")
                    ],
                    storage_policy={
                        "logical_partition_field": "trade_date" if basket else "ann_date",
                        "calendar_dataset_id": "tushare.cn.stock.trade_cal",
                        "layout": "daily",
                        "write_strategy": "replace_partition",
                        "compaction": None,
                    },
                    primary_key=primary_key,
                    time_field="trade_date" if basket else "ann_date",
                    fields=fields,
                ),
            )
        )
    return tuple(presets)


def _zhongtai_order_fields() -> list[dict[str, str | bool | None]]:
    return [
        field("symbol", "string", "证券代码", nullable=False, source_name="SecurityID"),
        field(
            "exchange_code",
            "string",
            "交易所数字证券代码",
            nullable=False,
            source_name="SecurityID",
        ),
        field("trade_date", "date", "交易日", nullable=False, source_name="tradedate"),
        field(
            "event_time",
            "int32",
            "事件时间，HHMMSSmmm",
            nullable=False,
            unit="HHMMSSmmm",
            source_name="TransactTime",
        ),
        field("channel_code", "string", "频道代码", nullable=False, source_name="ChannelNo"),
        field(
            "exchange_order_no", "int64", "交易所委托号", nullable=False, source_name="ApplSeqNum"
        ),
        field(
            "order_type",
            "string",
            "委托类型；0=限价，1=市价，U=本方最优",
            nullable=False,
            source_name="OrderType",
        ),
        field("side", "string", "买卖方向，B=买入，S=卖出", nullable=False, source_name="Side"),
        field(
            "price",
            "int64",
            "委托价格，精度 0.0001 元",
            nullable=False,
            unit="0.0001 元",
            source_name="Price",
        ),
        field(
            "volume", "int64", "委托数量，单位股", nullable=False, unit="股", source_name="OrderQty"
        ),
    ]


def _zhongtai_trade_fields() -> list[dict[str, str | bool | None]]:
    return [
        field("symbol", "string", "证券代码", nullable=False, source_name="SecurityID"),
        field(
            "exchange_code",
            "string",
            "交易所数字证券代码",
            nullable=False,
            source_name="SecurityID",
        ),
        field("trade_date", "date", "交易日", nullable=False, source_name="tradedate"),
        field(
            "event_time",
            "int32",
            "事件时间，HHMMSSmmm",
            nullable=False,
            unit="HHMMSSmmm",
            source_name="tradetime",
        ),
        field("trade_no", "int64", "成交编号", nullable=False, source_name="ApplSeqNum"),
        field(
            "trade_code",
            "string",
            "成交代码；C=撤单，0 或空=成交",
            nullable=True,
            source_name="ExecType",
        ),
        field(
            "order_code",
            "string",
            "委托代码（中泰源无对应字段，导入时填 0 或空）",
            nullable=True,
            source_name="无",
        ),
        field(
            "side",
            "string",
            "BS 标志；由买卖委托序号还原，撤单为空",
            nullable=True,
            source_name="无",
        ),
        field(
            "price",
            "int64",
            "成交价格，精度 0.0001 元",
            nullable=False,
            unit="0.0001 元",
            source_name="Price",
        ),
        field(
            "volume", "int64", "成交数量，单位股", nullable=False, unit="股", source_name="TradeQty"
        ),
        field("ask_order_no", "int64", "叫卖序号", nullable=False, source_name="OfferApplSeqNum"),
        field("bid_order_no", "int64", "叫买序号", nullable=False, source_name="BidApplSeqNum"),
    ]


def _zhongtai_snapshot_fields() -> list[dict[str, str | bool | None]]:
    """中泰上海快照转换后的兼容字段。

    Snapshot v1/v2 的原始顺序按上交所历史数据接口说明书保留；早期
    Auction.csv 的字段放在末尾，便于把 2018-12-24 前的开盘集合竞价纳入同一张表。
    """
    fields: list[dict[str, str | bool | None]] = [
        field("symbol", "string", "上交所证券代码", nullable=False, source_name="SecurityID"),
        field(
            "trade_date",
            "date",
            "交易日，由原始日期目录确定",
            nullable=False,
            source_name="目录日期",
        ),
        field(
            "snapshot_time",
            "int64",
            "业务时间，YYYYMMDDHHMMSS",
            nullable=False,
            source_name="DateTime",
        ),
        field("pre_close_px", "float64", "昨收价", source_name="PreClosePx"),
        field("open_px", "float64", "开盘价", source_name="OpenPx"),
        field("high_px", "float64", "最高价", source_name="HighPx"),
        field("low_px", "float64", "最低价", source_name="LowPx"),
        field("last_px", "float64", "最新价", source_name="LastPx"),
        field(
            "total_volume_trade", "int64", "成交总量", unit="股/份", source_name="TotalVolumeTrade"
        ),
        field(
            "total_value_trade", "float64", "成交总金额", unit="元", source_name="TotalValueTrade"
        ),
        field("instrument_status", "string", "交易状态", source_name="InstrumentStatus"),
    ]
    for side, label in (("bid", "买"), ("offer", "卖")):
        fields.extend(
            field(
                f"{side}_price_{level}",
                "float64",
                f"申{label}{level}价",
                source_name=f"{side.title()}Price[{level}]",
            )
            for level in range(1, 11)
        )
        fields.extend(
            field(
                f"{side}_order_qty_{level}",
                "int64",
                f"申{label}{level}量",
                unit="股/份",
                source_name=f"{side.title()}OrderQty[{level}]",
            )
            for level in range(1, 11)
        )
        fields.extend(
            field(
                f"{side}_num_orders_{level}",
                "int64",
                f"申{label}{level}实际总委托笔数",
                source_name=f"{side.title()}NumOrders[{level}]",
            )
            for level in range(1, 11)
        )
        fields.extend(
            field(
                f"{side}_order_{level}",
                "int64",
                f"申{label}一前第{level}笔订单数量",
                unit="股/份",
                source_name=f"{side.title()}Orders[{level}]",
            )
            for level in range(1, 51)
        )
    scalar_specs = [
        ("num_trades", "int64", "成交笔数", "NumTrades"),
        ("iopv", "float64", "ETF净值估值", "IOPV"),
        ("total_bid_qty", "int64", "委托买入总量", "TotalBidQty"),
        ("total_offer_qty", "int64", "委托卖出总量", "TotalOfferQty"),
        ("weighted_avg_bid_px", "float64", "加权平均委买价格", "WeightedAvgBidPx"),
        ("weighted_avg_offer_px", "float64", "加权平均委卖价格", "WeightedAvgOfferPx"),
        ("total_bid_number", "int64", "买入总笔数", "TotalBidNumber"),
        ("total_offer_number", "int64", "卖出总笔数", "TotalOfferNumber"),
        (
            "bid_trade_max_duration", "string",
            "买入成交最大等待时间；原始整数文本，保留超出int64的"
            "18446744073709551615，特殊值语义待核实",
            "BidTradeMaxDuration",
        ),
        (
            "offer_trade_max_duration", "string",
            "卖出成交最大等待时间；原始整数文本，保留超出int64的"
            "18446744073709551615，特殊值语义待核实",
            "OfferTradeMaxDuration",
        ),
        ("num_bid_orders", "int64", "买方委托价位数", "NumBidOrders"),
        ("num_offer_orders", "int64", "卖方委托价位数", "NumOfferOrders"),
        ("withdraw_buy_number", "int64", "买入撤单笔数", "WithdrawBuyNumber"),
        ("withdraw_buy_amount", "int64", "买入撤单数量", "WithdrawBuyAmount"),
        ("withdraw_buy_money", "float64", "买入撤单金额", "WithdrawBuyMoney"),
        ("withdraw_sell_number", "int64", "卖出撤单笔数", "WithdrawSellNumber"),
        ("withdraw_sell_amount", "int64", "卖出撤单数量", "WithdrawSellAmount"),
        ("withdraw_sell_money", "float64", "卖出撤单金额", "WithdrawSellMoney"),
        ("etf_buy_number", "int64", "ETF申购笔数", "ETFBuyNumber"),
        ("etf_buy_amount", "int64", "ETF申购数量", "ETFBuyAmount"),
        ("etf_buy_money", "float64", "ETF申购金额", "ETFBuyMoney"),
        ("etf_sell_number", "int64", "ETF赎回笔数", "ETFSellNumber"),
        ("etf_sell_amount", "int64", "ETF赎回数量", "ETFSellAmount"),
        ("etf_sell_money", "float64", "ETF赎回金额", "ETFSellMoney"),
        ("avg_px", "float64", "均价，自2021-12-01启用", "AvgPx"),
        ("close_px", "float64", "收盘价，自2021-12-01启用", "ClosePx"),
        ("msg_seq_num", "int64", "消息序号，自2021-12-01启用", "MsgSeqNum"),
        ("sending_time", "int64", "发送时间，自2021-12-01启用", "SendingTime"),
        ("war_lower_px", "float64", "债券质押式回购品种加权平均价", "WarLowerPx"),
        ("trading_phase_code", "string", "产品实时阶段，自2021-12-01启用", "TradingPhaseCode"),
        ("num_image_status", "int32", "快照类型：1全量、2增量", "NumImageStatus"),
    ]
    fields.extend(
        field(name, data_type, description, source_name=source)
        for name, data_type, description, source in scalar_specs
    )
    fields.extend(
        [
            field("source_kind", "string", "来源类型：snapshot 或 auction", nullable=False),
            field("source_version", "string", "原始快照版本：v1/v2；Auction为空"),
            field("auction_price", "float64", "开盘集合竞价成交价", source_name="Price"),
            field(
                "auction_virtual_qty",
                "int64",
                "开盘集合竞价虚拟匹配量",
                source_name="VirtualAuctionQty",
            ),
            field("auction_leave_qty", "int64", "开盘集合竞价虚拟未匹配量", source_name="LeaveQty"),
            field("auction_side", "string", "开盘集合竞价匹配情况：0/1/2/9", source_name="Side"),
            field("source_row_no", "int64", "转换后文件内稳定行号", nullable=False),
        ]
    )
    return fields


DATASET_PRESETS = (
    DatasetPreset(
        key="tb_lqsj_ths_sector_categories",
        category="tb_lqsj_ths · THS 板块",
        contract=DatasetCreate(
            id="tb_lqsj_ths.cn.index.sector_categories",
            provider="tb_lqsj_ths",
            region="cn",
            instrument="index",
            dataset_name="sector_categories",
            market=None,
            display_name="THS 板块分类",
            description=(
                "tb_lqsj_ths 提供的 THS 板块分类完整快照，覆盖概念、行业、地域、"
                "特色、风格、主题和宽基指数。"
            ),
            update_frequency="daily",
            time_granularity="none",
            collection_bindings=[
                {
                    "purpose": "initial",
                    "collector_key": "tb_lqsj_ths_index",
                    "operation": "sector_categories_initial",
                    "parameters": {},
                },
                {
                    "purpose": "incremental",
                    "collector_key": "tb_lqsj_ths_index",
                    "operation": "sector_categories_incremental",
                    "parameters": {},
                },
            ],
            storage_policy={
                "logical_partition_field": None,
                "calendar_dataset_id": None,
                "layout": "snapshot",
                "write_strategy": "replace_snapshot",
                "compaction": None,
            },
            primary_key=["index_code"],
            time_field=None,
            fields=[
                field("index_code", "string", "THS 指数代码", nullable=False),
                field("name", "string", "板块或指数名称", nullable=False),
                field("count", "int32", "当前成分股数量；部分板块暂不提供", nullable=True),
                field("exchange", "string", "市场范围", nullable=False),
                field("list_date", "date", "发布日期"),
                field(
                    "type",
                    "string",
                    "指数类型；N概念 I行业 R地域 S特色 ST风格 TH主题 BB宽基",
                    nullable=False,
                ),
                field("code", "string", "不含后缀的指数简码", nullable=False),
            ],
        ),
    ),
    DatasetPreset(
        key="tb_lqsj_ths_constituent_stocks",
        category="tb_lqsj_ths · THS 板块",
        contract=DatasetCreate(
            id="tb_lqsj_ths.cn.index.constituent_stocks",
            provider="tb_lqsj_ths",
            region="cn",
            instrument="index",
            dataset_name="constituent_stocks",
            market=None,
            display_name="THS 板块成分股",
            description=(
                "tb_lqsj_ths 提供的 THS 板块每日历史成分股；每行一只股票，按交易日和板块展开。"
            ),
            update_frequency="daily",
            time_granularity="day",
            collection_bindings=[
                {
                    "purpose": "initial",
                    "collector_key": "tb_lqsj_ths_index",
                    "operation": "constituent_stocks_initial",
                    "parameters": {},
                },
                {
                    "purpose": "incremental",
                    "collector_key": "tb_lqsj_ths_index",
                    "operation": "constituent_stocks_incremental",
                    "parameters": {},
                },
                {
                    "purpose": "repair",
                    "collector_key": "tb_lqsj_ths_index",
                    "operation": "constituent_stocks_repair",
                    "parameters": {},
                },
            ],
            storage_policy={
                "logical_partition_field": "trade_date",
                "calendar_dataset_id": "tushare.cn.stock.trade_cal",
                "layout": "yearly_with_delta",
                "write_strategy": "replace_partition",
                "compaction": "yearly",
            },
            primary_key=["trade_date", "index_code", "stock_code"],
            time_field="trade_date",
            fields=[
                field("trade_date", "date", "交易日期", nullable=False),
                field("index_code", "string", "THS 板块指数代码", nullable=False),
                field("stock_code", "string", "成分股票代码", nullable=False),
            ],
        ),
    ),
    DatasetPreset(
        key="tb_lqsj_ths_daily",
        category="tb_lqsj_ths · THS 板块",
        contract=DatasetCreate(
            id="tb_lqsj_ths.cn.index.daily",
            provider="tb_lqsj_ths",
            region="cn",
            instrument="index",
            dataset_name="daily",
            market=None,
            display_name="THS 板块日线",
            description=(
                "tb_lqsj_ths 提供的 THS 板块指数历史日线；每日保存接口返回的全部"
                "可用板块，不以当前板块分类快照限制历史范围。"
            ),
            update_frequency="daily",
            time_granularity="day",
            collection_bindings=[
                {
                    "purpose": "initial",
                    "collector_key": "tb_lqsj_ths_index",
                    "operation": "daily_initial",
                    "parameters": {},
                },
                {
                    "purpose": "incremental",
                    "collector_key": "tb_lqsj_ths_index",
                    "operation": "daily_incremental",
                    "parameters": {},
                },
                {
                    "purpose": "repair",
                    "collector_key": "tb_lqsj_ths_index",
                    "operation": "daily_repair",
                    "parameters": {},
                },
            ],
            storage_policy={
                "logical_partition_field": "trade_date",
                "calendar_dataset_id": "tushare.cn.stock.trade_cal",
                "layout": "yearly_with_delta",
                "write_strategy": "replace_partition",
                "compaction": "yearly",
            },
            primary_key=["ths_code", "trade_date"],
            time_field="trade_date",
            fields=[
                field("ths_code", "string", "THS 指数代码", nullable=False),
                field("trade_date", "date", "交易日期", nullable=False),
                field("open", "float64", "开盘点位", nullable=False),
                field("high", "float64", "最高点位", nullable=False),
                field("low", "float64", "最低点位", nullable=False),
                field("close", "float64", "收盘点位", nullable=False),
                field("pre_close", "float64", "昨日收盘点位", nullable=False),
                field("avg_price", "float64", "板块成分股均价", nullable=False),
                field("change", "float64", "涨跌点", nullable=False),
                field("pct_change", "float64", "涨跌幅", nullable=False, unit="%"),
                field("vol", "float64", "成交量", nullable=False),
                field("turnover_rate", "float64", "换手率", nullable=False, unit="%"),
            ],
        ),
    ),
    DatasetPreset(
        key="tb_lqsj_ths_minute_1m",
        category="tb_lqsj_ths · THS 板块",
        contract=DatasetCreate(
            id="tb_lqsj_ths.cn.index.minute_1m",
            provider="tb_lqsj_ths",
            region="cn",
            instrument="index",
            dataset_name="minute_1m",
            market=None,
            display_name="THS 板块1分钟K",
            description=(
                "tb_lqsj_ths 提供的 THS 板块指数1分钟K；先按交易日取得日线代码全集，"
                "再分批获取该日分钟行情。"
            ),
            update_frequency="daily",
            time_granularity="minute",
            collection_bindings=[
                {
                    "purpose": "initial",
                    "collector_key": "tb_lqsj_ths_index",
                    "operation": "minute_1m_initial",
                    "parameters": {},
                },
                {
                    "purpose": "incremental",
                    "collector_key": "tb_lqsj_ths_index",
                    "operation": "minute_1m_incremental",
                    "parameters": {},
                },
                {
                    "purpose": "repair",
                    "collector_key": "tb_lqsj_ths_index",
                    "operation": "minute_1m_repair",
                    "parameters": {},
                },
            ],
            storage_policy={
                "logical_partition_field": "trade_date",
                "calendar_dataset_id": "tushare.cn.stock.trade_cal",
                "allow_empty_partitions": False,
                "layout": "daily",
                "write_strategy": "replace_partition",
                "compaction": None,
            },
            primary_key=["ths_code", "trade_date", "bar_time"],
            time_field="trade_date",
            fields=[
                field("ths_code", "string", "THS 指数代码", nullable=False),
                field("trade_date", "date", "交易日期", nullable=False),
                field(
                    "bar_time",
                    "int32",
                    "K线结束时间，HHMMSS；093100~113000、130100~150000",
                    nullable=False,
                    unit="HHMMSS",
                    source_name="trade_time",
                ),
                field("open", "float64", "开盘点位", nullable=False),
                field("high", "float64", "最高点位", nullable=False),
                field("low", "float64", "最低点位", nullable=False),
                field("close", "float64", "收盘点位", nullable=False),
                field(
                    "volume",
                    "float64",
                    "成交量；源字段单位为股，入湖时除以100",
                    nullable=False,
                    unit="手",
                ),
                field(
                    "amount",
                    "float64",
                    "成交额；源字段 turnover",
                    nullable=False,
                    unit="元",
                    source_name="turnover",
                ),
                field("turnover_rate", "float64", "换手率", nullable=False, unit="%"),
            ],
        ),
    ),
    DatasetPreset(
        key="tushare_index_basic",
        category="TuShare · 指数",
        contract=DatasetCreate(
            id="tushare.cn.index.index_basic",
            provider="tushare",
            region="cn",
            instrument="index",
            dataset_name="index_basic",
            market=None,
            display_name="指数基本信息",
            description=("TuShare index_basic 指数基本信息，覆盖 CSI、SSE、SZSE、SW。"),
            update_frequency="daily",
            time_granularity="none",
            collection_bindings=[
                {
                    "purpose": "initial",
                    "collector_key": "tushare_cn_stock",
                    "operation": "index_basic_initial",
                    "parameters": {},
                },
                {
                    "purpose": "incremental",
                    "collector_key": "tushare_cn_stock",
                    "operation": "index_basic_incremental",
                    "parameters": {},
                },
            ],
            storage_policy={
                "logical_partition_field": None,
                "calendar_dataset_id": None,
                "layout": "snapshot",
                "write_strategy": "replace_snapshot",
                "compaction": None,
            },
            primary_key=["ts_code"],
            time_field=None,
            fields=[
                field("ts_code", "string", "TS指数代码", nullable=False),
                field("name", "string", "指数简称", nullable=False),
                field("fullname", "string", "指数全称"),
                field("market", "string", "交易所或服务商", nullable=False),
                field("publisher", "string", "发布方", nullable=False),
                field("index_type", "string", "指数风格"),
                field("category", "string", "指数类别", nullable=False),
                field("base_date", "date", "基期"),
                field("base_point", "float64", "基点"),
                field("list_date", "date", "发布日期"),
                field("weight_rule", "string", "加权方式"),
                field("desc", "string", "指数描述"),
                field("exp_date", "date", "终止日期"),
            ],
        ),
    ),
    DatasetPreset(
        key="tushare_index_weight",
        category="TuShare · 指数",
        contract=DatasetCreate(
            id="tushare.cn.index.index_weight", provider="tushare", region="cn",
            instrument="index", dataset_name="index_weight", market=None,
            display_name="指数成分和权重",
            description="按指数基本信息筛选股票指数，获取历史成分及权重，保留上游实际日期。",
            update_frequency="monthly", time_granularity="none",
            collection_bindings=[{
                "purpose": "initial", "collector_key": "tushare_cn_stock",
                "operation": "index_weight_initial", "parameters": {},
            }],
            storage_policy={
                "logical_partition_field": None, "calendar_dataset_id": None,
                "layout": "snapshot", "write_strategy": "replace_snapshot", "compaction": None,
            },
            primary_key=["index_code", "con_code", "trade_date"], time_field=None,
            fields=[
                field("index_code", "string", "指数代码", nullable=False),
                field("con_code", "string", "成分证券代码", nullable=False),
                field("trade_date", "date", "权重数据日期，不代表调样生效日", nullable=False),
                field("weight", "float64", "权重（%）", nullable=False),
            ],
        ),
    ),
    DatasetPreset(
        key="tushare_index_daily",
        category="TuShare · 指数",
        contract=DatasetCreate(
            id="tushare.cn.index.index_daily",
            provider="tushare",
            region="cn",
            instrument="index",
            dataset_name="index_daily",
            market=None,
            display_name="主要指数日线",
            description=(
                "TuShare index_daily 主要指数日线；当前覆盖上证、深证、沪深300、"
                "中证500/1000/2000、上证50、创业板、科创50等 13 个指数。"
            ),
            update_frequency="daily",
            time_granularity="day",
            collection_bindings=[
                {
                    "purpose": "initial",
                    "collector_key": "tushare_cn_stock",
                    "operation": "index_daily_initial",
                    "parameters": {},
                },
                {
                    "purpose": "incremental",
                    "collector_key": "tushare_cn_stock",
                    "operation": "index_daily_incremental",
                    "parameters": {},
                },
                {
                    "purpose": "repair",
                    "collector_key": "tushare_cn_stock",
                    "operation": "index_daily_repair",
                    "parameters": {},
                },
            ],
            storage_policy={
                "logical_partition_field": "trade_date",
                "calendar_dataset_id": "tushare.cn.stock.trade_cal",
                "layout": "yearly_with_delta",
                "write_strategy": "replace_partition",
                "compaction": "yearly",
            },
            primary_key=["ts_code", "trade_date"],
            time_field="trade_date",
            fields=[
                field("ts_code", "string", "TS指数代码", nullable=False),
                field("trade_date", "date", "交易日期", nullable=False),
                field("open", "float64", "开盘点位"),
                field("high", "float64", "最高点位"),
                field("low", "float64", "最低点位"),
                field("close", "float64", "收盘点位"),
                field("pre_close", "float64", "昨日收盘点位"),
                field("change", "float64", "涨跌点"),
                field("pct_chg", "float64", "涨跌幅", unit="%"),
                field("vol", "float64", "成交量", unit="手"),
                field("amount", "float64", "成交额", unit="千元"),
            ],
        ),
    ),
    DatasetPreset(
        key="tb_lhsjk_023199_stock_1m",
        category="lhsjk_023199 · A股分钟",
        contract=DatasetCreate(
            id="tb_sbkj2077.cn.stock.minute_1m",
            provider="tb_sbkj2077",
            region="cn",
            instrument="stock",
            dataset_name="minute_1m",
            market=None,
            display_name="沪深股票1分钟线",
            description=(
                "A股分钟数据（沪深股票）1分钟不复权行情，源文件为按年压缩包和每日更新压缩包。"
            ),
            update_frequency="daily",
            time_granularity="minute",
            collection_bindings=[
                {
                    "purpose": "initial",
                    "collector_key": "minute_baidu",
                    "operation": "minute_1m_initial",
                    "parameters": {},
                },
                {
                    "purpose": "incremental",
                    "collector_key": "minute_baidu",
                    "operation": "minute_1m_incremental",
                    "parameters": {},
                },
                {
                    "purpose": "repair",
                    "collector_key": "minute_baidu",
                    "operation": "minute_1m_repair",
                    "parameters": {},
                },
            ],
            storage_policy={
                "logical_partition_field": "trade_date",
                "calendar_dataset_id": "tushare.cn.stock.trade_cal",
                "layout": "daily",
                "write_strategy": "replace_partition",
                "compaction": None,
            },
            primary_key=["ts_code", "trade_date", "bar_time"],
            time_field="trade_date",
            fields=[
                field("ts_code", "string", "证券代码，例如 600000.SH", nullable=False),
                field("trade_date", "date", "交易日", nullable=False),
                field(
                    "bar_time",
                    "int32",
                    "分钟K线开始时间，HHMMSS",
                    nullable=False,
                    unit="HHMMSS",
                ),
                field("open", "float64", "开盘价", nullable=True, unit="元"),
                field("high", "float64", "最高价", nullable=True, unit="元"),
                field("low", "float64", "最低价", nullable=True, unit="元"),
                field("close", "float64", "收盘价", nullable=True, unit="元"),
                field("volume", "int64", "成交量", nullable=True, unit="手"),
                field("amount", "float64", "成交额", nullable=True, unit="元"),
                field("pct_chg", "float64", "涨跌幅", nullable=True, unit="%"),
                field("amplitude", "float64", "振幅", nullable=True, unit="%"),
            ],
        ),
    ),
    DatasetPreset(
        key="tb_stock_auction_process",
        category="淘宝 · A股",
        contract=DatasetCreate(
            id="tb_lhsjk.cn.stock.auction_process",
            provider="tb_lhsjk",
            region="cn",
            instrument="stock",
            dataset_name="auction_process",
            market=None,
            display_name="A股集合竞价过程",
            description="A股开盘集合竞价期间的匹配金额、匹配量、未匹配量和盘口方向。",
            update_frequency="daily",
            time_granularity="second",
            collection_bindings=[
                {
                    "purpose": "initial",
                    "collector_key": "auction_baidu",
                    "operation": "auction_process_initial",
                    "parameters": {},
                },
                {
                    "purpose": "incremental",
                    "collector_key": "auction_baidu",
                    "operation": "auction_process_incremental",
                    "parameters": {},
                },
                {
                    "purpose": "repair",
                    "collector_key": "auction_baidu",
                    "operation": "auction_process_repair",
                    "parameters": {},
                },
            ],
            storage_policy={
                "logical_partition_field": "trade_date",
                "calendar_dataset_id": "tushare.cn.stock.trade_cal",
                "layout": "yearly_with_delta",
                "write_strategy": "replace_partition",
                "compaction": "yearly",
            },
            primary_key=["ts_code", "trade_date", "event_time", "event_seq"],
            time_field="trade_date",
            fields=[
                field("ts_code", "string", "证券代码", nullable=False, source_name="股票代码"),
                field("trade_date", "date", "交易日", nullable=False),
                field(
                    "event_time",
                    "int32",
                    "竞价时间，HHMMSSmmm",
                    nullable=False,
                    unit="HHMMSSmmm",
                    source_name="时间",
                ),
                field("event_seq", "int32", "同证券同时间记录序号", nullable=False),
                field(
                    "matched_amount", "float64", "匹配金额", unit="元", source_name="匹配金额（元）"
                ),
                field("matched_volume", "int64", "匹配量", unit="手", source_name="匹配量（手）"),
                field(
                    "unmatched_volume", "int64", "未匹配量", unit="手", source_name="未匹配量（手）"
                ),
                field("book_side", "string", "盘口买卖方向", source_name="盘口买卖"),
            ],
        ),
    ),
    *_etf_pcf_presets(),
    DatasetPreset(
        key="tushare_etf_basic",
        category="TuShare · ETF",
        contract=DatasetCreate(
            id="tushare.cn.etf.etf_basic",
            provider="tushare",
            region="cn",
            instrument="etf",
            dataset_name="etf_basic",
            market=None,
            display_name="ETF基础信息",
            description="TuShare etf_basic 国内 ETF 基础信息快照，包含上市、退市和待上市状态。",
            update_frequency="daily",
            time_granularity="none",
            collection_bindings=[
                {
                    "purpose": "initial",
                    "collector_key": "tushare_cn_etf",
                    "operation": "etf_basic_initial",
                    "parameters": {},
                },
                {
                    "purpose": "incremental",
                    "collector_key": "tushare_cn_etf",
                    "operation": "etf_basic_incremental",
                    "parameters": {},
                },
            ],
            storage_policy={
                "logical_partition_field": None,
                "calendar_dataset_id": None,
                "layout": "snapshot",
                "write_strategy": "replace_snapshot",
                "compaction": None,
            },
            primary_key=["ts_code"],
            time_field=None,
            fields=[
                field("ts_code", "string", "ETF交易代码", nullable=False),
                field("csname", "string", "ETF中文简称"),
                field("extname", "string", "ETF扩位简称"),
                field("cname", "string", "基金中文全称"),
                field("index_code", "string", "跟踪指数代码"),
                field("index_name", "string", "跟踪指数中文全称"),
                field("setup_date", "date", "设立日期"),
                field("list_date", "date", "上市日期"),
                field("list_status", "string", "存续状态；L上市 D退市 P待上市", nullable=False),
                field("exchange", "string", "交易所；SH上交所 SZ深交所"),
                field("mgr_name", "string", "基金管理人简称"),
                field("custod_name", "string", "基金托管人名称"),
                field("mgt_fee", "float64", "管理费率", unit="%"),
                field("etf_type", "string", "基金投资通道类型"),
            ],
        ),
    ),
    DatasetPreset(
        key="tushare_etf_fund_daily",
        category="TuShare · ETF",
        contract=DatasetCreate(
            id="tushare.cn.etf.fund_daily",
            provider="tushare",
            region="cn",
            instrument="etf",
            dataset_name="fund_daily",
            market=None,
            display_name="场内基金日线行情",
            description="TuShare fund_daily 场内基金未复权日线行情，按交易日分区。",
            update_frequency="daily",
            time_granularity="day",
            collection_bindings=[
                {
                    "purpose": "initial",
                    "collector_key": "tushare_cn_etf",
                    "operation": "fund_daily_initial",
                    "parameters": {},
                },
                {
                    "purpose": "incremental",
                    "collector_key": "tushare_cn_etf",
                    "operation": "fund_daily_incremental",
                    "parameters": {},
                },
                {
                    "purpose": "repair",
                    "collector_key": "tushare_cn_etf",
                    "operation": "fund_daily_repair",
                    "parameters": {},
                },
            ],
            storage_policy={
                "logical_partition_field": "trade_date",
                "calendar_dataset_id": "tushare.cn.stock.trade_cal",
                "layout": "yearly_with_delta",
                "write_strategy": "replace_partition",
                "compaction": "yearly",
            },
            primary_key=["ts_code", "trade_date"],
            time_field="trade_date",
            fields=[
                field("ts_code", "string", "基金代码", nullable=False),
                field("trade_date", "date", "交易日期", nullable=False),
                field("open", "float64", "开盘价", unit="元"),
                field("high", "float64", "最高价", unit="元"),
                field("low", "float64", "最低价", unit="元"),
                field("close", "float64", "收盘价", unit="元"),
                field("pre_close", "float64", "昨收盘价", unit="元"),
                field("change", "float64", "涨跌额", unit="元"),
                field("pct_chg", "float64", "涨跌幅", unit="%"),
                field("vol", "float64", "成交量", unit="手"),
                field("amount", "float64", "成交额", unit="千元"),
            ],
        ),
    ),
    DatasetPreset(
        key="tushare_etf_fund_adj",
        category="TuShare · ETF",
        contract=DatasetCreate(
            id="tushare.cn.etf.fund_adj",
            provider="tushare",
            region="cn",
            instrument="etf",
            dataset_name="fund_adj",
            market=None,
            display_name="基金复权因子",
            description="TuShare fund_adj 场内基金每日复权因子。",
            update_frequency="daily",
            time_granularity="day",
            collection_bindings=[
                {
                    "purpose": "initial",
                    "collector_key": "tushare_cn_etf",
                    "operation": "fund_adj_initial",
                    "parameters": {},
                },
                {
                    "purpose": "incremental",
                    "collector_key": "tushare_cn_etf",
                    "operation": "fund_adj_incremental",
                    "parameters": {},
                },
                {
                    "purpose": "repair",
                    "collector_key": "tushare_cn_etf",
                    "operation": "fund_adj_repair",
                    "parameters": {},
                },
            ],
            storage_policy={
                "logical_partition_field": "trade_date",
                "calendar_dataset_id": "tushare.cn.stock.trade_cal",
                "layout": "yearly_with_delta",
                "write_strategy": "replace_partition",
                "compaction": "yearly",
            },
            primary_key=["ts_code", "trade_date"],
            time_field="trade_date",
            fields=[
                field("ts_code", "string", "基金代码", nullable=False),
                field("trade_date", "date", "交易日期", nullable=False),
                field("adj_factor", "float64", "复权因子", nullable=False),
            ],
        ),
    ),
    DatasetPreset(
        key="tushare_etf_etf_limit",
        category="TuShare · ETF",
        contract=DatasetCreate(
            id="tushare.cn.etf.etf_limit",
            provider="tushare",
            region="cn",
            instrument="etf",
            dataset_name="etf_limit",
            market=None,
            display_name="ETF每日涨跌停价格",
            description="TuShare etf_limit ETF每日涨跌停价格。",
            update_frequency="daily",
            time_granularity="day",
            collection_bindings=[
                {
                    "purpose": "initial",
                    "collector_key": "tushare_cn_etf",
                    "operation": "etf_limit_initial",
                    "parameters": {},
                },
                {
                    "purpose": "incremental",
                    "collector_key": "tushare_cn_etf",
                    "operation": "etf_limit_incremental",
                    "parameters": {},
                },
                {
                    "purpose": "repair",
                    "collector_key": "tushare_cn_etf",
                    "operation": "etf_limit_repair",
                    "parameters": {},
                },
            ],
            storage_policy={
                "logical_partition_field": "trade_date",
                "calendar_dataset_id": "tushare.cn.stock.trade_cal",
                "layout": "yearly_with_delta",
                "write_strategy": "replace_partition",
                "compaction": "yearly",
            },
            primary_key=["ts_code", "trade_date"],
            time_field="trade_date",
            fields=[
                field("ts_code", "string", "基金代码", nullable=False),
                field("trade_date", "date", "交易日期", nullable=False),
                field("pre_close", "float64", "昨日收盘价", unit="元"),
                field("up_limit", "float64", "涨停价", unit="元", nullable=False),
                field("down_limit", "float64", "跌停价", unit="元", nullable=False),
                field("asset_type", "string", "资产类型"),
                field("exchange", "string", "交易所；SSE上交所 SZSE深交所"),
            ],
        ),
    ),
    DatasetPreset(
        key="tushare_stk_limit",
        category="TuShare · A股",
        contract=DatasetCreate(
            id="tushare.cn.stock.stk_limit",
            provider="tushare",
            region="cn",
            instrument="stock",
            dataset_name="stk_limit",
            market=None,
            display_name="A股每日涨跌停价格",
            description="TuShare stk_limit 全市场股票每日涨跌停价格。",
            update_frequency="daily",
            time_granularity="day",
            collection_bindings=[
                {
                    "purpose": "initial",
                    "collector_key": "tushare_cn_stock",
                    "operation": "stk_limit_initial",
                    "parameters": {},
                },
                {
                    "purpose": "incremental",
                    "collector_key": "tushare_cn_stock",
                    "operation": "stk_limit_incremental",
                    "parameters": {},
                },
                {
                    "purpose": "repair",
                    "collector_key": "tushare_cn_stock",
                    "operation": "stk_limit_repair",
                    "parameters": {},
                },
            ],
            storage_policy={
                "logical_partition_field": "trade_date",
                "calendar_dataset_id": "tushare.cn.stock.trade_cal",
                "layout": "yearly_with_delta",
                "write_strategy": "replace_partition",
                "compaction": "yearly",
            },
            primary_key=["ts_code", "trade_date"],
            time_field="trade_date",
            fields=[
                field("ts_code", "string", "TS股票代码", nullable=False),
                field("trade_date", "date", "交易日期", nullable=False),
                field("pre_close", "float64", "昨日收盘价", unit="元"),
                field("up_limit", "float64", "涨停价", unit="元", nullable=False),
                field("down_limit", "float64", "跌停价", unit="元", nullable=False),
                field("asset_type", "string", "资产类型"),
                field("exchange", "string", "交易所；SSE/SZSE/BSE"),
            ],
        ),
    ),
    DatasetPreset(
        key="tushare_suspend_d",
        category="TuShare · A股",
        contract=DatasetCreate(
            id="tushare.cn.stock.suspend_d",
            provider="tushare",
            region="cn",
            instrument="stock",
            dataset_name="suspend_d",
            market=None,
            display_name="A股每日停复牌信息",
            description="TuShare suspend_d 股票每日停牌和复牌记录。",
            update_frequency="daily",
            time_granularity="day",
            collection_bindings=[
                {
                    "purpose": "initial",
                    "collector_key": "tushare_cn_stock",
                    "operation": "suspend_d_initial",
                    "parameters": {},
                },
                {
                    "purpose": "incremental",
                    "collector_key": "tushare_cn_stock",
                    "operation": "suspend_d_incremental",
                    "parameters": {},
                },
                {
                    "purpose": "repair",
                    "collector_key": "tushare_cn_stock",
                    "operation": "suspend_d_repair",
                    "parameters": {},
                },
            ],
            storage_policy={
                "logical_partition_field": "trade_date",
                "calendar_dataset_id": "tushare.cn.stock.trade_cal",
                "layout": "yearly_with_delta",
                "write_strategy": "replace_partition",
                "compaction": "yearly",
            },
            primary_key=["ts_code", "trade_date", "suspend_type"],
            time_field="trade_date",
            fields=[
                field("ts_code", "string", "TS股票代码", nullable=False),
                field("trade_date", "date", "停复牌日期", nullable=False),
                field("suspend_timing", "string", "日内停牌时间段"),
                field("suspend_type", "string", "停复牌类型；S停牌 R复牌", nullable=False),
            ],
        ),
    ),
    DatasetPreset(
        key="tushare_adj_factor",
        category="TuShare · A股",
        contract=DatasetCreate(
            id="tushare.cn.stock.adj_factor",
            provider="tushare",
            region="cn",
            instrument="stock",
            dataset_name="adj_factor",
            market=None,
            display_name="A股复权因子",
            description="TuShare adj_factor A股每日复权因子。",
            update_frequency="daily",
            time_granularity="day",
            collection_bindings=[
                {
                    "purpose": "initial",
                    "collector_key": "tushare_cn_stock",
                    "operation": "adj_factor_initial",
                    "parameters": {},
                },
                {
                    "purpose": "incremental",
                    "collector_key": "tushare_cn_stock",
                    "operation": "adj_factor_incremental",
                    "parameters": {},
                },
            ],
            storage_policy={
                "logical_partition_field": "trade_date",
                "calendar_dataset_id": "tushare.cn.stock.trade_cal",
                "layout": "yearly_with_delta",
                "write_strategy": "replace_partition",
                "compaction": "yearly",
            },
            primary_key=["ts_code", "trade_date"],
            time_field="trade_date",
            fields=[
                field("ts_code", "string", "TS代码", nullable=False),
                field("trade_date", "date", "交易日期", nullable=False),
                field("adj_factor", "float64", "复权因子", nullable=False),
            ],
        ),
    ),
    DatasetPreset(
        key="tushare_trade_cal",
        category="TuShare · A股",
        contract=DatasetCreate(
            id="tushare.cn.stock.trade_cal",
            provider="tushare",
            region="cn",
            instrument="stock",
            dataset_name="trade_cal",
            market=None,
            display_name="A股交易日历",
            description="TuShare trade_cal 上交所交易日历；沪深北股票交易所共用交易日安排。",
            update_frequency="monthly",
            time_granularity="day",
            collection_bindings=[
                {
                    "purpose": "initial",
                    "collector_key": "tushare_cn_stock",
                    "operation": "trade_cal_initial",
                    "parameters": {},
                },
                {
                    "purpose": "incremental",
                    "collector_key": "tushare_cn_stock",
                    "operation": "trade_cal_incremental",
                    "parameters": {},
                },
            ],
            storage_policy={
                "logical_partition_field": None,
                "calendar_dataset_id": None,
                "layout": "snapshot",
                "write_strategy": "replace_snapshot",
                "compaction": None,
            },
            primary_key=["exchange", "cal_date"],
            time_field="cal_date",
            fields=[
                field("exchange", "string", "交易所代码", nullable=False),
                field("cal_date", "date", "日历日期", nullable=False),
                field("is_open", "int32", "是否交易", nullable=False),
                field("pretrade_date", "date", "上一交易日"),
            ],
        ),
    ),
    DatasetPreset(
        key="tushare_dividend",
        category="TuShare · A股",
        contract=DatasetCreate(
            id="tushare.cn.stock.dividend", provider="tushare", region="cn",
            instrument="stock", dataset_name="dividend", market=None,
            display_name="A股分红送股",
            description=("TuShare 分红送股全部阶段和历史的当前快照。每日逐股票全量刷新，"
                         "保留修订与空日期；非历史时点可见性数据。"),
            update_frequency="daily", time_granularity="none",
            collection_bindings=[
                {"purpose": purpose, "collector_key": "tushare_cn_stock",
                 "operation": f"dividend_{purpose}", "parameters": {}}
                for purpose in ("initial", "incremental")
            ],
            storage_policy={
                "logical_partition_field": None, "calendar_dataset_id": None,
                "layout": "snapshot", "write_strategy": "replace_snapshot", "compaction": None,
            },
            primary_key=["ts_code", "source_row_no"], time_field=None,
            fields=[
                field("ts_code", "string", "股票代码，保持供应商市场后缀", nullable=False),
                field("end_date", "date", "分红所属报告期截止日，不是公告日"),
                field("ann_date", "date", "公告日期（预案、决案）；历史记录可缺失"),
                field("div_proc", "string", "实施进度，保留全部来源阶段"),
                field("stk_div", "float64", "每股送转数量", unit="股/股"),
                field("stk_bo_rate", "float64", "每股送股数量", unit="股/股"),
                field("stk_co_rate", "float64", "每股转增数量", unit="股/股"),
                field("cash_div", "float64", "每股分红（税后），保留来源值", unit="元/股"),
                field("cash_div_tax", "float64", "每股分红（税前）", unit="元/股"),
                field("record_date", "date", "股权登记日"),
                field("ex_date", "date", "除权除息日"),
                field("pay_date", "date", "派息日"),
                field("div_listdate", "date", "红股上市日"),
                field("imp_ann_date", "date", "实施公告日"),
                field("base_date", "date", "分红基准日"),
                field("base_share", "float64", "分红基准股本", unit="万股"),
                field("source_row_no", "int64",
                      "本次快照单股票响应行号，从1起；刷新后可变，不是分红事件ID", nullable=False),
            ],
        ),
    ),
    DatasetPreset(
        key="tushare_namechange",
        category="TuShare · A股",
        contract=DatasetCreate(
            id="tushare.cn.stock.namechange",
            provider="tushare",
            region="cn",
            instrument="stock",
            dataset_name="namechange",
            market=None,
            display_name="A股股票曾用名",
            description="TuShare namechange 全部股票历史名称变更记录。",
            update_frequency="daily",
            time_granularity="none",
            collection_bindings=[
                {
                    "purpose": "initial",
                    "collector_key": "tushare_cn_stock",
                    "operation": "namechange_initial",
                    "parameters": {},
                },
                {
                    "purpose": "incremental",
                    "collector_key": "tushare_cn_stock",
                    "operation": "namechange_incremental",
                    "parameters": {},
                },
            ],
            storage_policy={
                "logical_partition_field": None,
                "calendar_dataset_id": None,
                "layout": "snapshot",
                "write_strategy": "replace_snapshot",
                "compaction": None,
            },
            primary_key=["ts_code", "start_date", "name"],
            time_field=None,
            fields=[
                field("ts_code", "string", "TS代码", nullable=False),
                field("name", "string", "证券名称", nullable=False),
                field("start_date", "date", "名称生效日期", nullable=False),
                field("end_date", "date", "名称结束日期"),
                field("ann_date", "date", "公告日期"),
                field("change_reason", "string", "变更原因", nullable=False),
            ],
        ),
    ),
    DatasetPreset(
        key="tushare_stock_basic",
        category="TuShare · A股",
        contract=DatasetCreate(
            id="tushare.cn.stock.stock_basic",
            provider="tushare",
            region="cn",
            instrument="stock",
            dataset_name="stock_basic",
            market=None,
            display_name="A股股票列表",
            description="TuShare stock_basic 全部股票基础信息，包含上市、退市和暂停上市状态。",
            update_frequency="daily",
            time_granularity="none",
            collection_bindings=[
                {
                    "purpose": "initial",
                    "collector_key": "tushare_cn_stock",
                    "operation": "stock_basic_initial",
                    "parameters": {},
                },
                {
                    "purpose": "incremental",
                    "collector_key": "tushare_cn_stock",
                    "operation": "stock_basic_incremental",
                    "parameters": {},
                },
            ],
            storage_policy={
                "logical_partition_field": None,
                "calendar_dataset_id": None,
                "layout": "snapshot",
                "write_strategy": "replace_snapshot",
                "compaction": None,
            },
            primary_key=["ts_code"],
            time_field=None,
            fields=[
                field("ts_code", "string", "TS代码", nullable=False),
                field("symbol", "string", "股票代码"),
                field("name", "string", "股票名称"),
                field("area", "string", "地域"),
                field("industry", "string", "所属行业"),
                field("fullname", "string", "股票全称"),
                field("enname", "string", "英文全称"),
                field("cnspell", "string", "拼音缩写"),
                field("market", "string", "市场类型"),
                field("exchange", "string", "交易所代码"),
                field("curr_type", "string", "交易货币"),
                field("list_status", "string", "上市状态"),
                field("list_date", "date", "上市日期"),
                field("delist_date", "date", "退市日期"),
                field("is_hs", "string", "沪深港通标的"),
                field("act_name", "string", "实控人名称"),
                field("act_ent_type", "string", "实控人企业性质"),
            ],
        ),
    ),
    DatasetPreset(
        key="tushare_stock_st",
        category="TuShare · A股",
        contract=DatasetCreate(
            id="tushare.cn.stock.stock_st",
            provider="tushare",
            region="cn",
            instrument="stock",
            dataset_name="stock_st",
            market=None,
            display_name="A股 ST 股票列表",
            description="TuShare stock_st 历史每日 ST 股票列表及风险警示类型。",
            update_frequency="daily",
            time_granularity="day",
            collection_bindings=[
                {
                    "purpose": "initial",
                    "collector_key": "tushare_cn_stock",
                    "operation": "stock_st_initial",
                    "parameters": {},
                },
                {
                    "purpose": "incremental",
                    "collector_key": "tushare_cn_stock",
                    "operation": "stock_st_incremental",
                    "parameters": {},
                },
            ],
            storage_policy={
                "logical_partition_field": "trade_date",
                "calendar_dataset_id": "tushare.cn.stock.trade_cal",
                "allow_empty_partitions": True,
                "layout": "yearly_with_delta",
                "write_strategy": "replace_partition",
                "compaction": "yearly",
            },
            primary_key=["ts_code", "trade_date"],
            time_field="trade_date",
            fields=[
                field("ts_code", "string", "TuShare 股票代码", nullable=False),
                field("name", "string", "股票名称", nullable=False),
                field("trade_date", "date", "交易日期", nullable=False),
                field("type", "string", "风险警示类型代码", nullable=False),
                field("type_name", "string", "风险警示类型名称", nullable=False),
            ],
        ),
    ),
    DatasetPreset(
        key="tushare_daily",
        category="TuShare · A股",
        contract=DatasetCreate(
            id="tushare.cn.stock.daily",
            provider="tushare",
            region="cn",
            instrument="stock",
            dataset_name="daily",
            market=None,
            display_name="A股日K",
            description="TuShare daily 未复权日线行情。",
            update_frequency="daily",
            time_granularity="day",
            collection_bindings=[
                {
                    "purpose": "initial",
                    "collector_key": "tushare_cn_stock",
                    "operation": "daily_initial",
                    "parameters": {},
                },
                {
                    "purpose": "incremental",
                    "collector_key": "tushare_cn_stock",
                    "operation": "daily_incremental",
                    "parameters": {},
                },
            ],
            storage_policy={
                "logical_partition_field": "trade_date",
                "calendar_dataset_id": "tushare.cn.stock.trade_cal",
                "layout": "yearly_with_delta",
                "write_strategy": "replace_partition",
                "compaction": "yearly",
            },
            primary_key=["ts_code", "trade_date"],
            time_field="trade_date",
            fields=[
                field("ts_code", "string", "TS代码", nullable=False),
                field("trade_date", "date", "交易日期", nullable=False),
                field("open", "float64", "开盘价"),
                field("high", "float64", "最高价"),
                field("low", "float64", "最低价"),
                field("close", "float64", "收盘价"),
                field("pre_close", "float64", "昨收价"),
                field("change", "float64", "涨跌额"),
                field("pct_chg", "float64", "涨跌幅", unit="%"),
                field("vol", "float64", "成交量", unit="手"),
                field("amount", "float64", "成交额", unit="千元"),
            ],
        ),
    ),
    DatasetPreset(
        key="tushare_daily_basic",
        category="TuShare · A股",
        contract=DatasetCreate(
            id="tushare.cn.stock.daily_basic",
            provider="tushare", region="cn", instrument="stock",
            dataset_name="daily_basic", market=None, display_name="A股每日指标",
            description="TuShare daily_basic 全市场估值、股息率、股本、市值及收盘涨跌状态。",
            update_frequency="daily", time_granularity="day",
            collection_bindings=[
                {"purpose": purpose, "collector_key": "tushare_cn_stock",
                 "operation": f"daily_basic_{purpose}", "parameters": {}}
                for purpose in ("initial", "incremental", "repair")
            ],
            storage_policy={
                "logical_partition_field": "trade_date",
                "calendar_dataset_id": "tushare.cn.stock.trade_cal",
                "layout": "yearly_with_delta", "write_strategy": "replace_partition",
                "compaction": "yearly",
            },
            primary_key=["ts_code", "trade_date"], time_field="trade_date",
            fields=[
                field("ts_code", "string", "TS股票代码", nullable=False),
                field("trade_date", "date", "交易日期", nullable=False),
                field("close", "float64", "收盘价", unit="元"),
                field("turnover_rate", "float64", "换手率", unit="%"),
                field("turnover_rate_f", "float64", "自由流通股换手率", unit="%"),
                field("volume_ratio", "float64", "量比"),
                field("pe", "float64", "市盈率"),
                field("pe_ttm", "float64", "滚动市盈率"),
                field("pb", "float64", "市净率"),
                field("ps", "float64", "市销率"),
                field("ps_ttm", "float64", "滚动市销率"),
                field("dv_ratio", "float64", "股息率（上年除息）", unit="%"),
                field("dv_ttm", "float64", "滚动股息率（近12个月）", unit="%"),
                field("total_share", "float64", "总股本", unit="万股"),
                field("float_share", "float64", "流通股本", unit="万股"),
                field("free_share", "float64", "自由流通股本", unit="万股"),
                field("total_mv", "float64", "总市值", unit="万元"),
                field("circ_mv", "float64", "流通市值", unit="万元"),
                field("limit_status", "int32", "收盘涨跌状态（0 至 6）"),
            ],
        ),
    ),
    DatasetPreset(
        key="wind_l2_order_sz",
        category="Wind · A股 L2",
        contract=DatasetCreate(
            id="tb_xxlpd.cn.stock.l2_order.sz",
            provider="tb_xxlpd",
            region="cn",
            instrument="stock",
            dataset_name="l2_order",
            market="sz",
            display_name="Wind A股逐笔委托（深市）",
            description=(
                "Wind A股 L2 逐笔委托（深市），源文件 SZ/YYYYMMDD/order.parquet。"
                "时间格式 HHMMSSmmm，价格精度 0.0001 元。"
            ),
            update_frequency="daily",
            time_granularity="tick",
            collection_bindings=[
                {
                    "purpose": "initial",
                    "collector_key": "l2_sz_baidu",
                    "operation": "wind_l2_initial",
                },
                {
                    "purpose": "incremental",
                    "collector_key": "l2_sz_baidu",
                    "operation": "wind_l2_incremental",
                },
            ],
            storage_policy={
                "logical_partition_field": "trade_date",
                "calendar_dataset_id": "tushare.cn.stock.trade_cal",
                "layout": "daily",
                "write_strategy": "replace_partition",
                "compaction": None,
            },
            primary_key=["trade_date", "symbol", "exchange_order_no"],
            time_field="event_time",
            fields=[
                field(
                    "symbol",
                    "string",
                    "万得证券代码",
                    nullable=False,
                    source_name="万得代码",
                ),
                field(
                    "exchange_code",
                    "string",
                    "交易所数字证券代码",
                    nullable=False,
                    source_name="交易所代码",
                ),
                field(
                    "trade_date",
                    "date",
                    "交易日",
                    nullable=False,
                    source_name="自然日",
                ),
                field(
                    "event_time",
                    "int32",
                    "事件时间，HHMMSSmmm",
                    nullable=False,
                    unit="HHMMSSmmm",
                    source_name="时间",
                ),
                field(
                    "channel_code",
                    "string",
                    "频道代码",
                    nullable=False,
                    source_name="委托编号",
                ),
                field(
                    "exchange_order_no",
                    "int64",
                    "交易所委托号",
                    nullable=False,
                    source_name="交易所委托号",
                ),
                field(
                    "order_type",
                    "string",
                    "委托类型；0=限价，1=市价，U=本方最优",
                    nullable=False,
                    source_name="委托类型",
                ),
                field(
                    "side",
                    "string",
                    "买卖方向，B=买入，S=卖出",
                    nullable=False,
                    source_name="委托代码",
                ),
                field(
                    "price",
                    "int64",
                    "委托价格，精度 0.0001 元",
                    nullable=False,
                    unit="0.0001 元",
                    source_name="委托价格",
                ),
                field(
                    "volume",
                    "int64",
                    "委托数量，单位股",
                    nullable=False,
                    unit="股",
                    source_name="委托数量",
                ),
            ],
        ),
    ),
    DatasetPreset(
        key="wind_l2_trade_sz",
        category="Wind · A股 L2",
        contract=DatasetCreate(
            id="tb_xxlpd.cn.stock.l2_trade.sz",
            provider="tb_xxlpd",
            region="cn",
            instrument="stock",
            dataset_name="l2_trade",
            market="sz",
            display_name="Wind A股逐笔成交（深市）",
            description=(
                "Wind A股 L2 逐笔成交（深市），源文件 SZ/YYYYMMDD/trade.parquet。"
                "时间格式 HHMMSSmmm，价格精度 0.0001 元。"
                "成交代码 C=撤单，0 或空=成交。"
            ),
            update_frequency="daily",
            time_granularity="tick",
            collection_bindings=[
                {
                    "purpose": "initial",
                    "collector_key": "l2_sz_baidu",
                    "operation": "wind_l2_initial",
                },
                {
                    "purpose": "incremental",
                    "collector_key": "l2_sz_baidu",
                    "operation": "wind_l2_incremental",
                },
            ],
            storage_policy={
                "logical_partition_field": "trade_date",
                "calendar_dataset_id": "tushare.cn.stock.trade_cal",
                "layout": "daily",
                "write_strategy": "replace_partition",
                "compaction": None,
            },
            primary_key=["trade_date", "symbol", "trade_no"],
            time_field="event_time",
            fields=[
                field(
                    "symbol",
                    "string",
                    "万得证券代码",
                    nullable=False,
                    source_name="万得代码",
                ),
                field(
                    "exchange_code",
                    "string",
                    "交易所数字证券代码",
                    nullable=False,
                    source_name="交易所代码",
                ),
                field(
                    "trade_date",
                    "date",
                    "交易日",
                    nullable=False,
                    source_name="自然日",
                ),
                field(
                    "event_time",
                    "int32",
                    "事件时间，HHMMSSmmm",
                    nullable=False,
                    unit="HHMMSSmmm",
                    source_name="时间",
                ),
                field(
                    "trade_no",
                    "int64",
                    "成交编号",
                    nullable=False,
                    source_name="成交编号",
                ),
                field(
                    "trade_code",
                    "string",
                    "成交代码；C=撤单，0 或空=成交",
                    nullable=True,
                    source_name="成交代码",
                ),
                field(
                    "order_code",
                    "string",
                    "委托代码（保留字段）",
                    nullable=True,
                    source_name="委托代码",
                ),
                field(
                    "side",
                    "string",
                    "BS 标志，B=买入，S=卖出",
                    nullable=True,
                    source_name="BS标志",
                ),
                field(
                    "price",
                    "int64",
                    "成交价格，精度 0.0001 元",
                    nullable=False,
                    unit="0.0001 元",
                    source_name="成交价格",
                ),
                field(
                    "volume",
                    "int64",
                    "成交数量，单位股",
                    nullable=False,
                    unit="股",
                    source_name="成交数量",
                ),
                field(
                    "ask_order_no",
                    "int64",
                    "叫卖序号",
                    nullable=False,
                    source_name="叫卖序号",
                ),
                field(
                    "bid_order_no",
                    "int64",
                    "叫买序号",
                    nullable=False,
                    source_name="叫买序号",
                ),
            ],
        ),
    ),
    DatasetPreset(
        key="zhongtai_l2_order_sz",
        category="中泰 · A股 L2",
        contract=DatasetCreate(
            id="zhongtai.cn.stock.l2_order.sz",
            provider="zhongtai",
            region="cn",
            instrument="stock",
            dataset_name="l2_order",
            market="sz",
            display_name="中泰证券 A股逐笔委托（深市）",
            description=(
                "中泰证券历史 L2 逐笔委托（深市），仅历史数据，不再更新；"
                "字段已对齐 Wind 深市 L2 契约。"
            ),
            update_frequency="manual",
            time_granularity="tick",
            is_historical=True,
            collection_bindings=[],
            storage_policy={
                "logical_partition_field": "trade_date",
                "calendar_dataset_id": "tushare.cn.stock.trade_cal",
                "layout": "daily",
                "write_strategy": "replace_partition",
                "compaction": None,
            },
            primary_key=["trade_date", "symbol", "exchange_order_no"],
            time_field="event_time",
            fields=_zhongtai_order_fields(),
        ),
    ),
    DatasetPreset(
        key="zhongtai_l2_trade_sz",
        category="中泰 · A股 L2",
        contract=DatasetCreate(
            id="zhongtai.cn.stock.l2_trade.sz",
            provider="zhongtai",
            region="cn",
            instrument="stock",
            dataset_name="l2_trade",
            market="sz",
            display_name="中泰证券 A股逐笔成交（深市）",
            description=(
                "中泰证券历史 L2 逐笔成交（深市），仅历史数据，不再更新；"
                "字段已对齐 Wind 深市 L2 契约。"
            ),
            update_frequency="manual",
            time_granularity="tick",
            is_historical=True,
            collection_bindings=[],
            storage_policy={
                "logical_partition_field": "trade_date",
                "calendar_dataset_id": "tushare.cn.stock.trade_cal",
                "layout": "daily",
                "write_strategy": "replace_partition",
                "compaction": None,
            },
            primary_key=["trade_date", "symbol", "trade_no"],
            time_field="event_time",
            fields=_zhongtai_trade_fields(),
        ),
    ),
    DatasetPreset(
        key="zhongtai_l2_depth_sh_stock",
        category="中泰 · A股 L2 盘口（沪市历史）",
        contract=DatasetCreate(
            id="zhongtai.cn.stock.l2_depth.sh",
            provider="zhongtai",
            region="cn",
            instrument="stock",
            dataset_name="l2_depth",
            market="sh",
            display_name="中泰证券 A股 L2 深度盘口（沪市历史）",
            description=(
                "中泰证券上海历史盘口快照转换数据；仅股票，含开盘/收盘集合竞价阶段。"
                "该数据集只做历史导入，不配置中泰在线采集器，后续更新由 Wind L2 独立数据集负责。"
            ),
            update_frequency="manual",
            time_granularity="tick",
            is_historical=True,
            collection_bindings=[],
            storage_policy={
                "logical_partition_field": "trade_date",
                "calendar_dataset_id": "tushare.cn.stock.trade_cal",
                "layout": "daily",
                "write_strategy": "replace_partition",
                "compaction": None,
            },
            primary_key=["trade_date", "symbol", "snapshot_time", "source_row_no"],
            time_field="snapshot_time",
            fields=_zhongtai_snapshot_fields(),
        ),
    ),
    DatasetPreset(
        key="zhongtai_l2_depth_sh_etf",
        category="中泰 · ETF L2 盘口（沪市历史）",
        contract=DatasetCreate(
            id="zhongtai.cn.etf.l2_depth.sh",
            provider="zhongtai",
            region="cn",
            instrument="etf",
            dataset_name="l2_depth",
            market="sh",
            display_name="中泰证券 ETF L2 深度盘口（沪市历史）",
            description=(
                "中泰证券上海历史盘口快照转换数据；仅ETF，含开盘/收盘集合竞价阶段。"
                "该数据集只做历史导入，不配置中泰在线采集器，后续更新由 Wind L2 独立数据集负责。"
            ),
            update_frequency="manual",
            time_granularity="tick",
            is_historical=True,
            collection_bindings=[],
            storage_policy={
                "logical_partition_field": "trade_date",
                "calendar_dataset_id": "tushare.cn.stock.trade_cal",
                "layout": "daily",
                "write_strategy": "replace_partition",
                "compaction": None,
            },
            primary_key=["trade_date", "symbol", "snapshot_time", "source_row_no"],
            time_field="snapshot_time",
            fields=_zhongtai_snapshot_fields(),
        ),
    ),
    DatasetPreset(
        key="zhongtai_l2_depth_sz_stock",
        category="中泰 · A股 L2 盘口（深市历史）",
        contract=DatasetCreate(
            id="zhongtai.cn.stock.l2_depth.sz",
            provider="zhongtai", region="cn", instrument="stock",
            dataset_name="l2_depth", market="sz",
            display_name="中泰证券 A股 L2 深度盘口（深市历史）",
            description="新旧版深市历史盘口统一表，保留原有竞价记录与未匹配基础/档位行；缺失字段为空。仅历史转换导入。",
            update_frequency="manual", time_granularity="tick", is_historical=True,
            collection_bindings=[],
            storage_policy={
                "logical_partition_field": "trade_date",
                "calendar_dataset_id": "tushare.cn.stock.trade_cal",
                "layout": "daily", "write_strategy": "replace_partition", "compaction": None,
            },
            primary_key=["trade_date", "symbol", "record_no"],
            time_field="send_time",
            fields=json.loads(files("quantstone_data.converters")
                              .joinpath("zhongtai_sz_depth_schema.json").read_text()),
        ),
    ),
    DatasetPreset(
        key="zhongtai_l2_depth_sz_etf",
        category="中泰 · ETF L2 盘口（深市历史）",
        contract=DatasetCreate(
            id="zhongtai.cn.etf.l2_depth.sz",
            provider="zhongtai", region="cn", instrument="etf",
            dataset_name="l2_depth", market="sz",
            display_name="中泰证券 ETF L2 深度盘口（深市历史）",
            description="新旧版深市历史盘口统一表，保留原有竞价记录与未匹配基础/档位行；缺失字段为空。仅历史转换导入。",
            update_frequency="manual", time_granularity="tick", is_historical=True,
            collection_bindings=[],
            storage_policy={
                "logical_partition_field": "trade_date",
                "calendar_dataset_id": "tushare.cn.stock.trade_cal",
                "layout": "daily", "write_strategy": "replace_partition", "compaction": None,
            },
            primary_key=["trade_date", "symbol", "record_no"],
            time_field="send_time",
            fields=json.loads(files("quantstone_data.converters")
                              .joinpath("zhongtai_sz_depth_schema.json").read_text()),
        ),
    ),
)


DATASET_PRESETS += tuple(
    DatasetPreset(
        key=f"wind_l2_depth_{market}",
        category="Wind · 股票/ETF L2",
        contract=DatasetCreate(
            id=dataset_id, provider="tb_xxlpd", region="cn",
            instrument="etf" if market.startswith("etf_") else "stock",
            dataset_name="l2_depth", market=market[-2:],
            display_name=(f"Wind {'ETF' if market.startswith('etf_') else 'A股'}十档盘口"
                          f"（{'沪市' if market.endswith('sh') else '深市'}）"),
            description="Wind 行情CSV原生字段，保留盘前、竞价和同时间记录；价格为0.0001元整数。",
            update_frequency="daily", time_granularity="second_3", is_historical=False,
            primary_key=["trade_date", "symbol", "source_row_no"], time_field="event_time",
            fields=wind_depth_fields(market),
            collection_bindings=[
                {"purpose": purpose, "collector_key": "l2_sz_baidu",
                 "operation": f"wind_l2_{purpose}"}
                for purpose in ("initial", "incremental", "repair")
            ],
            storage_policy={
                "logical_partition_field": "trade_date",
                "calendar_dataset_id": "tushare.cn.stock.trade_cal",
                "layout": "daily", "write_strategy": "replace_partition", "compaction": None,
            },
        ),
    )
    for market, dataset_id in WIND_DEPTH_IDS.items()
)


@router.get("", response_model=list[DatasetPreset])
def list_dataset_presets() -> tuple[DatasetPreset, ...]:
    return DATASET_PRESETS
