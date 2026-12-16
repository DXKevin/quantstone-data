import json
from pathlib import Path
from types import SimpleNamespace

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from quantstone_data.converters.zhongtai_sz_history import ShenzhenBatch, SourceDay, inventory


def batch(tmp_path, api=None):
    root = tmp_path / 'raw'
    root.mkdir(exist_ok=True)
    return ShenzhenBatch(SimpleNamespace(
        source=root, sources=[root], duplicate_source='error', data_root=tmp_path / 'data',
        work_root=tmp_path / 'data/imports/history', api_url='http://test/api/v1',
        converter=tmp_path / 'converter', min_free_gib=1, poll_seconds=0.001, workers=2,
    ), api)


def test_inventory_layouts_duplicates_and_invalid_dates(tmp_path):
    a, b = tmp_path / 'a', tmp_path / 'b'
    for root, path in [(a, '2014/01/02'), (a, '2024/0102'), (a, '2025/20250102'),
                       (b, '2024/0102')]:
        (root / path).mkdir(parents=True)
    with pytest.raises(ValueError, match='重复'):
        inventory([a, b], '2014-01-01', '2026-01-01')
    days = inventory([b, a], '2014-01-01', '2026-01-01', 'first')
    assert [d.name for d in days] == ['20140102', '20240102', '20250102']
    assert days[1].path == b / '2024/0102'
    assert days[1].alternatives == (str(a / '2024/0102'),)
    (a / '2024/0230').mkdir()
    with pytest.raises(ValueError):
        inventory([a], '2014-01-01', '2026-01-01')


def test_converter_report_resume_skip_and_scanner(tmp_path, monkeypatch):
    obj = batch(tmp_path)
    day = SourceDay(obj.args.source / '2014/01/03', '20140103')
    done = obj.root / '201401/converted/20140103'
    done.mkdir(parents=True)
    schema = pa.schema([pa.field('record_no', pa.int64())]
                       + [pa.field(f'f{i}', pa.int64()) for i in range(101)])
    for kind in ('stock', 'etf'):
        pq.write_table(pa.Table.from_arrays([pa.array([1])] * 102, schema=schema),
                       done / f'l2_depth_{kind}.parquet')
    report = {'trade_date': day.name, 'schema_version': 3,
              'kinds': ['stock', 'etf'], 'output_rows': [1, 1]}
    (done / 'review.json').write_text(json.dumps(report))
    monkeypatch.setattr('subprocess.run', lambda *a, **k: pytest.fail('不应重复转换'))
    assert obj.converter_command(day, Path('/out')) == [
        str(obj.args.converter), str(day.path), day.name, '/out']
    obj.prepare_day(day, {'stock': {'2014-01-03'}, 'etf': set()})
    assert not done.exists()
    assert (obj.root / 'reports/20140103.json').is_file()
    assert (obj.root / '201401/retained/20140103/l2_depth_stock.parquet').is_file()
    assert (obj.root / '201401/etf/20140103/l2_depth_etf.parquet').is_file()
    assert obj.dataset_id('stock') == 'zhongtai.cn.stock.l2_depth.sz'
    assert obj.scanner_key == 'zhongtai_l2_sz'
    obj.prepare_day(day, {'stock': {'2014-01-03'}, 'etf': {'2014-01-03'}})


def test_old_report_rejected_and_resume_source_guard(tmp_path):
    obj = batch(tmp_path)
    done = obj.root / 'done'
    done.mkdir()
    (done / 'review.json').write_text(json.dumps({'trade_date': '20140103', 'schema_version': 2}))
    with pytest.raises(ValueError, match='版本'):
        obj.validate_completed(done, '20140103')
    obj.save('paused')
    obj.args.sources.append(tmp_path / 'other')
    with pytest.raises(ValueError, match='原始目录'):
        ShenzhenBatch(obj.args)


def test_cli_accepts_ten_workers_without_running(tmp_path):
    import subprocess
    import sys

    (tmp_path / 'raw/2014/01/02').mkdir(parents=True)
    result = subprocess.run([
        sys.executable, '-m', 'quantstone_data.converters.zhongtai_sz_history',
        '--source', str(tmp_path / 'raw'), '--data-root', str(tmp_path / 'data'),
        '--work-root', str(tmp_path / 'data/imports/history'),
        '--converter', str(tmp_path / 'converter'), '--workers', '10',
    ], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)['dates'] == 1
    assert not (tmp_path / 'data').exists()
