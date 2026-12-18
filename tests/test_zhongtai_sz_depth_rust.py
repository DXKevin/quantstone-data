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


@pytest.fixture(params=['external', 'memory'], autouse=True)
def sort_mode(request, monkeypatch):
    original = subprocess.run

    def execute(command, *args, **kwargs):
        if (request.param == 'memory' and isinstance(command, list)
                and len(command) == 4 and str(command[0]) == str(BIN)):
            command = [*command, '--memory-mib', '64']
        return original(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, 'run', execute)
    return request.param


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
    assert stock.num_columns == 102
    rows = stock.to_pylist()
    assert stock["record_no"].to_pylist() == list(range(1, stock.num_rows + 1))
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
    assert review_output(output / DAY / "l2_depth_stock.parquet", "2014-01-02").passed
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
        b[1] = "236000"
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
    assert len(table.schema) == 102
    report = review_output(output / day / "l2_depth_stock.parquet", day)
    assert report.passed, report.errors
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
            other[9] = '999.000000'
            rows.append(other)
        elif problem == 'wrong_date':
            b[1] = '20260106' + clock
        elif problem == 'bad_width':
            b.pop()
        elif problem == 'fractional_quantity':
            b[22] = '100.000001'
        else:
            d[7] = '9999'
        modern_pack(source, part, 'base', rows)
        modern_pack(source, part, 'depth', [d])
    output = tmp_path / 'out'
    r = subprocess.run([str(BIN), str(source), day, str(output)], capture_output=True, text=True)
    assert r.returncode != 0 and not (output / day).exists()


def review_output(path, day, kind='stock'):
    from datetime import date

    from quantstone_data.dataset_presets import DATASET_PRESETS
    from quantstone_data.models import DatasetField, DatasetSchemaVersion
    from quantstone_data.reviewer_registry import review_dataset
    from quantstone_data.reviewer_types import ReviewContext

    dataset_id = f'zhongtai.cn.{kind}.l2_depth.sz'
    contract = next(p.contract for p in DATASET_PRESETS if p.contract.id == dataset_id)
    schema = DatasetSchemaVersion(version=1, primary_key=','.join(contract.primary_key),
                                  time_field=contract.time_field)
    schema.fields = [DatasetField(**f.model_dump(), position=i)
                     for i, f in enumerate(contract.fields)]
    return review_dataset(dataset_id, ReviewContext(path, schema, date.fromisoformat(day)))


@pytest.mark.parametrize('problem', ['none', 'duplicate', 'time', 'date', 'missing_side', 'kind'])
def test_formal_reviewer_rejects_bad_content_without_statistics(tmp_path, problem):
    import pyarrow as pa

    source = tmp_path / 'raw'
    source.mkdir()
    pack(source, 'SNAPSHOT', [base(), base('000002', generated='0')])
    pack(source, 'SNAPSHOTDW', [depth()])
    output = tmp_path / 'out'
    result = run(source, output)
    assert result.returncode == 0, result.stderr
    path = output / DAY / 'l2_depth_stock.parquet'
    table = pq.read_table(path)
    rows = table.to_pylist()
    if problem == 'duplicate':
        rows[1]['record_no'] = 1
    elif problem == 'time':
        rows[0]['generated_time'] = None
    elif problem == 'missing_side':
        rows[1]['bid_price_1'] = 99.0
    elif problem == 'kind':
        rows[0]['symbol'] = '159902'
    pq.write_table(pa.Table.from_pylist(rows, schema=table.schema), path, write_statistics=False)
    report = review_output(path, '2014-01-03' if problem == 'date' else '2014-01-02')
    assert report.passed == (problem == 'none'), report.errors


def test_formal_scan_move_publish_and_timestamp_query(tmp_path):
    import pyarrow as pa
    from fastapi.testclient import TestClient
    from test_directory_import import _wait_status

    from quantstone_data.main import create_app

    source = tmp_path / 'raw'
    source.mkdir()
    pack(source, 'SNAPSHOT', [base(), base('159902'), base('159902', generated='100461218')])
    pack(source, 'SNAPSHOTDW', [depth(), depth('159902'), depth('159902', generated='100461218')])
    data_root = tmp_path / 'data'
    output = data_root / 'imports'
    data_root.mkdir()
    result = run(source, output)
    assert result.returncode == 0, result.stderr
    app = create_app(f'sqlite:///{tmp_path / "test.db"}', data_root=data_root)
    with TestClient(app) as client:
        presets = {x['contract']['id']: x['contract']
                   for x in client.get('/api/v1/dataset-presets').json()}
        for dataset_id in ('tushare.cn.stock.trade_cal', 'zhongtai.cn.stock.l2_depth.sz',
                           'zhongtai.cn.etf.l2_depth.sz'):
            r = client.post('/api/v1/datasets', json=presets[dataset_id])
            assert r.status_code == 201, r.text
            r = client.post(f'/api/v1/datasets/{dataset_id}/activate')
            assert r.status_code == 200, r.text
        for kind in ('stock', 'etf'):
            dataset_id = f'zhongtai.cn.{kind}.l2_depth.sz'
            r = client.post('/api/v1/import-jobs', json={
                'dataset_id': dataset_id, 'scanner_key': 'zhongtai_l2_sz',
                'operation': f'import_{kind}_depth', 'purpose': 'initial',
                'source_root': str(output), 'transfer_mode': 'move',
            })
            assert r.status_code == 202, r.text
            job_id = r.json()['id']
            collection_id = r.json()['collection_job_id']
            ready = _wait_status(client, job_id, {'review_ready', 'failed'})
            assert ready['summary']['ready'] == 1, ready
            manifest = client.get(f'/api/v1/import-jobs/{job_id}/manifest').json()
            if kind == 'etf':
                assert manifest['files'][0]['warnings'][0]['count'] == 1
                from quantstone_data.review_reports import build_directory_import_review
                report = build_directory_import_review(dataset_id, manifest)
                assert report['runs'][0]['warnings'][0]['count'] == 1
                assert collection_id
            assert client.post(f'/api/v1/import-jobs/{job_id}/execute').status_code == 200
            done = _wait_status(client, job_id, {'succeeded', 'failed'})
            assert done['status'] == 'succeeded', done
            assert not (output / DAY / f'l2_depth_{kind}.parquet').exists()
            partitions = client.get(f'/api/v1/catalog/partitions?dataset_id={dataset_id}').json()
            assert len(partitions) == 1
            assert partitions[0]['row_count'] == (1 if kind == 'stock' else 2)
        assert pa.timestamp('us') == pq.ParquetFile(next(
            (data_root / 'datasets/zhongtai.cn.stock.l2_depth.sz').rglob('*.parquet')
        )).schema_arrow.field('generated_time').type


def test_verified_sample_upgrade_matches_new_converter(tmp_path):
    import importlib.util

    import pyarrow as pa

    spec = importlib.util.spec_from_file_location(
        'upgrade', ROOT / 'scripts/upgrade_zhongtai_sz_depth_sample.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    source = tmp_path / 'raw'
    source.mkdir()
    pack(source, 'SNAPSHOT', [base(), base('000002', generated='0')])
    pack(source, 'SNAPSHOTDW', [depth()])
    result = run(source, tmp_path / 'out')
    assert result.returncode == 0, result.stderr
    current = pq.read_table(tmp_path / 'out' / DAY / 'l2_depth_stock.parquet')
    old_schema = pa.schema([pa.field(f.name, pa.timestamp('ms') if pa.types.is_timestamp(f.type)
                                    else f.type, f.nullable) for f in current.schema][:101])
    old = current.drop(['record_no']).cast(old_schema)
    pq.write_table(old, tmp_path / 'old.parquet')
    assert module.upgrade(tmp_path / 'old.parquet', tmp_path / 'new.parquet') == 2
    assert current.equals(pq.read_table(tmp_path / 'new.parquet'))
    with pytest.raises(FileExistsError):
        module.upgrade(tmp_path / 'old.parquet', tmp_path / 'new.parquet')


def test_invalid_legacy_generated_times_preserve_rows_and_raw_join_keys(tmp_path):
    import pyarrow as pa

    source = tmp_path / 'raw'
    source.mkdir()
    values = ['100461218', '89404418', '4292870144']
    # 同代码/发送时间但不同非法生成时间不能因null合成一组；单侧缺失仍保留。
    pack(source, 'SNAPSHOT', [base(generated=v) for v in values]
         + [base('159001', generated=values[0])])
    pack(source, 'SNAPSHOTDW', [depth(generated=v) for v in values[:2]]
         + [depth('159001', generated=values[0]), depth('000002', generated=values[2])])
    output = tmp_path / 'out'
    result = run(source, output)
    assert result.returncode == 0, result.stderr
    path = output / DAY / 'l2_depth_stock.parquet'
    table = pq.read_table(path)
    rows = table.to_pylist()
    assert len(rows) == 4 and all(r['generated_time'] is None for r in rows)
    assert [r['match_status'] for r in rows].count('matched') == 2
    assert {r['base_raw_generated_time'] for r in rows[:3]} == set(values)
    assert rows[2]['match_status'] == 'base_only' and rows[2]['bid_price_1'] is None
    assert rows[3]['match_status'] == 'depth_only' and rows[3]['last_px'] is None
    report = review_output(path, DAY)
    assert report.passed and not report.errors
    assert report.warnings[0]['count'] == 4
    conversion = json.loads((output / DAY / 'review.json').read_text())
    assert conversion['inputs'][0]['invalid_generated_time'] == [3, 1]
    assert conversion['inputs'][1]['invalid_generated_time'] == [3, 1]
    subprocess.run([sys.executable, str(ROOT / 'scripts/verify_zhongtai_sz_depth.py'),
                    str(output / DAY), str(source), '--report', str(tmp_path / 'audit.json')],
                   check=True, capture_output=True)
    # 不允许把有效时间随意置空，也不允许给非法原值伪造标准时间。
    rows[0]['generated_time'] = rows[0]['send_time']
    pq.write_table(pa.Table.from_pylist(rows, schema=table.schema), path)
    assert not review_output(path, DAY).passed


@pytest.mark.parametrize('raw', ['-1', 'abc', '1.5', '12345678901'])
def test_legacy_nonnumeric_or_unknown_width_still_rejected(tmp_path, raw):
    source = tmp_path / 'raw'
    source.mkdir()
    pack(source, 'SNAPSHOT', [base(generated=raw)])
    pack(source, 'SNAPSHOTDW', [depth()])
    assert run(source, tmp_path / 'out').returncode != 0


def test_invalid_generated_key_duplicates_still_rejected(tmp_path):
    source = tmp_path / 'raw'
    source.mkdir()
    pack(source, 'SNAPSHOT', [base(generated='100461218')] * 2)
    pack(source, 'SNAPSHOTDW', [depth(generated='100461218')])
    result = run(source, tmp_path / 'out')
    assert result.returncode != 0 and '重复关联键' in result.stderr


def test_modern_cross_day_send_preserves_dates_and_warns(tmp_path):
    from datetime import datetime

    day = '20260105'
    source = tmp_path / 'raw'
    source.mkdir()
    for part, clock in [('am', '091500123'), ('pm', '145900321')]:
        b = modern_row(day, 'base', clock=clock)
        d = modern_row(day, 'depth', clock=clock)
        b[2] = '20260106000000000'  # 跨日午夜仍是有效时间。
        d[2] = '20260107093000001'
        modern_pack(source, part, 'base', [b])
        modern_pack(source, part, 'depth', [d])
    output = tmp_path / 'out'
    r = subprocess.run([str(BIN), str(source), day, str(output)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    path = output / day / 'l2_depth_stock.parquet'
    table = pq.read_table(path)
    rows = table.to_pylist()
    assert all(r['send_time'] == datetime(2026, 1, 6) for r in rows)
    assert all(r['depth_raw_send_time'] == '20260107093000001' for r in rows)
    assert all(r['match_status'] == 'matched' for r in rows)
    review = review_output(path, day)
    assert review.passed and review.warnings[0]['count'] == 2
    assert review.warnings[0]['rule'] == 'cross_day_send_time'
    subprocess.run([sys.executable, str(ROOT / 'scripts/verify_zhongtai_sz_depth.py'),
                    str(output / day), str(source), '--report', str(tmp_path / 'audit.json')],
                   check=True, capture_output=True)
    # 把跨日发送时间强改回交易日应被审核器拒绝。
    import pyarrow as pa
    rows[0]['send_time'] = datetime(2026, 1, 5)
    pq.write_table(pa.Table.from_pylist(rows, schema=table.schema), path)
    assert not review_output(path, day).passed


@pytest.mark.parametrize('send', ['20260230093000000', '20260106246000000',
                                   '20260106093000xxx', '0'])
def test_modern_invalid_send_still_rejected(tmp_path, send):
    day = '20260105'
    source = tmp_path / 'raw'
    source.mkdir()
    for part in ['am', 'pm']:
        b = modern_row(day, 'base')
        b[2] = send
        modern_pack(source, part, 'base', [b])
        modern_pack(source, part, 'depth', [modern_row(day, 'depth')])
    out = tmp_path / 'out'
    r = subprocess.run([str(BIN), str(source), day, str(out)], capture_output=True, text=True)
    assert r.returncode != 0 and not (out / day).exists()


def test_legacy_missing_empty_tail_is_restored_and_reported(tmp_path):
    source = tmp_path / 'raw'
    source.mkdir()
    pack(source, 'SNAPSHOT', [base(), base('000002')])
    d = depth()
    d[-3:] = ['0', '0', '']
    pack(source, 'SNAPSHOTDW', [d[:-1], depth('000002')])
    out = tmp_path / 'out'
    result = run(source, out)
    assert result.returncode == 0, result.stderr
    path = out / DAY / 'l2_depth_stock.parquet'
    rows = pq.read_table(path).to_pylist()
    assert len(rows) == 2 and rows[0]['offer_order_queue_1'] == ''
    assert rows[0]['bid_order_queue_1'] == '90|110'
    assert rows[0]['offer_num_orders_1'] == rows[0]['offer_shown_orders_1'] == 0
    assert review_output(path, DAY).passed
    report = json.loads((out / DAY / 'review.json').read_text())
    assert report['inputs'][1]['padded_empty_offer_queue'] == [1, 0]
    subprocess.run([sys.executable, str(ROOT / 'scripts/verify_zhongtai_sz_depth.py'),
                    str(out / DAY), str(source), '--report', str(tmp_path / 'audit.json')],
                   check=True, capture_output=True)


@pytest.mark.parametrize('tail', [['1', '0'], ['0', '1'], ['0']])
def test_other_missing_legacy_fields_still_rejected(tmp_path, tail):
    source = tmp_path / 'raw'
    source.mkdir()
    pack(source, 'SNAPSHOT', [base()])
    d = depth()[:47] + tail
    pack(source, 'SNAPSHOTDW', [d])
    out = tmp_path / 'out'
    assert run(source, out).returncode != 0
    assert not (out / DAY).exists()


def test_modern_dedup_keeps_first_numeric_row_and_audits(tmp_path):
    day = '20260105'
    source = tmp_path / 'raw'
    source.mkdir()
    for part, clock in [('am', '091500123'), ('pm', '145900321')]:
        b = modern_row(day, 'base', clock=clock)
        d = modern_row(day, 'depth', clock=clock)
        b[2] = day + '150000000'  # 排序不能选时间更早的后续副本。
        copies = [b.copy() for _ in range(12)]
        for i, row in enumerate(copies[1:], 1):
            row[2] = day + f'093000{i:03d}'
        modern_pack(source, part, 'base', copies)
        modern_pack(source, part, 'depth', [d, d])
    output = tmp_path / 'out'
    r = subprocess.run([str(BIN), str(source), day, str(output)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    report = json.loads((output / day / 'review.json').read_text())
    assert report['deduplicated_rows'] == [[22, 2], [0, 0]]
    assert len(report['deduplicated_sources']) == 24
    assert all(isinstance(x['kept_file'], str) and isinstance(x['dropped_file'], str)
               for x in report['deduplicated_sources'])
    rows = pq.read_table(output / day / 'l2_depth_stock.parquet').to_pylist()
    assert len(rows) == 2  # 不同生成时间的相同业务值保留。
    assert all(r['base_source_row_no'] == 1 and r['base_raw_send_time'] == day + '150000000'
               for r in rows)
    assert review_output(output / day / 'l2_depth_stock.parquet', day).passed
    subprocess.run([sys.executable, str(ROOT / 'scripts/verify_zhongtai_sz_depth.py'),
                    str(output / day), str(source),
                    '--report', str(tmp_path / 'verified.json')], check=True, capture_output=True)


@pytest.mark.parametrize('nonzero', [False, True])
def test_modern_empty_offer_tail_requires_zero_counts(tmp_path, nonzero):
    day = '20260105'
    source = tmp_path / 'raw'
    source.mkdir()
    for part in ['am', 'pm']:
        b = modern_row(day, 'base', clock='091500123' if part == 'am' else '145900321')
        d = modern_row(day, 'depth', clock='091500123' if part == 'am' else '145900321')
        d[-3:] = ['1' if nonzero else '0', '0', '']
        modern_pack(source, part, 'base', [b])
        modern_pack(source, part, 'depth', [d[:-1]])
    output = tmp_path / 'out'
    r = subprocess.run([str(BIN), str(source), day, str(output)], capture_output=True, text=True)
    assert (r.returncode != 0) == nonzero
    if not nonzero:
        report = json.loads((output / day / 'review.json').read_text())
        assert sum(x['padded_empty_offer_queue'][0] for x in report['inputs']) == 2
        table = pq.read_table(output / day / 'l2_depth_stock.parquet')
        assert table['offer_order_queue_1'].to_pylist() == ['', '']


@pytest.mark.parametrize('different', [False, True])
def test_duplicate_archive_requires_equal_decompressed_bytes(tmp_path, different):
    source = tmp_path / 'raw'
    source.mkdir()
    pack(source, 'SNAPSHOT', [base()], split=True)
    pack(source, 'SNAPSHOT', [base(send='93002') if different else base()])
    pack(source, 'SNAPSHOTDW', [depth()])
    result = run(source, tmp_path / 'out')
    assert (result.returncode != 0) == different
    if not different:
        report = json.loads((tmp_path / 'out' / DAY / 'review.json').read_text())
        assert len(report['verified_duplicate_archives']) == 1


def test_sort_buffer_changes_memory_only(tmp_path):
    source = tmp_path / 'raw'
    source.mkdir()
    pack(source, 'SNAPSHOT', [base('159902'), base()])
    pack(source, 'SNAPSHOTDW', [depth(), depth('159902')])
    for buffer in (1, 4096):
        output = tmp_path / str(buffer)
        result = subprocess.run([str(BIN), str(source), DAY, str(output), str(buffer)],
                                capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        report = json.loads((output / DAY / 'review.json').read_text())
        assert report['sort_buffer_mib'] == buffer
    for kind in ('stock', 'etf'):
        name = f'l2_depth_{kind}.parquet'
        assert (tmp_path / '1' / DAY / name).read_bytes() == (
            tmp_path / '4096' / DAY / name).read_bytes()
    for buffer in ('0', '-1', '65537', '4G'):
        output = tmp_path / ('bad' + buffer)
        result = subprocess.run([str(BIN), str(source), DAY, str(output), buffer],
                                capture_output=True, text=True)
        assert result.returncode != 0
        assert not output.exists()


def test_memory_budget_fails_without_intermediate_files(tmp_path):
    source = tmp_path / 'raw'
    source.mkdir()
    pack(source, 'SNAPSHOT', [base()])
    pack(source, 'SNAPSHOTDW', [depth()])
    output = tmp_path / 'out'
    result = subprocess.run([str(BIN), str(source), DAY, str(output), '--memory-mib', '1'],
                            capture_output=True, text=True)
    assert result.returncode != 0
    assert '预算不足' in result.stderr
    assert not (output / DAY).exists()
    partial = output / f'.{DAY}.partial'
    assert sorted(p.name for p in partial.iterdir()) == ['error.txt']


def test_memory_and_disk_outputs_identical(tmp_path):
    source = tmp_path / 'raw'
    source.mkdir()
    pack(source, 'SNAPSHOT', [base('159902'), base(send='93002'), base()])
    pack(source, 'SNAPSHOTDW', [depth(), depth('159902'), depth('000003')])
    reports = []
    for name, options in [('external', ['256']), ('memory', ['--memory-mib', '64'])]:
        output = tmp_path / name
        result = subprocess.run([str(BIN), str(source), DAY, str(output), *options],
                                capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        report = json.loads((output / DAY / 'review.json').read_text())
        assert report['sort_mode'] == name
        reports.append(report)
        assert sorted(p.name for p in (output / DAY).iterdir()) == [
            'l2_depth_etf.parquet', 'l2_depth_stock.parquet', 'review.json']
    for key in ['counts', 'output_rows', 'inputs', 'deduplicated_sources', 'sort_keys']:
        assert reports[0][key] == reports[1][key]
    for kind in ('stock', 'etf'):
        filename = f'l2_depth_{kind}.parquet'
        assert (tmp_path / 'external' / DAY / filename).read_bytes() == (
            tmp_path / 'memory' / DAY / filename).read_bytes()


def test_independent_channels_preserved_without_changing_join(tmp_path):
    day = '20170707'
    source = tmp_path / 'raw'
    source.mkdir()
    for part, clock in [('am', '091500000'), ('pm', '145900000')]:
        b = modern_row(day, 'base', 35, clock=clock)
        d = modern_row(day, 'depth', clock=clock)
        d[5] = '1014'
        modern_pack(source, part, 'base', [b])
        modern_pack(source, part, 'depth', [d])
    output = tmp_path / 'out'
    r = subprocess.run([str(BIN), str(source), day, str(output)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    path = output / day / 'l2_depth_stock.parquet'
    rows = pq.read_table(path).to_pylist()
    assert len(rows) == 2
    assert all(x['match_status'] == 'matched' and x['base_channel_no'] == '1011'
               and x['depth_channel_no'] == '1014' for x in rows)
    report = json.loads((output / day / 'review.json').read_text())
    assert report['channel_mismatch_rows'] == [2, 0]
    reviewed = review_output(path, day)
    assert reviewed.passed, reviewed.errors
    assert next(x for x in reviewed.warnings if x['rule'] == 'channel_mismatch')['count'] == 2


def test_20161031_quantity_truncation_is_scoped_and_counted(tmp_path):
    day = '20161031'
    source = tmp_path / 'raw'
    source.mkdir()
    for part, clock in [('am', '092500000'), ('pm', '130000000')]:
        b = modern_row(day, 'base', 32, clock=clock)
        b[22], b[24] = ('1.23338073E7', '496165.1') if part == 'am' else ('100.000000', '200')
        modern_pack(source, part, 'base', [b])
        modern_pack(source, part, 'depth', [modern_row(day, 'depth', clock=clock)])
    output = tmp_path / 'out'
    r = subprocess.run([str(BIN), str(source), day, str(output)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    path = output / day / 'l2_depth_stock.parquet'
    rows = pq.read_table(path).to_pylist()
    assert [r['total_offer_qty'] for r in rows] == [12333807, 100]
    assert [r['total_bid_qty'] for r in rows] == [496165, 200]
    report = json.loads((output / day / 'review.json').read_text())
    assert report['quantity_truncation']['counts'] == [[1, 1], [0, 0]]
    assert review_output(path, day).passed


def test_302_stock_is_retained_and_excluded_prefixes_are_audited(tmp_path):
    day = '20260323'
    source = tmp_path / 'raw'
    source.mkdir()
    for part, clock in [('am', '091500000'), ('pm', '145900000')]:
        for side in ['base', 'depth']:
            rows = [modern_row(day, side, 39, code, clock) if side == 'base'
                    else modern_row(day, side, code=code, clock=clock)
                    for code in ['302132', '000001', '159902', '200001', '399006']]
            modern_pack(source, part, side, rows)
    output = tmp_path / 'out'
    result = subprocess.run([str(BIN), str(source), day, str(output)],
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    stock = pq.read_table(output / day / 'l2_depth_stock.parquet').to_pylist()
    assert [x['symbol'] for x in stock] == ['000001', '000001', '302132', '302132']
    assert review_output(output / day / 'l2_depth_stock.parquet', day).passed
    report = json.loads((output / day / 'review.json').read_text())
    assert all(x['prefix_counts']['302'] == 1 and x['prefix_counts']['399'] == 1
               for x in report['inputs'])
