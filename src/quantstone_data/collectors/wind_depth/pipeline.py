from __future__ import annotations

import csv
import json
import os
import shutil
import subprocess
from datetime import date
from pathlib import Path, PurePosixPath
from uuid import uuid4

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.csv as pacsv
import pyarrow.parquet as pq

from ...collection_protocol import (
    CollectionCancelled,
    CollectionContext,
    CollectionResult,
    DatasetArtifact,
)
from ..wind_l2_sz.baidu import ensure_archive
from ..wind_l2_sz.pipeline import _PIPELINE_LOCK
from .schema import DATASET_IDS, SCHEMA, SOURCE_FIELDS, SOURCE_NAMES, stock_market


def _check_cancel(context):
    if context.cancel_requested and context.cancel_requested():
        raise CollectionCancelled("Wind 盘口采集已取消")


def _read_stock(path: Path, expected: date, symbol: str) -> pa.Table:
    with path.open(encoding="gbk", newline="") as handle:
        header = next(csv.reader(handle), [])
    if header not in (SOURCE_NAMES, [*SOURCE_NAMES, ""]):
        raise ValueError(f"Wind 行情 CSV 字段不符合已确认格式：{path.name}")
    raw = pacsv.read_csv(
        path,
        read_options=pacsv.ReadOptions(encoding="gbk"),
        convert_options=pacsv.ConvertOptions(
            column_types=dict.fromkeys(header, pa.string()),
            strings_can_be_null=False,
        ),
    )
    if not raw.num_rows:
        raise ValueError(f"Wind 股票行情为空：{symbol}")
    if "" in header and pc.any(pc.not_equal(raw[""], "")).as_py():
        raise ValueError(f"Wind 行情无名尾列存在内容：{symbol}")
    arrays = []
    for field in SOURCE_FIELDS:
        value = raw[field["source_name"]]
        if field["nullable"]:
            value = pc.if_else(pc.equal(value, ""), None, value)
        if field["data_type"] == "date":
            value = pc.cast(pc.strptime(value, format="%Y%m%d", unit="s"), pa.date32())
        else:
            value = pc.cast(value, SCHEMA.field(field["name"]).type, safe=True)
        arrays.append(value)
    arrays.append(pa.array(range(1, raw.num_rows + 1), type=pa.int64()))
    table = pa.Table.from_arrays(arrays, schema=SCHEMA)
    if not pc.all(pc.equal(table["symbol"], symbol)).as_py():
        raise ValueError(f"Wind 行情证券代码与目录不一致：{symbol}")
    if not pc.all(pc.equal(table["exchange_code"], symbol[:6])).as_py():
        raise ValueError(f"Wind 行情交易所代码不一致：{symbol}")
    if not pc.all(pc.equal(table["trade_date"], pa.scalar(expected))).as_py():
        raise ValueError(f"Wind 行情日期与目标日期不一致：{symbol}")
    times = table["event_time"].to_pylist()
    if any(
        t is None or t < 0 or t // 10000000 > 23 or t // 100000 % 100 > 59 or t // 1000 % 100 > 59
        for t in times
    ):
        raise ValueError(f"Wind 行情时间不是有效 HHMMSSmmm：{symbol}")
    return table.sort_by([("event_time", "ascending"), ("source_row_no", "ascending")])


def convert_day(source: Path, targets: dict[str, Path], expected: date, *, context=None) -> dict:
    """每次只读一只证券，保留来源行号及所有同时间记录，按64K行写出。"""
    writers = {}
    pending = {market: [] for market in targets}
    pending_rows = dict.fromkeys(targets, 0)
    counts = {market: {"rows": 0, "symbols": 0} for market in targets}
    temporaries = {m: p.with_suffix(".parquet.tmp") for m, p in targets.items()}
    try:
        for market, p in temporaries.items():
            p.parent.mkdir(parents=True, exist_ok=True)
            writers[market] = pq.ParquetWriter(p, SCHEMA, compression="zstd")
        for directory in sorted(source.iterdir()):
            market = stock_market(directory.name)
            if not directory.is_dir() or market not in targets:
                continue
            if context:
                _check_cancel(context)
            table = _read_stock(directory / "行情.csv", expected, directory.name)
            pending[market].append(table)
            pending_rows[market] += table.num_rows
            counts[market]["rows"] += table.num_rows
            counts[market]["symbols"] += 1
            if pending_rows[market] >= 65536:
                writers[market].write_table(pa.concat_tables(pending[market]), row_group_size=65536)
                pending[market].clear()
                pending_rows[market] = 0
        for market in targets:
            if not counts[market]["rows"]:
                raise ValueError(f"Wind 行情没有 {market} 股票数据")
            if pending[market]:
                writers[market].write_table(pa.concat_tables(pending[market]), row_group_size=65536)
        for writer in writers.values():
            writer.close()
        writers.clear()
        for market, p in temporaries.items():
            os.replace(p, targets[market])
        return counts
    except BaseException:
        for writer in writers.values():
            writer.close()
        for p in temporaries.values():
            p.unlink(missing_ok=True)
        raise


def _quote_manifest(archive: Path, expected: date) -> list[str]:
    result = subprocess.run(["7z", "l", "-slt", str(archive)], capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError("Wind 日包目录读取失败")
    day = f"{expected:%Y%m%d}"
    stocks, quotes = set(), []
    for block in result.stdout.split("\n\n"):
        entry = dict(line.split(" = ", 1) for line in block.splitlines() if " = " in line)
        if "Attributes" not in entry or "Path" not in entry:
            continue
        path = PurePosixPath(entry["Path"])
        if path.is_absolute() or ".." in path.parts or path.parts[0] != day:
            raise ValueError("Wind 日包目录不属于目标日期")
        if len(path.parts) >= 2 and stock_market(path.parts[1]):
            stocks.add(path.parts[1])
            if len(path.parts) == 3 and path.name == "行情.csv":
                if int(entry.get("Size", "0")) <= 0:
                    raise ValueError("Wind 股票行情文件为空")
                quotes.append(path.as_posix())
    if not stocks or len(set(quotes)) != len(quotes):
        raise ValueError("Wind 日包没有股票行情或包含重复文件")
    if {PurePosixPath(p).parts[1] for p in quotes} != stocks:
        raise ValueError("Wind 日包部分股票缺少行情CSV，不能发布残缺分区")
    return sorted(quotes)


def extract_quotes(archive: Path, root: Path, expected: date) -> Path:
    """仅解压行情；成功目录由原子rename产生，失败保留临时现场。"""
    target = root / f"{expected:%Y%m%d}"
    manifest = _quote_manifest(archive, expected)
    marker = {"archive_bytes": archive.stat().st_size, "files": manifest}
    if target.is_dir() and (target / ".complete").is_file():
        if json.loads((target / ".complete").read_text()) != marker:
            raise RuntimeError("Wind 行情缓存与当前日包清单不一致")
        if not all((root / p).is_file() for p in manifest):
            raise RuntimeError("Wind 行情缓存缺少清单文件")
        return target
    if target.exists():
        raise RuntimeError("Wind 行情缓存缺少完成标记，请检查未完成的解压目录")
    temporary = root / f".{expected:%Y%m%d}-{uuid4().hex}.partial"
    temporary.mkdir(parents=True)
    result = subprocess.run(
        ["7z", "x", "-y", f"-o{temporary}", str(archive), "-r", "-i!行情.csv"],
        capture_output=True,
        text=True,
    )
    if result.returncode:
        raise RuntimeError(f"Wind 行情解压校验失败（退出码{result.returncode}），现场：{temporary}")
    day = temporary / f"{expected:%Y%m%d}"
    if not day.is_dir():
        raise RuntimeError("Wind 行情压缩包缺少目标日期目录")
    if not all((temporary / p).is_file() for p in manifest):
        raise RuntimeError("Wind 行情解压结果缺少清单文件")
    (day / ".complete").write_text(json.dumps(marker, ensure_ascii=False))
    os.replace(day, target)
    shutil.rmtree(temporary)
    return target


def collect_depth(context: CollectionContext, parameters: dict, _fields: list) -> CollectionResult:
    if context.data_root is None:
        raise RuntimeError("Wind 盘口采集缺少数据根目录")
    expected = date.fromisoformat(str(parameters["trade_date"]))
    root = context.data_root / "cache" / "wind_depth"
    archive = root / "archives" / f"{expected:%Y%m}" / f"{expected:%Y%m%d}.7z"
    targets = {m: context.staging_dir / f"l2_depth_{m}.parquet" for m in DATASET_IDS}
    with _PIPELINE_LOCK:
        _check_cancel(context)
        ensure_archive(expected, archive)
        _check_cancel(context)
        source = extract_quotes(archive, root / "extracted", expected)
        counts = convert_day(source, targets, expected, context=context)
        shutil.rmtree(source)
        archive.unlink(missing_ok=True)
    return CollectionResult(
        outputs={
            DATASET_IDS[m]: [
                DatasetArtifact(
                    DATASET_IDS[m], p, {"trade_date": expected.isoformat()}, counts[m]["rows"]
                )
            ]
            for m, p in targets.items()
        },
        provenance={"source": "wind_baidu_quotes", "archive": archive.name, "markets": counts},
    )
