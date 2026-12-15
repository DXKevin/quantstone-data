"""把中泰上海原始 L2 盘口压缩包转换为 QuantStone 日分区 Parquet。

本模块只负责一次性历史转换，不访问供应商 API，也不删除原始压缩包。
"""

from __future__ import annotations

import argparse
import csv
import subprocess
from collections.abc import Iterator
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from ..dataset_presets import _zhongtai_snapshot_fields
from ..field_types import arrow_type

_BATCH_SIZE = 5_000
_ETF_PREFIXES = (
    "510",
    "511",
    "512",
    "513",
    "515",
    "516",
    "517",
    "518",
    "520",
    "530",
    "551",
    "560",
    "561",
    "562",
    "563",
    "588",
    "589",
)
_STOCK_PREFIXES = ("600", "601", "603", "605", "688", "689")


@lru_cache(maxsize=1)
def _source_names() -> tuple[str, ...]:
    names = [
        "symbol",
        "snapshot_time",
        "pre_close_px",
        "open_px",
        "high_px",
        "low_px",
        "last_px",
        "total_volume_trade",
        "total_value_trade",
        "instrument_status",
    ]
    for side in ("bid", "offer"):
        names.extend(f"{side}_price_{level}" for level in range(1, 11))
        names.extend(f"{side}_order_qty_{level}" for level in range(1, 11))
        names.extend(f"{side}_num_orders_{level}" for level in range(1, 11))
        names.extend(f"{side}_order_{level}" for level in range(1, 51))
    names.extend(
        [
            "num_trades",
            "iopv",
            "total_bid_qty",
            "total_offer_qty",
            "weighted_avg_bid_px",
            "weighted_avg_offer_px",
            "total_bid_number",
            "total_offer_number",
            "bid_trade_max_duration",
            "offer_trade_max_duration",
            "num_bid_orders",
            "num_offer_orders",
            "withdraw_buy_number",
            "withdraw_buy_amount",
            "withdraw_buy_money",
            "withdraw_sell_number",
            "withdraw_sell_amount",
            "withdraw_sell_money",
            "etf_buy_number",
            "etf_buy_amount",
            "etf_buy_money",
            "etf_sell_number",
            "etf_sell_amount",
            "etf_sell_money",
            "avg_px",
            "close_px",
            "msg_seq_num",
            "sending_time",
            "war_lower_px",
            "trading_phase_code",
            "num_image_status",
        ]
    )
    return tuple(names)


@lru_cache(maxsize=1)
def _field_by_name() -> dict[str, dict]:
    return {item["name"]: item for item in _zhongtai_snapshot_fields()}


def _schema() -> pa.Schema:
    return pa.schema(
        [
            pa.field(item["name"], arrow_type(item["data_type"]), nullable=bool(item["nullable"]))
            for item in _zhongtai_snapshot_fields()
        ]
    )


def instrument_kind(symbol: str) -> str | None:
    """按沪市证券代码筛出股票和 ETF；债券、指数及其他基金不进入本数据集。"""
    code = symbol.strip().zfill(6)
    if code.startswith(_ETF_PREFIXES):
        return "etf"
    if code.startswith(_STOCK_PREFIXES):
        return "stock"
    return None


def _number(value: str, data_type: str):
    if value == "":
        return None
    return int(value) if data_type in {"int32", "int64"} else float(value)


def _read_7z(path: Path) -> Iterator[list[str]]:
    process = subprocess.Popen(
        ["7z", "x", "-so", str(path)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    )
    assert process.stdout is not None
    reader = csv.reader(process.stdout)
    next(reader, None)  # HEAD:v1/v2,生成时间
    yield from reader
    return_code = process.wait()
    if return_code:
        stderr = process.stderr.read() if process.stderr else ""
        raise RuntimeError(f"解压失败：{path}（{stderr.strip()}）")


def _empty_row(symbol: str, trade_date: date, source_kind: str, row_no: int) -> dict:
    row = {item["name"]: None for item in _zhongtai_snapshot_fields()}
    row.update(
        symbol=symbol,
        trade_date=trade_date,
        source_kind=source_kind,
        source_row_no=row_no,
    )
    return row


def _snapshot_row(values: list[str], trade_date: date, version: str, row_no: int) -> dict | None:
    if len(values) < 10:
        return None
    kind = instrument_kind(values[0])
    if kind is None:
        return None
    row = _empty_row(values[0], trade_date, "snapshot", row_no)
    row["source_version"] = version
    field_by_name = _field_by_name()
    for index, name in enumerate(_source_names()):
        if index >= len(values) or name in {"symbol", "snapshot_time"}:
            continue
        item = field_by_name[name]
        value = values[index]
        if item["data_type"] == "string":
            row[name] = value or None
        else:
            row[name] = _number(value, item["data_type"])
    row["snapshot_time"] = int(values[1])
    return row


def _auction_row(values: list[str], trade_date: date, row_no: int) -> dict | None:
    if len(values) < 6:
        return None
    kind = instrument_kind(values[0])
    if kind is None:
        return None
    row = _empty_row(values[0], trade_date, "auction", row_no)
    row["snapshot_time"] = int(values[1])
    row["instrument_status"] = "OCALL"
    row["auction_price"] = _number(values[2], "float64")
    row["auction_virtual_qty"] = _number(values[3], "int64")
    row["auction_leave_qty"] = _number(values[4], "int64")
    row["auction_side"] = values[5] or None
    return row


class _PartitionWriter:
    def __init__(self, path: Path, schema: pa.Schema):
        self.path = path
        self.schema = schema
        self.writer: pq.ParquetWriter | None = None
        self.rows = 0

    def write(self, rows: list[dict]) -> None:
        if not rows:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.writer is None:
            self.writer = pq.ParquetWriter(self.path, self.schema, compression="zstd")
        self.writer.write_table(pa.Table.from_pylist(rows, schema=self.schema))
        self.rows += len(rows)

    def close(self) -> None:
        if self.writer is not None:
            self.writer.close()


def convert_day(source_day: Path, output_root: Path) -> dict[str, int]:
    """转换一个 YYYYMMDD 目录，返回股票和 ETF 的输出行数。"""
    if not source_day.name.isdigit() or len(source_day.name) != 8:
        raise ValueError(f"日期目录格式错误：{source_day}")
    trade_date = datetime.strptime(source_day.name, "%Y%m%d").date()
    # 导入扫描器要求 source_root 下直接放 YYYYMMDD 日期目录。
    target = output_root / source_day.name
    schema = _schema()
    writers = {
        "stock": _PartitionWriter(target / "l2_depth_stock.parquet", schema),
        "etf": _PartitionWriter(target / "l2_depth_etf.parquet", schema),
    }
    counts = {"stock": 0, "etf": 0}
    row_numbers = {"stock": 0, "etf": 0}
    try:
        auction = next(iter(source_day.glob("Auction.7z.001")), None)
        if auction:
            batches = {"stock": [], "etf": []}
            for values in _read_7z(auction):
                kind = instrument_kind(values[0]) if values else None
                if kind is None:
                    continue
                row = _auction_row(values, trade_date, row_numbers[kind])
                row_numbers[kind] += 1
                if row:
                    batches[kind].append(row)
                    if len(batches[kind]) >= _BATCH_SIZE:
                        writers[kind].write(batches[kind])
                        counts[kind] += len(batches[kind])
                        batches[kind] = []
            for kind in batches:
                writers[kind].write(batches[kind])
                counts[kind] += len(batches[kind])
        snapshot = source_day / "Snapshot.7z.001"
        if snapshot.exists():
            batches = {"stock": [], "etf": []}
            process = subprocess.Popen(
                ["7z", "x", "-so", str(snapshot)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            assert process.stdout is not None
            reader = csv.reader(process.stdout)
            header = next(reader, [])
            version = header[0].split(":", 1)[1] if header and ":" in header[0] else "unknown"
            for values in reader:
                kind = instrument_kind(values[0]) if values else None
                if kind is None:
                    continue
                row = _snapshot_row(values, trade_date, version, row_numbers[kind])
                row_numbers[kind] += 1
                if row:
                    batches[kind].append(row)
                    if len(batches[kind]) >= _BATCH_SIZE:
                        writers[kind].write(batches[kind])
                        counts[kind] += len(batches[kind])
                        batches[kind] = []
            return_code = process.wait()
            if return_code:
                raise RuntimeError(f"解压失败：{snapshot}")
            for kind in batches:
                writers[kind].write(batches[kind])
                counts[kind] += len(batches[kind])
        if not any(counts.values()):
            raise RuntimeError(f"{source_day} 未找到股票或 ETF 盘口记录")
    finally:
        for writer in writers.values():
            writer.close()
    return counts


def _date_dirs(root: Path, start: date | None, end: date | None) -> Iterator[Path]:
    for year in sorted(root.iterdir()):
        if not year.is_dir() or not year.name.isdigit():
            continue
        for day in sorted(year.iterdir()):
            if not day.is_dir() or len(day.name) != 8 or not day.name.isdigit():
                continue
            current = datetime.strptime(day.name, "%Y%m%d").date()
            if (start is None or current >= start) and (end is None or current <= end):
                yield day


def main() -> None:
    parser = argparse.ArgumentParser(description="转换中泰上海 L2 盘口历史数据")
    parser.add_argument("--source-root", type=Path, required=True, help="SHJYS 根目录")
    parser.add_argument("--output-root", type=Path, required=True, help="QuantStone imports 根目录")
    parser.add_argument(
        "--start-date", type=lambda value: datetime.strptime(value, "%Y%m%d").date()
    )
    parser.add_argument("--end-date", type=lambda value: datetime.strptime(value, "%Y%m%d").date())
    args = parser.parse_args()
    for day in _date_dirs(args.source_root, args.start_date, args.end_date):
        counts = convert_day(day, args.output_root)
        print(f"{day.name}: stock={counts['stock']} etf={counts['etf']}")


if __name__ == "__main__":
    main()
