from ...collector_types import CollectorDefinition, CollectorOperation, CollectorParameter
from ..wind_l2_joint import DATASET_IDS
from .pipeline import collect_depth

COLLECTOR = CollectorDefinition(
    key="l2_depth_baidu",
    name="Wind L2 联合采集（旧盘口绑定兼容入口）",
    description="兼容已启用盘口契约；与主入口执行同一个六数据集联合任务。",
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
            datasets=DATASET_IDS,
            function=collect_depth,
        )
        for purpose, label in [
            ("initial", "首次采集"),
            ("incremental", "增量更新"),
            ("repair", "范围修复"),
        ]
    },
)
