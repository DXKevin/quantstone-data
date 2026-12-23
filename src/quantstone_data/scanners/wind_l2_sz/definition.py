from ...collectors.wind_depth.schema import ALL_DATASET_IDS
from ...scanner_types import ScannerDefinition, ScannerOperation

WIND_L2_SZ = ScannerDefinition(
    key="l2_sz_baidu",
    name="Wind A股 L2（深市）",
    description="扫描已转换的深市逐笔委托/成交 Parquet，校验后按交易日导入。",
    operations=(
        ScannerOperation(
            key="import_order",
            name="导入逐笔委托",
            description="扫描 SZ/YYYYMMDD/l2_order.parquet 并导入逐笔委托数据集。",
            dataset_id="tb_xxlpd.cn.stock.l2_order.sz",
            filename="l2_order.parquet",
        ),
        ScannerOperation(
            key="import_trade",
            name="导入逐笔成交",
            description="扫描 SZ/YYYYMMDD/l2_trade.parquet 并导入逐笔成交数据集。",
            dataset_id="tb_xxlpd.cn.stock.l2_trade.sz",
            filename="l2_trade.parquet",
        ),
    ),
)

WIND_DEPTH = ScannerDefinition(
    key="wind_depth",
    name="Wind 沪深股票/ETF盘口",
    description="扫描独立转换的四类盘口成品，按原契约全行审核后导入。",
    operations=tuple(
        ScannerOperation(
            key=f"import_{group}", name=f"导入盘口 {group}",
            description="扫描 YYYYMMDD 目录中的盘口 Parquet。",
            dataset_id=dataset, filename=f"l2_depth_{group}.parquet",
        ) for group, dataset in ALL_DATASET_IDS.items()
    ),
)

SCANNERS = (WIND_L2_SZ, WIND_DEPTH)
