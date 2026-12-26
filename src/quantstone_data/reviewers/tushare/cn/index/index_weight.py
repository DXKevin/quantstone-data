"""历史快照按指数分组、组内日期和证券代码排序，逐行组审核。"""

import pyarrow.compute as pc
import pyarrow.parquet as pq

from .....reviewer_types import ReviewContext, ReviewerDefinition, ReviewReport


def review(context: ReviewContext) -> ReviewReport:
    file = pq.ParquetFile(context.artifact_path)
    errors = []
    warnings = []
    rows = file.metadata.num_rows
    if not rows:
        errors.append({"rule": "not_empty"})
    if file.schema_arrow.names != [f.name for f in context.schema.fields]:
        errors.append({"rule": "required_fields"})
    previous = None
    for i in range(file.num_row_groups):
        if errors:
            break
        table = file.read_row_group(i)
        if not table.num_rows or any(col.null_count for col in table.columns):
            errors.append({"rule": "non_null", "group": i})
            break
        codes = table["index_code"].unique().to_pylist()
        weights = table["weight"]
        if (
            len(codes) != 1
            or not codes[0].strip()
            or pc.any(pc.equal(pc.utf8_trim_whitespace(table["con_code"]), "")).as_py()
            or not pc.all(pc.is_finite(weights)).as_py()
            or pc.max(weights).as_py() > 100
        ):
            errors.append({"rule": "index_weight_values", "group": i})
            break
        if pc.min(weights).as_py() < 0:
            negative = table.filter(pc.less(weights, 0))
            details = negative.select(["trade_date", "con_code", "weight"]).to_pylist()
            for record in details:
                record["trade_date"] = record["trade_date"].isoformat()
            warnings.append(
                {
                    "rule": "negative_weight",
                    "message": "存在负权重，已保留来源原值",
                    "index_code": codes[0],
                    "count": negative.num_rows,
                    "details": details,
                }
            )
        keys = zip(table["trade_date"].to_pylist(), table["con_code"].to_pylist(), strict=True)
        for day, member in keys:
            key = (codes[0], day, member)
            if previous is not None and key <= previous:
                errors.append({"rule": "sorted_unique_primary_key", "group": i})
                break
            previous = key
    return ReviewReport(
        "tushare.cn.index.index_weight", not errors, rows, tuple(errors), tuple(warnings)
    )


REVIEWER = ReviewerDefinition(dataset_id="tushare.cn.index.index_weight", function=review)
