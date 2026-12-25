"""分红送股完整快照：逐股票全历史刷新，不用公告日期充当修订水位。"""

from __future__ import annotations

import json
import re
from functools import partial

import pyarrow as pa
import pyarrow.parquet as pq

from ...collection_protocol import (
    CollectionCancelled,
    CollectionContext,
    CollectionResult,
    DatasetArtifact,
)
from ...collector_types import CollectorOperation, RateLimit, RetryPolicy
from ...execution import run_operation
from ...field_types import arrow_type, normalize_value
from ...logging_config import log_event
from ...provider_http import post_json
from .page import request_page
from .stock_basic import CollectionError

DATASET_ID = "tushare.cn.stock.dividend"
SOURCE_FIELDS = (
    "ts_code",
    "end_date",
    "ann_date",
    "div_proc",
    "stk_div",
    "stk_bo_rate",
    "stk_co_rate",
    "cash_div",
    "cash_div_tax",
    "record_date",
    "ex_date",
    "pay_date",
    "div_listdate",
    "imp_ann_date",
    "base_date",
    "base_share",
)
CODE_PATTERN = re.compile(r"[A-Z]?\d{6}\.(SH|SZ|BJ)\Z")
MAX_PAGES = 100


def _check_cancel(context):
    if context.cancel_requested and context.cancel_requested():
        raise CollectionCancelled("分红采集已在请求边界取消，正式快照保持不变")


def _request(context, api, params, fields):
    _check_cancel(context)
    return request_page(context, api, params, fields, transport=post_json)


def _pages(context, api, params, fields):
    # 按每个 HTTP 请求限流和重试；外层不重新执行整个数千股票的快照。
    operation = CollectorOperation(
        key=f"{api}_snapshot_page",
        name=api,
        description="分红快照分页请求",
        purpose="incremental",
        parameters=(),
        datasets=(DATASET_ID,),
        function=_request,
        rate_limit=RateLimit(200, 60, scope=api),
        retry=RetryPolicy(attempts=5, delay_seconds=5, max_delay_seconds=60),
    )
    offset, rows, seen = 0, [], set()
    for _ in range(MAX_PAGES):
        _check_cancel(context)
        page, more = run_operation(
            "tushare_cn_stock",
            operation,
            partial(_request, context, api, {**params, "limit": 2000, "offset": offset}, fields),
            job_id=context.job_id,
        )
        signatures = {json.dumps(row, sort_keys=True, ensure_ascii=False) for row in page}
        if signatures & seen:
            raise CollectionError(f"{api} 分页重叠或未推进，拒绝不完整快照")
        # 同一页内的来源重复记录保留；跨页重叠不能当作可靠分页。
        seen.update(signatures)
        rows.extend(page)
        if not page or more is False:
            return rows
        offset += len(page)  # 没有明确 false 时，短页也继续确认空页。
    raise CollectionError(f"{api} 超过分页安全上限")


def _stock_codes(context):
    codes = set()
    for status in ("L", "D", "P"):
        rows = _pages(context, "stock_basic", {"list_status": status}, ["ts_code", "list_status"])
        current = [row["ts_code"] for row in rows]
        if status == "L" and not current:
            raise CollectionError("上市股票清单为空，拒绝刷新分红快照")
        if (
            any(not isinstance(code, str) or not CODE_PATTERN.fullmatch(code) for code in current)
            or len(current) != len(set(current))
            or any(row["list_status"] != status for row in rows)
            or codes.intersection(current)
        ):
            raise CollectionError("股票清单代码/状态无效或重复")
        codes.update(current)
    return codes


def collect(context: CollectionContext, _parameters: dict, fields: list[dict]) -> CollectionResult:
    codes = _stock_codes(context)
    previous_codes = set()
    if context.current_artifact_path:
        previous_codes = set(
            pq.read_table(context.current_artifact_path, columns=["ts_code"])["ts_code"].to_pylist()
        )
        # 退市/代码清单调整不能导致已收录的历史股票被静默丢弃。
        codes.update(previous_codes)
    rows, empty_codes = [], []
    for index, code in enumerate(sorted(codes), 1):
        batch = _pages(context, "dividend", {"ts_code": code}, SOURCE_FIELDS)
        if any(row["ts_code"] != code for row in batch):
            raise CollectionError(f"dividend 未按股票 {code} 筛选")
        if not batch:
            if code in previous_codes:
                raise CollectionError(f"{code} 已有分红历史却返回空结果，拒绝覆盖正式快照")
            empty_codes.append(code)
        for row_no, row in enumerate(batch, 1):
            row["source_row_no"] = row_no
            rows.append(
                {
                    field["name"]: normalize_value(
                        row[field.get("source_name") or field["name"]], field["data_type"]
                    )
                    for field in fields
                }
            )
        if index == 1 or index % 50 == 0 or index == len(codes):
            log_event(
                "dividend_snapshot_progress",
                job_id=context.job_id,
                completed_stocks=index,
                total_stocks=len(codes),
                rows=len(rows),
            )
    _check_cancel(context)
    if not rows:
        raise CollectionError("分红全市场结果为空，拒绝发布")
    schema = pa.schema(
        [pa.field(f["name"], arrow_type(f["data_type"]), f["nullable"]) for f in fields]
    )
    table = pa.Table.from_pylist(rows, schema=schema)
    target = context.staging_dir / "outputs" / "dividend.parquet"
    target.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(table, target, compression="zstd")
    return CollectionResult(
        outputs={DATASET_ID: [DatasetArtifact(DATASET_ID, target, {}, table.num_rows)]},
        provenance={
            "api": "dividend",
            "strategy": "full_history_by_stock",
            "stock_statuses": ["L", "D", "P"],
            "queried_stocks": len(codes),
            "empty_stocks": len(empty_codes),
            "previous_stocks": len(previous_codes),
            "source_fields": list(SOURCE_FIELDS),
        },
    )
