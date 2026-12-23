from ...collector_types import CollectorDefinition, CollectorOperation, CollectorParameter
from .pipeline import collect_depth
from .schema import DATASET_IDS

COLLECTOR = CollectorDefinition(
    key="l2_depth_baidu",
    name="Wind 沪深股票盘口（百度网盘）",
    description="每日日包只解压行情CSV，联合输出沪深股票十档盘口，保留供应商原始值。",
    operations={
        f"wind_depth_{purpose}": CollectorOperation(
            key=f"wind_depth_{purpose}",
            name=f"Wind 股票盘口{label}",
            description="按交易日下载并审核沪深行情快照。",
            purpose=purpose,
            parameters=(
                CollectorParameter("start_date", "date", True, "开始日期"),
                CollectorParameter("end_date", "date", True, "结束日期"),
            )
            if purpose != "incremental"
            else (CollectorParameter("end_date", "date", False, "截止日期，默认当天"),),
            datasets=tuple(DATASET_IDS.values()),
            function=collect_depth,
        )
        for purpose, label in [
            ("initial", "首次采集"),
            ("incremental", "增量更新"),
            ("repair", "范围修复"),
        ]
    },
)
