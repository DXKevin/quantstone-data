"""深市旧版离线转换：独立映射断言与完整外连接行为。"""
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pyarrow.parquet as pq
import pytest

ROOT = Path(__file__).resolve().parents[1]
BIN = ROOT / "tools/zhongtai-l2-converter/target/release/zhongtai-sz-depth-converter"
pytestmark = pytest.mark.skipif(
    not BIN.exists() or not shutil.which("7z") or not shutil.which("sort"),
    reason="需要Rust深市二进制、7z及GNU sort",
)
DAY = "20140102"


def base(code="000001", send="93001", generated="93000000"):
    return [DAY, send, code, generated, "10", "11", "12", "999999.999", "11.5",
            "2", "100", "1150", "0", "20", "21", "N", "200", "11.6", "300", "11.4"]


def depth(code="000001", send="93001", generated="93000000"):
    # 卖价原顺序十到一，卖量实际一到十；避免测试和实现共用索引表。
    return ([DAY, send, code, generated]
            + [str(20 - i) for i in range(10)] + [str(10 - i / 10) for i in range(10)]
            + [str(100 + i) for i in range(10)] + [str(200 + i) for i in range(10)]
            + ["2", "2", "90|110", "1", "1", "100"])


def pack(source, table, rows, suffix="", split=False):
    text = source / f"SZL2_{table}_{DAY}{suffix}.txt"
    text.write_text("\n".join("\t".join(r) for r in rows) + "\n")
    cmd = ["7z", "a", "-pcninfo"]
    if split:
        cmd.append("-v1m")
    subprocess.run(cmd + [str(text.with_suffix(".7z")), str(text)],
                   check=True, capture_output=True)


def run(source, output):
    return subprocess.run([str(BIN), str(source), DAY, str(output)],
                          capture_output=True, text=True)


def test_full_outer_mapping_sort_provenance_and_no_lookahead(tmp_path):
    source = tmp_path / "raw"
    source.mkdir()
    # 次序故意打乱，同生成时间不同发送时间必须保留两行；不使用未来盘口。
    pack(source, "SNAPSHOT", [base("159902"), base(send="93002"), base(),
                             base("000002", "93000", "0"), base("200001")], split=True)
    pack(source, "SNAPSHOTDW", [depth(), depth("159902"), depth("000003"),
                               depth("000002", "93003", "0")])
    output = tmp_path / "out"
    r = run(source, output)
    assert r.returncode == 0, r.stderr
    stock = pq.read_table(output / DAY / "l2_depth_stock.parquet")
    etf = pq.read_table(output / DAY / "l2_depth_etf.parquet")
    assert stock.num_columns == 101
    rows = stock.to_pylist()
    assert [x["symbol"] for x in rows] == ["000001", "000001", "000002", "000002", "000003"]
    assert [x["match_status"] for x in rows] == [
        "matched", "base_only", "base_only", "depth_only", "depth_only",
    ]
    matched = rows[0]
    assert matched["offer_price_1"] == 11
    assert matched["offer_price_10"] == 20
    assert matched["offer_qty_1"] == 100
    assert matched["offer_qty_10"] == 109
    assert matched["bid_price_1"] == 10
    assert matched["bid_price_10"] == 9.1
    assert matched["bid_qty_1"] == 200
    assert matched["bid_qty_10"] == 209
    assert matched["bid_order_queue_1"] == "90|110"
    assert matched["offer_order_queue_1"] == "100"
    assert matched["low_px"] == 999999.999
    assert matched["base_source_row_no"] == 3
    assert matched["depth_source_row_no"] == 1
    assert matched["base_source_file"].endswith(".7z.001")
    assert str(matched["send_time"]) == "2014-01-02 09:30:01"
    assert str(matched["generated_time"]) == "2014-01-02 09:30:00"
    assert rows[1]["offer_price_1"] is None
    assert rows[2]["generated_time"] is None and rows[3]["generated_time"] is None
    assert rows[2]["base_raw_generated_time"] == "0"
    assert rows[3]["last_px"] is None
    assert etf.num_rows == 1 and etf["match_status"].to_pylist() == ["matched"]
    report = json.loads((output / DAY / "review.json").read_text())
    assert report["counts"] == [[1, 2, 2], [1, 0, 0]]
    assert report["inputs"][0]["excluded"] == 1
    assert not (output / f".{DAY}.partial").exists()
    subprocess.run([sys.executable, str(ROOT / "scripts/verify_zhongtai_sz_depth.py"),
                    str(output / DAY), str(source), "--report", str(tmp_path / "audit.json")],
                   check=True, capture_output=True)
    assert run(source, output).returncode != 0


@pytest.mark.parametrize("problem", [
    "duplicate", "mixed_names", "missing_pm", "bad_time", "bad_width", "corrupt",
])
def test_unsafe_inputs_never_publish(tmp_path, problem):
    source = tmp_path / "raw"
    source.mkdir()
    b = base()
    if problem == "bad_time":
        b[3] = "236000000"
    if problem == "bad_width":
        b.pop()
    pack(source, "SNAPSHOT", [b, b] if problem == "duplicate" else [b])
    pack(source, "SNAPSHOTDW", [depth()])
    if problem in {"mixed_names", "missing_pm"}:
        pack(source, "SNAPSHOT", [base()], "_AM")
        if problem == "missing_pm":
            (source / f"SZL2_SNAPSHOT_{DAY}.7z").unlink()
    if problem == "corrupt":
        (source / f"SZL2_SNAPSHOTDW_{DAY}.7z").write_bytes(b"broken")
    output = tmp_path / "out"
    r = run(source, output)
    assert r.returncode != 0
    assert not (output / DAY).exists()
    if problem == "duplicate":
        assert "重复关联键" in r.stderr
        assert (output / f".{DAY}.partial/error.txt").exists()


def test_am_pm_merge_and_empty_queue_are_preserved(tmp_path):
    source = tmp_path / "raw"
    source.mkdir()
    for suffix, send in [("_AM", "93001"), ("_PM", "130001")]:
        pack(source, "SNAPSHOT", [base(send=send)], suffix)
        d = depth(send=send)
        d[-1] = ""
        pack(source, "SNAPSHOTDW", [d], suffix)
    output = tmp_path / "out"
    r = run(source, output)
    assert r.returncode == 0, r.stderr
    rows = pq.read_table(output / DAY / "l2_depth_stock.parquet").to_pylist()
    assert len(rows) == 2 and all(x["match_status"] == "matched" for x in rows)
    assert rows[0]["base_source_file"].endswith("_AM.7z")
    assert rows[1]["base_source_file"].endswith("_PM.7z")
    assert all(x["offer_order_queue_1"] == "" for x in rows)


def test_output_inside_source_is_rejected_without_writing(tmp_path):
    source = tmp_path / "raw"
    source.mkdir()
    target = source / "output"
    assert run(source, target).returncode != 0
    assert not target.exists()


def modern_row(day, side, width=39, code='000001', clock='093000123'):
    common = [day, day + clock, day + '093001456', day + '093001789',
              day + '170000001', '1011', code, '102', '010']
    if side == 'base':
        payload = ['10', '1', '2', '11', '12', '9', '11.5', '2', '100', '1150',
                   '20', '21', 'O0', '200.000000', '11.6', '300.000000', '11.4', '1.2', '1.3',
                   '0.1', '12.1', '9.9', '0.000000', '11.1', '0.1', '11', '0.25', '2',
                   '0.75', '3']
        return (common + payload)[:width]
    return common + [str(v) for i in range(10)
                     for v in (11 + i, 10 - i / 10, 100 + i, 200 + i)] + [
                         '2', '2', '90|110', '1', '1', '100']


def modern_pack(source, part, side, rows):
    table = 'hq_snap_spot' if side == 'base' else 'snap_level_spot'
    text = source / f'{part}_{table}.txt'
    text.write_text('\n'.join('\t'.join(r) for r in rows) + '\n')
    subprocess.run(['7z', 'a', '-pcninfo', str(text.with_suffix('.7z')), str(text)],
                   check=True, capture_output=True)


@pytest.mark.parametrize('day,width', [('20160509', 32), ('20240102', 35), ('20260105', 39)])
def test_modern_layouts_share_legacy_schema_and_preserve_all_fields(tmp_path, day, width):
    source = tmp_path / 'raw'
    source.mkdir()
    for part, clock in [('am', '091500123'), ('pm', '145900321')]:
        b = modern_row(day, 'base', width, clock=clock)
        d = modern_row(day, 'depth', clock=clock)
        # 官方PK不含发送时间；不同发送/入库时间各自保留，不拆成未匹配两行。
        d[2] = day + '093002456'
        d[4] = day + '170000002'
        modern_pack(source, part, 'base', [b, modern_row(day, 'base', width, '159902', clock)])
        modern_pack(source, part, 'depth',
                    [d, modern_row(day, 'depth', code='000003', clock=clock)])
    output = tmp_path / 'out'
    r = subprocess.run([str(BIN), str(source), day, str(output)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    table = pq.read_table(output / day / 'l2_depth_stock.parquet')
    assert len(table.schema) == 101
    rows = table.to_pylist()
    assert [x['symbol'] for x in rows] == ['000001', '000001', '000003', '000003']
    matched = rows[0]
    assert str(matched['generated_time']) == f'{day[:4]}-{day[4:6]}-{day[6:]} 09:15:00.123000'
    assert matched['source_format'] == 'sz_v5'
    assert matched['trading_phase_code'] == 'O0'
    assert matched['end_of_day_marker'] is None
    assert matched['base_raw_db_time'] != matched['depth_raw_db_time']
    assert matched['base_raw_send_time'] != matched['depth_raw_send_time']
    assert matched['offer_price_1'] == 11 and matched['offer_price_10'] == 20
    assert matched['offer_qty_1'] == 100 and matched['offer_qty_10'] == 109
    assert matched['bid_price_1'] == 10 and matched['bid_qty_10'] == 209
    assert matched['pre_nav'] == 1.2 and matched['total_long_position'] == 0
    assert matched['vwap'] == (11.1 if width >= 35 else None)
    assert matched['xwsize'] == (0.25 if width == 39 else None)
    assert matched['xxnum'] == (3 if width == 39 else None)
    assert rows[2]['match_status'] == 'depth_only' and rows[2]['pre_nav'] is None
    subprocess.run([sys.executable, str(ROOT / 'scripts/verify_zhongtai_sz_depth.py'),
                    str(output / day), str(source), '--report', str(tmp_path / 'audit.json')],
                   check=True, capture_output=True)


@pytest.mark.parametrize('problem', [
    'duplicate_orig', 'wrong_date', 'bad_width', 'metadata_conflict', 'fractional_quantity',
])
def test_modern_unsafe_join_or_layout_fails(tmp_path, problem):
    day = '20260105'
    source = tmp_path / 'raw'
    source.mkdir()
    for part, clock in [('am', '091500123'), ('pm', '145900321')]:
        b = modern_row(day, 'base', clock=clock)
        d = modern_row(day, 'depth', clock=clock)
        rows = [b]
        if problem == 'duplicate_orig':
            other = b.copy()
            other[2] = day + '093005000'
            rows.append(other)
        elif problem == 'wrong_date':
            b[1] = '20260106' + clock
        elif problem == 'bad_width':
            b.pop()
        elif problem == 'fractional_quantity':
            b[22] = '100.000001'
        else:
            d[5] = '9999'
        modern_pack(source, part, 'base', rows)
        modern_pack(source, part, 'depth', [d])
    output = tmp_path / 'out'
    r = subprocess.run([str(BIN), str(source), day, str(output)], capture_output=True, text=True)
    assert r.returncode != 0 and not (output / day).exists()
