"""Wind 沪深股票盘口的全行审核，不依赖可缺失的Parquet统计信息。"""

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from ...collectors.wind_depth.schema import (
    ALL_DATASET_IDS,
    canonical_symbol,
    depth_group,
    fields_for,
    schema_for,
)
from ...collectors.wind_depth.volume import MODULUS
from ...reviewer_types import ReviewContext, ReviewerDefinition, ReviewReport


def review_depth(context: ReviewContext, market: str) -> ReviewReport:
    dataset_id = ALL_DATASET_IDS[market]
    expected_schema = schema_for(market)
    corrected = 0
    errors = []
    with pq.ParquetFile(context.artifact_path) as parquet:
        rows = parquet.metadata.num_rows
        if not parquet.schema_arrow.equals(expected_schema, check_metadata=False):
            errors.append({"rule": "schema", "message": "Wind 盘口物理Schema与契约不一致"})
        declared = [(f.name, f.data_type, f.nullable) for f in context.schema.fields]
        if declared != [(f["name"], f["data_type"], f["nullable"]) for f in fields_for(market)]:
            errors.append({"rule": "schema", "message": "Registry契约与审核器不一致"})
        if not rows:
            errors.append({"rule": "not_empty"})
        if errors:
            return ReviewReport(dataset_id, False, rows, tuple(errors))
        previous = None
        last_total = None
        symbol = None
        row_numbers = set()
        for batch in parquet.iter_batches(batch_size=65536):
            table = pa.Table.from_batches([batch])
            for field in expected_schema:
                if not field.nullable and table[field.name].null_count:
                    errors.append({"rule": "required_not_null", "field": field.name})
            if errors:
                break
            if (
                context.expected_partition is not None
                and not pc.all(
                    pc.equal(table["trade_date"], pa.scalar(context.expected_partition))
                ).as_py()
            ):
                errors.append({"rule": "partition_matches_trade_date"})
                break
            sources = (table["source_symbol"].to_pylist() if market.startswith("etf_")
                       else table["symbol"].to_pylist())
            for index, (code, exchange, time, row, source, total, delta) in enumerate(zip(
                table["symbol"].to_pylist(),
                table["exchange_code"].to_pylist(),
                table["event_time"].to_pylist(),
                table["source_row_no"].to_pylist(),
                sources,
                table["total_volume"].to_pylist(),
                table["volume"].to_pylist(),
                strict=True,
            )):
                if (depth_group(code) != market or exchange != code[:6]
                        or canonical_symbol(code, market) != code
                        or depth_group(source) != market
                        or canonical_symbol(source, market) != code):
                    errors.append({"rule": "stock_market", "symbol": code})
                    break
                corrected += source != code
                if (
                    time < 0
                    or time // 10000000 > 23
                    or time // 100000 % 100 > 59
                    or time // 1000 % 100 > 59
                ):
                    errors.append({"rule": "event_time", "symbol": code})
                    break
                key = (code, time, row)
                if previous is not None and key <= previous:
                    errors.append({"rule": "sorted_rows", "symbol": code})
                    break
                large_drop = (symbol == code and last_total is not None and total is not None
                              and last_total - total > MODULUS // 2)
                if large_drop or (delta is not None and delta < -(MODULUS // 2)):
                    if not (total == 0 and table["total_amount"][index].as_py() == 0
                            and table["num_trades"][index].as_py() == 0):
                        errors.append({"rule": "volume_wrap", "symbol": code})
                        break
                last_total = total
                if symbol != code:
                    if row_numbers and (
                        min(row_numbers) != 1 or max(row_numbers) != len(row_numbers)
                    ):
                        errors.append({"rule": "source_row_continuity", "symbol": symbol})
                        break
                    row_numbers.clear()
                    symbol = code
                if row < 1 or row in row_numbers:
                    errors.append({"rule": "primary_key_unique", "symbol": code})
                    break
                row_numbers.add(row)
                previous = key
            if errors:
                break
        if (
            not errors
            and row_numbers
            and (min(row_numbers) != 1 or max(row_numbers) != len(row_numbers))
        ):
            errors.append({"rule": "source_row_continuity", "symbol": symbol})
    warnings = (
        ({"rule": "source_market_suffix_corrected", "row_count": corrected},) if corrected else ()
    )
    return ReviewReport(dataset_id, not errors, rows, tuple(errors), warnings)


REVIEWERS = tuple(
    ReviewerDefinition(dataset_id, lambda context, market=market: review_depth(context, market))
    for market, dataset_id in ALL_DATASET_IDS.items()
)
