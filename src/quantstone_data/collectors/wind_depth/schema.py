"""Wind 股票行情 CSV 原生字段；与中泰契约分别维护。"""

import re

import pyarrow as pa

from ...field_types import arrow_type

PREFIXES = {
    "sz": ("000", "001", "002", "003", "300", "301", "302"),
    "sh": ("600", "601", "603", "605", "688", "689"),
}
DATASET_IDS = {market: f"tb_xxlpd.cn.stock.l2_depth.{market}" for market in PREFIXES}
ETF_PREFIXES = {
    "sz": ("158", "159"),
    "sh": ("510", "511", "512", "513", "515", "516", "517", "518", "520", "530",
           "526", "551", "560", "561", "562", "563", "581", "588", "589"),
}
ETF_DATASET_IDS = {f"etf_{m}": f"tb_xxlpd.cn.etf.l2_depth.{m}" for m in PREFIXES}
ALL_DATASET_IDS = {**DATASET_IDS, **ETF_DATASET_IDS}


def stock_market(symbol: str) -> str | None:
    if not re.fullmatch(r"[0-9]{6}\.(SH|SZ)", symbol):
        return None
    market = symbol[-2:].lower()
    return market if symbol.startswith(PREFIXES[market]) else None


def depth_group(symbol: str) -> str | None:
    stock = stock_market(symbol)
    if stock:
        return stock
    symbol = symbol.upper()
    if not re.fullmatch(r"[0-9]{6}\.(SH|SZ)", symbol):
        return None
    if symbol.startswith(ETF_PREFIXES["sz"]) and symbol.endswith(".SZ"):
        return "etf_sz"
    # 来源把沪市ETF的目录及万得代码也标成.SZ；依已核实的沪市ETF号段归类。
    if symbol.startswith(ETF_PREFIXES["sh"]):
        return "etf_sh"
    return None


def canonical_symbol(symbol: str, group: str) -> str:
    return symbol[:6] + "." + group[-2:].upper() if group.startswith("etf_") else symbol


def _field(name, source, kind="int64", unit=None, nullable=True, description=None):
    return dict(
        name=name,
        source_name=source,
        data_type=kind,
        unit=unit,
        nullable=nullable,
        description=description or source,
    )


FIELDS = [
    _field("symbol", "万得代码", "string", nullable=False),
    _field("exchange_code", "交易所代码", "string", nullable=False),
    _field("trade_date", "自然日", "date", nullable=False),
    _field("event_time", "时间", "int32", "HHMMSSmmm", False),
    _field("last_price", "成交价", unit="0.0001 元"),
    _field("volume", "成交量", unit="股"),
    _field("amount", "成交额", unit="元（供应商整数）"),
    _field("num_trades", "成交笔数"),
    _field("iopv", "IOPV", description="供应商原始整数IOPV，股票样本为0；不推断倍率"),
    _field("trade_flag", "成交标志", "string"),
    _field("side", "BS标志", "string"),
    _field("total_volume", "当日累计成交量", unit="股"),
    _field("total_amount", "当日成交额", unit="元（供应商整数）"),
    *[
        _field(name, source, unit="0.0001 元")
        for name, source in [
            ("high_price", "最高价"),
            ("low_price", "最低价"),
            ("open_price", "开盘价"),
            ("pre_close", "前收盘"),
        ]
    ],
    *[
        _field(f"{side}_{kind}_{level}", f"{source}{level}", unit=unit)
        for side, kind, source, unit in [
            ("ask", "price", "申卖价", "0.0001 元"),
            ("ask", "volume", "申卖量", "股"),
            ("bid", "price", "申买价", "0.0001 元"),
            ("bid", "volume", "申买量", "股"),
        ]
        for level in range(1, 11)
    ],
    _field("weighted_ask_price", "加权平均叫卖价", unit="0.0001 元"),
    _field("weighted_bid_price", "加权平均叫买价", unit="0.0001 元"),
    _field("total_ask_volume", "叫卖总量", unit="股"),
    _field("total_bid_volume", "叫买总量", unit="股"),
    _field("unweighted_index", "不加权指数", description="供应商原始整数，不推断倍率"),
    _field("num_instruments", "品种总数"),
    _field("num_rising", "上涨品种数"),
    _field("num_falling", "下跌品种数"),
    _field("num_unchanged", "持平品种数"),
    _field(
        "source_row_no",
        "source_row_no",
        nullable=False,
        description="单证券CSV数据行号，从1开始；不是交易所序号，保留同时间记录",
    ),
]
SOURCE_FIELDS = FIELDS[:-1]
SOURCE_NAMES = [field["source_name"] for field in SOURCE_FIELDS]
SCHEMA = pa.schema([pa.field(f["name"], arrow_type(f["data_type"]), f["nullable"]) for f in FIELDS])
ETF_FIELDS = [
    {**f, "unit": "份" if f["unit"] == "股" else f["unit"]}
    for f in FIELDS
] + [_field("source_symbol", "万得代码", "string", nullable=False,
            description="来源原始代码；symbol按已核实ETF市场修正后缀，原值在本列保留")]
ETF_FIELDS[0] = {**ETF_FIELDS[0], "description": "按ETF实际市场修正后缀的证券代码"}
ETF_FIELDS[8] = {**ETF_FIELDS[8], "description": "供应商原始整数IOPV，不推断倍率"}
ETF_SCHEMA = pa.schema([
    pa.field(f["name"], arrow_type(f["data_type"]), f["nullable"]) for f in ETF_FIELDS
])


def schema_for(group: str) -> pa.Schema:
    return ETF_SCHEMA if group.startswith("etf_") else SCHEMA


def fields_for(group: str) -> list[dict]:
    return ETF_FIELDS if group.startswith("etf_") else FIELDS
