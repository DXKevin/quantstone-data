"""TuShare 每日指标，按交易日拉取全市场截面。"""

from functools import partial

import pyarrow as pa
import pyarrow.parquet as pq

from ...collection_protocol import CollectionCancelled, CollectionResult, DatasetArtifact
from ...collector_types import CollectorOperation, RateLimit, RetryPolicy
from ...execution import run_operation
from ...field_types import arrow_type, normalize_value
from .page import request_page
from .stock_basic import CollectionError

DATASET_ID = "tushare.cn.stock.daily_basic"
LIMIT = 6000
PAGE = CollectorOperation(
    key="daily_basic_page",
    name="每日指标分页",
    description="全市场单日指标",
    purpose="incremental",
    parameters=(),
    datasets=(DATASET_ID,),
    function=request_page,
    rate_limit=RateLimit(200, 60, scope="daily_basic"),
    retry=RetryPolicy(attempts=5, delay_seconds=5, max_delay_seconds=60),
)


def collect(context, parameters, fields):
    day = parameters["trade_date"]
    names = [f.get("source_name") or f["name"] for f in fields]
    rows = []
    seen = set()
    pending = False
    while True:
        if context.cancel_requested and context.cancel_requested():
            raise CollectionCancelled("每日指标采集取消")
        params = {"trade_date": day.replace("-", ""), "limit": LIMIT, "offset": len(rows)}
        page, more = run_operation(
            "tushare_cn_stock",
            PAGE,
            partial(request_page, context, "daily_basic", params, names),
            job_id=context.job_id,
        )
        if not page:
            if not rows or pending:
                raise CollectionError(f"{day} 每日指标返回空截面或分页不完整")
            break
        for row in page:
            code = row["ts_code"]
            if not code or code in seen or row["trade_date"] != params["trade_date"]:
                raise CollectionError(f"{day} 每日指标证券代码缺失、重复或日期错误：{code}")
            seen.add(code)
            rows.append(
                {
                    f["name"]: normalize_value(row[name], f["data_type"])
                    for f, name in zip(fields, names, strict=True)
                }
            )
        pending = more is True
        if more is False and len(page) < LIMIT:
            break
    schema = pa.schema(
        [pa.field(f["name"], arrow_type(f["data_type"]), f["nullable"]) for f in fields]
    )
    table = pa.Table.from_pylist(rows, schema=schema)
    path = context.staging_dir / "outputs" / f"trade_date={day}.parquet"
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(table, path, compression="zstd")
    return CollectionResult(
        {DATASET_ID: [DatasetArtifact(DATASET_ID, path, {"trade_date": day}, len(rows))]},
        provenance={"api": "daily_basic", "trade_date": day},
    )
