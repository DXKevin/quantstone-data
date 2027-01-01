"""离线盘口对账：按交易日和证券代码读取 TuShare 日线成交量。"""

from datetime import date
from functools import lru_cache
from pathlib import Path

import pyarrow.compute as pc
import pyarrow.parquet as pq


@lru_cache(maxsize=1)
def _daily_table(path: Path, size: int, mtime_ns: int, inode: int):
    # 同一年度的交易日共用物理文件。文件替换或改写时避免复用旧表。
    return pq.ParquetFile(path).read(columns=["trade_date", "ts_code", "vol"])


def daily_volumes(path: Path, trade_date: date) -> dict[str, int]:
    """日线按手记录，返回当天各证券股数或份数，缺失不补零。"""
    stat = path.stat()
    table = _daily_table(path, stat.st_size, stat.st_mtime_ns, stat.st_ino)
    day = table.filter(pc.equal(table["trade_date"], trade_date))
    if not day.num_rows:
        raise ValueError(f"日线文件未包含目录指定交易日 {trade_date}")
    codes = day["ts_code"].to_pylist()
    if None in codes or len(set(codes)) != len(codes):
        raise ValueError(f"日线证券代码缺失或同日重复 {trade_date}")
    return {
        code: round(volume * 100)
        for code, volume in zip(codes, day["vol"].to_pylist(), strict=True)
        if volume is not None
    }
