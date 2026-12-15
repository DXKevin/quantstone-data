"""Rust 与预置契约/旧转换器跨语言兼容测试，需先 cargo build --release。"""

import json
import shutil
import subprocess
from pathlib import Path

import pyarrow.parquet as pq
import pytest

from quantstone_data.converters.zhongtai_l2_sh import convert_day
from quantstone_data.dataset_presets import _zhongtai_snapshot_fields

ROOT = Path(__file__).resolve().parents[1]
CRATE = ROOT / "tools/zhongtai-l2-converter"
BIN = CRATE / "target/release/zhongtai-l2-converter"


def test_rust_schema_matches_contract():
    assert json.loads((CRATE / "schema.json").read_text()) == _zhongtai_snapshot_fields()


@pytest.mark.skipif(not BIN.exists() or not shutil.which("7z"), reason="需要 Rust 二进制与 7z")
@pytest.mark.parametrize("version,width", [("v1", 194), ("v2", 201)])
def test_rust_auction_snapshot_compatibility(tmp_path, version, width):
    source = tmp_path / "20240102"
    source.mkdir()
    rows = []
    for code in (
        "600001", "510500", "600000", "510300", "600001", "510300",
        "519888", "501001", "113001", "520900", "530000", "551000", "551900",
    ):
        row = ["0"] * width
        row[0:3] = [code, "20240102093000", "1.234"]
        row[9] = "TRADE"
        row[178:180] = ["18446744073709551615", "123"]
        if width == 201:
            row[199] = "T111"
        rows.append(",".join(row))
    for name, content in (
        ("Snapshot", f"HEAD:{version},test\n" + "\n".join(rows) + "\n"),
        (
            "Auction",
            "HEAD:v1,test\n600000,20240102091500,1.2,30,10,1\n510300,20240102091500,2.3,40,0,0\n",
        ),
    ):
        csv = source / f"{name}.csv"
        csv.write_text(content)
        subprocess.run(
            ["7z", "a", "-v1m", str(source / f"{name}.7z"), str(csv)],
            check=True,
            capture_output=True,
        )
    subprocess.run([str(BIN), str(source), str(tmp_path / "rust")], check=True)
    convert_day(source, tmp_path / "python")
    for kind in ("stock", "etf"):
        name = f"20240102/l2_depth_{kind}.parquet"
        table = pq.read_table(tmp_path / "rust" / name)
        assert table.num_rows == (4 if kind == "stock" else 8)
        original = pq.read_table(tmp_path / "python" / name)
        keys = [(key, "ascending") for key in ("symbol", "snapshot_time", "source_row_no")]
        assert table.equals(original.sort_by(keys))
        assert table.sort_by([("source_row_no", "ascending")]).equals(original)
        assert table["bid_trade_max_duration"].null_count == 1
        assert set(table["bid_trade_max_duration"].drop_null().to_pylist()) == {
            "18446744073709551615"
        }
    assert sorted(path.name for path in (tmp_path / "rust" / "20240102").iterdir()) == [
        "l2_depth_etf.parquet", "l2_depth_stock.parquet",
    ]
    rerun = subprocess.run([str(BIN), str(source), str(tmp_path / "rust")], capture_output=True)
    assert rerun.returncode != 0
    with (source / "Snapshot.7z.001").open("wb") as f:
        f.write(b"broken archive")
    failed = subprocess.run([str(BIN), str(source), str(tmp_path / "broken")], capture_output=True)
    assert failed.returncode != 0
    assert not (tmp_path / "broken" / "20240102").exists()
    assert not (tmp_path / "broken" / ".20240102.partial").exists()
