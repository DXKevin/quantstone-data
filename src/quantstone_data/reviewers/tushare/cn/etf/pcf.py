"""沪深 PCF 专用审核：不将现金差额、溢折价等业务数值统一限制为非负。"""

import math
from functools import partial

import pyarrow.parquet as pq

from .....field_types import arrow_type
from .....reviewer_types import ReviewContext, ReviewerDefinition, ReviewReport
from ....checks import (
    check_not_empty,
    check_partition_date,
    check_primary_key,
    check_required_fields,
)


def review(dataset_id: str, context: ReviewContext) -> ReviewReport:
    table = pq.ParquetFile(context.artifact_path).read()
    errors = [
        *check_required_fields(table, context.schema),
        *check_not_empty(table),
        *check_primary_key(table, context.schema),
        *check_partition_date(table, context.schema, context.expected_partition),
    ]
    for field in context.schema.fields:
        if field.name not in table.column_names:
            continue
        column = table[field.name]
        if column.type != arrow_type(field.data_type):
            errors.append({"rule": "field_type", "field": field.name})
            continue
        if not field.nullable and column.null_count:
            errors.append({"rule": "not_null", "field": field.name, "count": column.null_count})
        if field.data_type in {"float32", "float64"}:
            invalid = sum(
                value is not None and not math.isfinite(value) for value in column.to_pylist()
            )
            if invalid:
                errors.append({"rule": "finite_number", "field": field.name, "count": invalid})
        if field.name == "qty":
            invalid = sum(value is not None and value < 0 for value in column.to_pylist())
            if invalid:
                errors.append({"rule": "quantity_non_negative", "count": invalid})
    if "ts_code" in table.column_names:
        suffix = ".SH" if dataset_id.endswith(("sh_cons", "sh_detail")) else ".SZ"
        invalid = sum(
            not isinstance(code, str) or not code.endswith(suffix)
            for code in table["ts_code"].to_pylist()
        )
        if invalid:
            errors.append({"rule": "etf_market", "count": invalid})
    return ReviewReport(dataset_id, not errors, table.num_rows, tuple(errors))


REVIEWERS = tuple(
    ReviewerDefinition(
        dataset_id=f"tushare.cn.etf.{name}", function=partial(review, f"tushare.cn.etf.{name}")
    )
    for name in ("etf_sh_cons", "etf_sz_cons", "etf_bs_sh_detail", "etf_bs_sz_detail")
)
