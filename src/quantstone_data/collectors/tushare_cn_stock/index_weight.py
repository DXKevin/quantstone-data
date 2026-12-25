"""按正式 index_basic 股票指数名单逐指数采集历史权重，按指数断点续采。"""

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date
from hashlib import sha256
from uuid import uuid4

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from ...collection_protocol import CollectionCancelled, CollectionResult, DatasetArtifact
from ...collector_types import CollectorOperation, RateLimit, RetryPolicy
from ...execution import run_operation
from ...logging_config import log_event
from .page import request_page
from .stock_basic import CollectionError

DATASET_ID = "tushare.cn.index.index_weight"
BASIC_ID = "tushare.cn.index.index_basic"
SCHEMA = pa.schema(
    [
        pa.field(k, t, nullable=False)
        for k, t in [
            ("index_code", pa.string()),
            ("con_code", pa.string()),
            ("trade_date", pa.date32()),
            ("weight", pa.float64()),
        ]
    ]
)
PAGE = CollectorOperation(
    key="index_weight_page",
    name="指数权重分页",
    description="单指数日期区间",
    purpose="initial",
    parameters=(),
    datasets=(DATASET_ID,),
    function=request_page,
    rate_limit=RateLimit(200, 60, scope="index_weight"),
    retry=RetryPolicy(attempts=5, delay_seconds=5, max_delay_seconds=60),
)
MAX_OFFSET = 100000


def _cancel(ctx):
    if ctx.cancel_requested and ctx.cancel_requested():
        raise CollectionCancelled("指数权重采集已取消")


def _window(ctx, code, start, end):
    pages = []
    offset = 0
    seen = set()
    while offset <= MAX_OFFSET:
        _cancel(ctx)
        params = dict(
            index_code=code,
            start_date=start.strftime("%Y%m%d"),
            end_date=end.strftime("%Y%m%d"),
            limit=5000,
            offset=offset,
        )
        rows, more = run_operation(
            "tushare_cn_stock",
            PAGE,
            lambda params=params: request_page(ctx, "index_weight", params, SCHEMA.names),
            job_id=ctx.job_id,
        )
        if not rows:
            break
        for row in rows:
            day = date.fromisoformat(row["trade_date"])
            key = (day, row["con_code"])
            if row["index_code"] != code or not start <= day <= end or key in seen:
                raise CollectionError(f"{code} 返回错码、越界日期或重复主键 {key}")
            seen.add(key)
            row["trade_date"] = day
        pages.append(pa.Table.from_pylist(rows, schema=SCHEMA))
        offset += len(rows)
        if more is False and len(rows) < params["limit"]:
            break
    else:
        # 仅当跨页日期单调倒序时才能确定哪些日期完整。
        table = pa.concat_tables(pages)
        days = table["trade_date"].to_pylist()
        if any(a < b for a, b in zip(days, days[1:], strict=False)):
            raise CollectionError(f"{code} 超限区间日期未按倒序排列，无法安全续采")
        boundary = days[-1]
        if boundary == days[0]:
            raise CollectionError(f"{code} 单日数据超过分页上限")
        return table.filter(pc.greater(table["trade_date"], boundary)), boundary
    return (pa.concat_tables(pages) if pages else SCHEMA.empty_table()), None


def _save(table, path):
    tmp = path.with_suffix(f".{uuid4()}.tmp")
    pq.write_table(table, tmp, compression="zstd", write_page_checksum=True)
    tmp.replace(path)


def _history(ctx, code, start, end, parts=None):
    chunks = []
    while True:
        _cancel(ctx)
        path = parts / f"{end.isoformat()}.parquet" if parts else None
        if path and path.exists():
            table = pq.ParquetFile(path, page_checksum_verification=True).read()
            if (
                not table.num_rows
                or table.schema != SCHEMA
                or table["index_code"].unique().to_pylist() != [code]
                or pc.max(table["trade_date"]).as_py() > end
            ):
                raise CollectionError(f"{code} 断点文件异常")
            cursor = date.fromisoformat(table.schema.metadata[b"next_end"].decode())
            table = table.replace_schema_metadata(None)
            if not start <= cursor < pc.min(table["trade_date"]).as_py():
                raise CollectionError(f"{code} 断点日期异常")
        else:
            table, cursor = _window(ctx, code, start, end)
        if chunks and (not table.num_rows or pc.max(table["trade_date"]).as_py() != end):
            raise CollectionError(f"{code} 续查缺少边界日 {end}")
        if path and cursor is not None and not path.exists():
            parts.mkdir(parents=True, exist_ok=True)
            _save(table.replace_schema_metadata({b"next_end": cursor.isoformat().encode()}), path)
            log_event(
                "index_weight_checkpoint",
                index_code=code,
                rows=table.num_rows,
                next_end=cursor.isoformat(),
            )
        chunks.append(table)
        if cursor is None:
            return pa.concat_tables(chunks)
        end = cursor


def _fetch(ctx, folder, code, end):
    _cancel(ctx)
    path = folder / (sha256(code.encode()).hexdigest() + ".parquet")
    if not path.exists():
        parts = folder / "partial" / path.stem
        table = _history(ctx, code, date(1990, 1, 1), end, parts)
        _save(table, path)
    return path


STOCK_CATEGORIES = frozenset(
    {
        "综合指数",
        "规模指数",
        "行业指数",
        "主题指数",
        "风格指数",
        "策略指数",
    }
)


def stock_index_codes(basic):
    """按指数类别选择，不按指数名称或交易所猜测资产类型。"""
    table = pq.ParquetFile(basic).read(columns=["ts_code", "category"])
    codes = {
        code
        for code, category in zip(
            table["ts_code"].to_pylist(), table["category"].to_pylist(), strict=True
        )
        if category in STOCK_CATEGORIES
        # 申万三板做市的编制说明明确跟踪新三板做市股票。
        or (category == "其他指数" and code == "806001.SI")
    }
    if not codes:
        raise CollectionError("指数基本信息中未找到股票指数")
    return sorted(codes)


def prepare(ctx, basic, end, folder):
    codes = stock_index_codes(basic)
    folder.mkdir(parents=True, exist_ok=True)
    paths = {}
    failures = []
    with ThreadPoolExecutor(max_workers=6) as pool:
        tasks = {pool.submit(_fetch, ctx, folder, c, end): c for c in codes}
        for i, future in enumerate(as_completed(tasks), 1):
            code = tasks[future]
            try:
                paths[code] = future.result()
            except CollectionCancelled:
                for task in tasks:
                    task.cancel()
                raise
            except Exception as exc:
                failures.append(code)
                log_event("index_weight_failed", index_code=code, error_type=type(exc).__name__)
                if len(failures) == 1:
                    first = exc
            if i % 50 == 0 or i == len(tasks):
                log_event(
                    "index_weight_progress",
                    job_id=ctx.job_id,
                    completed=i,
                    total=len(tasks),
                    failed=len(failures),
                )
    if failures:
        raise CollectionError(f"{len(failures)} 个指数失败，首个 {failures[0]}: {first}") from first
    return paths


def collect(ctx, parameters, fields):
    basic = ctx.snapshot_paths.get(BASIC_ID)
    if not basic or not ctx.data_root:
        raise CollectionError("请先发布指数基本信息快照")
    if ctx.current_artifact_path:
        raise CollectionError("历史权重已发布，禁止首次采集覆盖")
    end = date.fromisoformat(parameters["end_date"]) if parameters.get("end_date") else date.today()
    if not date(1990, 1, 1) <= end <= date.today():
        raise CollectionError("权重截止日期超出可采集范围")
    paths = prepare(ctx, basic, end, ctx.data_root / "cache" / DATASET_ID / end.isoformat())
    target = ctx.staging_dir / "outputs" / "index_weight.parquet"
    target.parent.mkdir(parents=True, exist_ok=True)
    total = empty = 0
    with pq.ParquetWriter(target, SCHEMA, compression="zstd") as writer:
        for code, path in sorted(paths.items()):
            _cancel(ctx)
            table = pq.ParquetFile(path, page_checksum_verification=True).read()
            if not table.num_rows:
                empty += 1
                continue
            if (
                table["index_code"].unique().to_pylist() != [code]
                or pc.max(table["trade_date"]).as_py() > end
            ):
                raise CollectionError(f"{code} 缓存代码或日期异常")
            writer.write_table(
                table.sort_by([("trade_date", "ascending"), ("con_code", "ascending")])
            )
            total += table.num_rows
    if not total:
        raise CollectionError("全部指数权重为空")
    return CollectionResult(
        {DATASET_ID: [DatasetArtifact(DATASET_ID, target, {}, total)]},
        provenance=dict(
            api="index_weight",
            index_basic=basic.name,
            end_date=end.isoformat(),
            queried_indexes=len(paths),
            empty_indexes=empty,
        ),
    )
