from datetime import date

import pyarrow.compute as pc
import pyarrow.parquet as pq

from .....reviewer_types import ReviewContext, ReviewerDefinition, ReviewReport
from ....checks import (
    check_not_empty,
    check_partition_date,
    check_primary_key,
    check_required_fields,
)


def review(context: ReviewContext) -> ReviewReport:
    table = pq.ParquetFile(context.artifact_path).read()
    errors = [
        *check_required_fields(table, context.schema),
        *check_not_empty(table),
        *check_primary_key(table, context.schema),
        *check_partition_date(table, context.schema, context.expected_partition),
    ]
    # 盘后接口可能先返回价格和市值，再补充股息率等列。早期历史不强制覆盖。
    if context.expected_partition and context.expected_partition >= date(2015, 1, 1):
        for name in (
            "dv_ratio",
            "dv_ttm",
            "turnover_rate_f",
            "volume_ratio",
            "free_share",
            "total_mv",
            "circ_mv",
        ):
            if name in table.column_names and table[name].null_count == table.num_rows:
                errors.append({"rule": "empty_market_column", "field": name})
    for f in table.schema:
        values = table[f.name]
        if f.name == "limit_status":
            if pc.any(pc.or_(pc.less(values, 0), pc.greater(values, 6))).as_py():
                errors.append({"rule": "invalid_limit_status"})
        elif (
            f.name not in ("ts_code", "trade_date")
            and pc.any(pc.invert(pc.is_finite(values))).as_py()
        ):
            errors.append({"rule": "non_finite", "field": f.name})
    return ReviewReport("tushare.cn.stock.daily_basic", not errors, table.num_rows, tuple(errors))


REVIEWER = ReviewerDefinition(dataset_id="tushare.cn.stock.daily_basic", function=review)
