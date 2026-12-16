from __future__ import annotations

import pyarrow as pa
import pyarrow.parquet as pq

from ...collection_protocol import CollectionContext, CollectionResult, DatasetArtifact
from ...field_types import arrow_type, normalize_value
from ...provider_http import post_json
from .stock_basic import CollectionError, load_api_url, raise_api_error

DATASET_ID = "tushare.cn.stock.namechange"


PAGE_SIZE = 10_000


def call_api(token: str, fields: list[str]) -> list[dict]:
    rows, seen = [], set()
    offset = 0
    while offset <= 100_000:
        body = post_json(
            "tushare",
            load_api_url(),
            {
                "api_name": "namechange",
                "token": token,
                "params": {"limit": PAGE_SIZE, "offset": offset},
                "fields": ",".join(fields),
            },
        )
        if body.get("code") != 0:
            raise_api_error(body, "TuShare namechange 接口调用失败")
        data = body.get("data")
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            raise CollectionError("namechange 返回的数据结构无效")
        returned_fields = data.get("fields") or []
        if len(returned_fields) != len(set(returned_fields)) or set(fields) - set(returned_fields):
            raise CollectionError("namechange 返回字段缺失或重复，拒绝发布")
        items = data["items"]
        if not items:
            return rows
        if any(len(item) != len(returned_fields) for item in items):
            raise CollectionError("namechange 返回行与字段数量不一致")
        page = [dict(zip(returned_fields, item, strict=True)) for item in items]
        for row in page:
            key = tuple(row.get(name) for name in ("ts_code", "start_date", "name"))
            if any(value in (None, "") for value in key) or key in seen:
                raise CollectionError("namechange 主键缺失或分页重复，拒绝发布不完整快照")
            seen.add(key)
        rows.extend(page)
        # 短页也继续确认空页，不能假设供应商总是遵守请求的 limit。
        offset += len(page)
    raise CollectionError("namechange 超过分页安全上限，拒绝发布不完整快照")


def collect(
    context: CollectionContext,
    field_contracts: list[dict],
) -> CollectionResult:
    source_fields = [item.get("source_name") or item["name"] for item in field_contracts]
    rows = call_api(context.token, source_fields)
    normalized = [
        {
            field["name"]: normalize_value(
                row.get(field.get("source_name") or field["name"]),
                field["data_type"],
            )
            for field in field_contracts
        }
        for row in rows
    ]
    normalized.sort(
        key=lambda row: (
            row.get("ts_code") or "",
            str(row.get("start_date") or ""),
            row.get("name") or "",
        )
    )
    schema = pa.schema(
        [
            pa.field(field["name"], arrow_type(field["data_type"]), field["nullable"])
            for field in field_contracts
        ]
    )
    table = pa.Table.from_pylist(normalized, schema=schema)
    target = context.staging_dir / "outputs" / "namechange.parquet"
    target.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(table, target, compression="zstd")
    return CollectionResult(
        outputs={DATASET_ID: [DatasetArtifact(DATASET_ID, target, {}, table.num_rows)]},
        provenance={"api": "namechange", "api_url": load_api_url(), "params": {}},
    )


def collect_initial(
    context: CollectionContext, _parameters: dict, field_contracts: list[dict]
) -> CollectionResult:
    return collect(context, field_contracts)


def collect_incremental(
    context: CollectionContext, _parameters: dict, field_contracts: list[dict]
) -> CollectionResult:
    return collect(context, field_contracts)
