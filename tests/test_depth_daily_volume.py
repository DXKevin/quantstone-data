from datetime import date
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest


def test_depth_daily_volume_annual_and_delta(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    from depth_daily_volume import daily_volumes

    first, second = date(2024, 10, 9), date(2024, 10, 31)
    path = tmp_path / "annual.parquet"
    table = pa.table({
        "trade_date": [first, second, second, second],
        "ts_code": ["A", "A", "B", "C"],
        "vol": [12.34, 56.78, None, 0.0],
    })
    pq.write_table(table, path, row_group_size=2)
    assert daily_volumes(path, first) == {"A": 1234}
    assert daily_volumes(path, second) == {"A": 5678, "C": 0}
    with pytest.raises(ValueError, match="未包含"):
        daily_volumes(path, date(2024, 10, 10))
    delta = tmp_path / "delta.parquet"
    pq.write_table(table.slice(1), delta)
    assert daily_volumes(delta, second) == daily_volumes(path, second)
    pq.write_table(pa.concat_tables([table, table]), path)
    with pytest.raises(ValueError, match="同日重复"):
        daily_volumes(path, first)
