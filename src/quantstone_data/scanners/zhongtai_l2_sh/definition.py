from ...scanner_types import ScannerDefinition, ScannerOperation

ZHONGTAI_L2_SH = ScannerDefinition(
    key="zhongtai_l2_sh",
    name="中泰 L2 盘口（沪市，历史）",
    description="扫描已转换的中泰上海盘口快照 Parquet，校验后按交易日导入股票和 ETF 数据集。",
    operations=(
        ScannerOperation(
            key="import_stock_depth",
            name="导入 A 股盘口",
            description="扫描 YYYYMMDD/l2_depth_stock.parquet 并导入中泰沪市 A 股盘口数据集。",
            dataset_id="zhongtai.cn.stock.l2_depth.sh",
            filename="l2_depth_stock.parquet",
        ),
        ScannerOperation(
            key="import_etf_depth",
            name="导入 ETF 盘口",
            description="扫描 YYYYMMDD/l2_depth_etf.parquet 并导入中泰沪市 ETF 盘口数据集。",
            dataset_id="zhongtai.cn.etf.l2_depth.sh",
            filename="l2_depth_etf.parquet",
        ),
    ),
)

SCANNERS = (ZHONGTAI_L2_SH,)
