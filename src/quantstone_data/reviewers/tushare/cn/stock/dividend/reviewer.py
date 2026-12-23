from collections import defaultdict

import pyarrow.compute as pc
import pyarrow.parquet as pq

from ......collectors.tushare_cn_stock.dividend import CODE_PATTERN, DATASET_ID
from ......field_types import arrow_type
from ......reviewer_types import ReviewContext, ReviewReport
from .....checks import check_not_empty, check_primary_key, check_required_fields


def review(context: ReviewContext) -> ReviewReport:
    table = pq.ParquetFile(context.artifact_path).read()
    errors = [
        *check_required_fields(table, context.schema),
        *check_not_empty(table),
        *check_primary_key(table, context.schema),
    ]
    for field in context.schema.fields:
        if field.name not in table.column_names:
            continue
        column = table[field.name]
        if column.type != arrow_type(field.data_type):
            errors.append({"rule": "field_type", "field": field.name})
            continue
        if not field.nullable and column.null_count:
            errors.append({"rule": "not_null", "field": field.name})
        if field.data_type == "float64" and pc.any(pc.invert(pc.is_finite(column))).as_py():
            errors.append({"rule": "finite_number", "field": field.name})
    if not errors:
        sequences = defaultdict(list)
        for row in table.select(["ts_code", "source_row_no"]).to_pylist():
            if not CODE_PATTERN.fullmatch(row["ts_code"]):
                errors.append({"rule": "stock_code"})
                break
            sequences[row["ts_code"]].append(row["source_row_no"])
        if any(sorted(values) != list(range(1, len(values) + 1)) for values in sequences.values()):
            errors.append({"rule": "source_row_sequence"})
    # 阶段不硬编码枚举，空日期和来源业务数值不擅自补值或修正。
    return ReviewReport(DATASET_ID, not errors, table.num_rows, tuple(errors))
