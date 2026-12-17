"""TuShare 沪深 ETF PCF：按交易日分页，保留各接口独立字段。"""

from __future__ import annotations

import math
from decimal import Decimal
from functools import partial

import pyarrow as pa
import pyarrow.parquet as pq

from ...collection_protocol import CollectionContext, CollectionResult, DatasetArtifact
from ...collector_types import CollectorOperation, RateLimit, RetryPolicy
from ...execution import run_operation
from ...field_types import arrow_type, normalize_value
from ...logging_config import log_event
from ...provider_http import post_json
from ..tushare_cn_stock.stock_basic import CollectionError, load_api_url, raise_api_error

API_NAMES = ("etf_sh_cons", "etf_sz_cons", "etf_bs_sh_detail", "etf_bs_sz_detail")
PAGE_SIZES = {name: 3000 if name.endswith("_cons") else 5000 for name in API_NAMES}
MISSING_NUMBERS = {"", "-", "--", "N/A", "NULL", "None", "nan", "NaN"}


class PageRows(list):
    """兼容原有行列表，同时保留上游显式分页结束标志。"""

    def __init__(self, rows, has_more=None):
        super().__init__(rows)
        self.has_more = has_more if isinstance(has_more, bool) else None


def _request(api_name, token, params, fields):
    body = post_json(
        "tushare",
        load_api_url(),
        {
            "api_name": api_name,
            "token": token,
            "params": params,
            "fields": ",".join(fields),
        },
        # 单日篮子的小请求不应占用接口槽等待一分钟；外层保留限频与退避重试。
        timeout=15 if api_name.endswith("_cons") and params.get("trade_date") else 60,
    )
    if body.get("code") != 0:
        raise_api_error(body, f"TuShare {api_name} 接口调用失败")
    data = body.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        raise CollectionError(f"{api_name} 返回的数据结构无效")
    returned = data.get("fields") or []
    items = data["items"]
    if items and (len(returned) != len(set(returned)) or set(fields) - set(returned)):
        raise CollectionError(
            f"{api_name} 返回字段缺失或重复：{sorted(set(fields) - set(returned))}"
        )
    if any(len(row) != len(returned) for row in items):
        raise CollectionError(f"{api_name} 返回行与字段数量不一致")
    if not items and data.get("has_more") is True:
        raise CollectionError(f"{api_name} 返回空页但声明仍有下一页，拒绝发布不完整数据")
    return PageRows(
        [dict(zip(returned, row, strict=True)) for row in items], data.get("has_more")
    )


def _page_operation(api_name):
    # 限流按 HTTP 分页调用计数，首次/增量/修复共享同一个接口额度。
    return CollectorOperation(
        key=f"{api_name}_page",
        name=api_name,
        description="PCF 分页请求",
        purpose="incremental",
        parameters=(),
        datasets=(f"tushare.cn.etf.{api_name}",),
        function=_call_page,
        rate_limit=RateLimit(200, 60, scope=api_name),
        retry=RetryPolicy(attempts=5, delay_seconds=5, max_delay_seconds=60),
    )


def _normalize(value, data_type):
    if data_type != "string" and isinstance(value, str):
        value = value.strip()
        if value in MISSING_NUMBERS:
            return None
    if isinstance(value, float) and math.isnan(value):
        return None
    if data_type in {"int32", "int64"} and value is not None:
        number = Decimal(str(value))
        if not number.is_finite() or number != number.to_integral_value():
            raise ValueError(f"整数数量不能截断：{value}")
        return int(number)
    return normalize_value(value, data_type)


def _call_page(api_name, token, trade_date, offset, fields, ts_code=None):
    params = {"trade_date": trade_date, "offset": offset, "limit": PAGE_SIZES[api_name]}
    if ts_code is not None:
        params["ts_code"] = ts_code
    return _request(api_name, token, params, fields)


def _basket_codes(token, suffix):
    """直接向供应商获取全部状态 ETF，不依赖本地快照的新鲜程度。"""
    codes = set()
    operation = _page_operation("etf_basic")
    for status in ("L", "D", "P"):
        offset = 0
        seen = set()
        while True:
            page = run_operation(
                "tushare_cn_etf",
                operation,
                partial(
                    _request,
                    "etf_basic",
                    token,
                    {"list_status": status, "limit": 5000, "offset": offset},
                    ["ts_code"],
                ),
            )
            if not page:
                break
            keys = {row.get("ts_code") for row in page}
            if None in keys or keys.intersection(seen):
                raise CollectionError("ETF 基础清单代码缺失或分页重复，拒绝继续采集篮子")
            seen.update(keys)
            codes.update(code for code in keys if code.endswith(suffix))
            if getattr(page, "has_more", None) is False:
                break
            offset += len(page)
            if offset > 100000:
                raise CollectionError("ETF 基础清单超过分页上限")
    if not codes:
        raise CollectionError(f"ETF 基础清单没有 {suffix} 代码，拒绝发布空篮子")
    return sorted(codes)


def _fetch_pages(api_name, token, trade_date, source_fields, ts_code=None):
    rows, seen_pages = [], set()
    offset = 0
    operation = _page_operation(api_name)
    for _ in range(10000):
        page = run_operation(
            "tushare_cn_etf",
            operation,
            partial(
                _call_page,
                api_name,
                token,
                trade_date.replace("-", ""),
                offset,
                source_fields,
                ts_code,
            ),
        )
        if not page:
            return rows, len(seen_pages)
        if ts_code and any(row.get("ts_code") != ts_code for row in page):
            raise CollectionError(f"{api_name} 未按 ETF 代码过滤，拒绝发布不完整数据")
        keys = (
            ("trade_date", "ts_code", "con_code")
            if api_name.endswith("_cons")
            else ("trade_date", "ts_code", "ann_date")
        )
        signature = frozenset(tuple(str(row.get(key)) for key in keys) for row in page)
        if signature in seen_pages:
            raise CollectionError(f"{api_name} 分页未推进，offset={offset}，拒绝发布截断或重复数据")
        seen_pages.add(signature)
        rows.extend(page)
        if getattr(page, "has_more", None) is False:
            return rows, len(seen_pages)
        offset += len(page)
        if offset > 100000:
            raise CollectionError(f"{api_name} 单次查询超过官方分页上限，拒绝发布不完整数据")
    raise CollectionError(f"{api_name} 分页超过安全上限，拒绝发布不完整数据")


def collect(api_name: str, context: CollectionContext, parameters: dict, fields: list[dict]):
    dataset_id = f"tushare.cn.etf.{api_name}"
    trade_date = parameters["trade_date"]
    source_fields = [field.get("source_name") or field["name"] for field in fields]
    rows, pages = [], 0
    use_range = (
        api_name.endswith("_cons") and context.range_start is not None
        and context.range_end is not None and context.range_start < context.range_end
    )
    partition_field = context.partition_field
    disclosure = not api_name.endswith("_cons") and partition_field == "ann_date"
    if disclosure:
        from .pcf_disclosure import cached_day as disclosure_day

        rows, lookback = disclosure_day(api_name, context, trade_date, source_fields)
        codes, queried_etfs = [], None
    elif use_range:
        from .pcf_range import cached_day

        rows, queried_etfs = cached_day(api_name, context, trade_date, source_fields)
        codes = []
    else:
        codes = (
            _basket_codes(context.token, ".SH" if "sh" in api_name else ".SZ")
            if (api_name.endswith("_cons"))
            else [None]
        )
        for index, code in enumerate(codes):
            batch, count = _fetch_pages(api_name, context.token, trade_date, source_fields, code)
            rows.extend(batch)
            pages += count
            if index % 25 == 0 or index + 1 == len(codes):
                log_event(
                    "etf_pcf_progress",
                    run_id=context.run_id,
                    dataset_id=dataset_id,
                    completed=index + 1,
                    total=len(codes),
                    row_count=len(rows),
                )
        queried_etfs = len(codes) if api_name.endswith("_cons") else None
    normalized = [
        {
            field["name"]: _normalize(
                row.get(field.get("source_name") or field["name"]), field["data_type"]
            )
            for field in fields
        }
        for row in rows
    ]
    schema = pa.schema(
        [pa.field(f["name"], arrow_type(f["data_type"]), f["nullable"]) for f in fields]
    )
    table = pa.Table.from_pylist(normalized, schema=schema)
    target = context.staging_dir / "outputs" / f"{partition_field}={trade_date}.parquet"
    target.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(table, target, compression="zstd")
    return CollectionResult(
        outputs={
            dataset_id: [
                DatasetArtifact(dataset_id, target, {partition_field: trade_date}, table.num_rows)
            ]
        },
        provenance={
            "api": api_name,
            "api_url": load_api_url(),
            "partition_field": partition_field,
            "partition_date": trade_date,
            "source_lookback_days": lookback if disclosure else None,
            "pages": None if use_range or disclosure else pages,
            "queried_etfs": queried_etfs,
            "fetch_mode": ("trade_range_to_ann_date" if disclosure
                           else "code_date_range" if use_range else "daily"),
            "universe": "etf_basic L/D/P" if api_name.endswith("_cons") else None,
            "page_size": PAGE_SIZES[api_name],
        },
    )
