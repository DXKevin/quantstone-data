import json
from datetime import date

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from test_wind_depth import write_csv

from quantstone_data.collectors.wind_depth.schema import ALL_DATASET_IDS, fields_for
from quantstone_data.converters import wind_depth_history as h
from quantstone_data.scanner_registry import get_scanner_operation

DAY = '2026-03-24'


def plan_for(tmp_path, groups=None):
    root = tmp_path / 'imports' / 'batch'
    root.mkdir(parents=True)
    return root, {'dates': {DAY: groups or list(ALL_DATASET_IDS)},
                  'scratch_root': str(tmp_path / 'scratch')}


def mock_source(monkeypatch, tmp_path):
    source = tmp_path / 'csv'
    for code in ['000001.SZ', '600000.SH', '159919.SZ', '510300.SZ']:
        write_csv(source, code)
    def archive(_day, target):
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b'archive')
    monkeypatch.setattr(h, 'ensure_archive', archive)
    monkeypatch.setattr(h, 'extract_quotes', lambda *a, **kw: source)
    return source


def test_convert_only_missing_depth_and_resume_without_api(tmp_path, monkeypatch):
    root, plan = plan_for(tmp_path, ['etf_sz', 'etf_sh'])
    mock_source(monkeypatch, tmp_path)
    monkeypatch.setattr(h.API, 'call', lambda *a, **kw: pytest.fail('转换不应访问Web'))
    h.convert_all(root, plan, 0, 0)
    assert json.loads((root / 'state.json').read_text())['status'] == 'converted_waiting_review'
    assert h.verify_receipt(root, plan, DAY)
    assert len(list(root.rglob('*.parquet'))) == 2
    monkeypatch.setattr(h, 'ensure_archive', lambda *a: pytest.fail('已完成不重下载'))
    h.convert_all(root, plan, 0, 0)
    path = h.output_path(root, 'etf_sh', DAY)
    assert pq.read_table(path)['symbol'].to_pylist() == ['510300.SH']
    assert pq.read_table(path)['source_symbol'].to_pylist() == ['510300.SZ']
    path.write_bytes(b'corrupt')
    with pytest.raises(ValueError, match='大小变化'):
        h.verify_receipt(root, plan, DAY)


def test_stop_and_space_never_convert(tmp_path, monkeypatch):
    root, plan = plan_for(tmp_path)
    monkeypatch.setattr(h, 'convert_one', lambda *a: pytest.fail('不应转换'))
    (root / 'STOP').touch()
    h.convert_all(root, plan, 0, 0)
    assert json.loads((root / 'state.json').read_text())['status'] == 'paused'
    (root / 'STOP').unlink()
    h.convert_all(root, plan, 10**9, 0)
    assert json.loads((root / 'state.json').read_text())['status'] == 'space_required'


def test_failure_preserves_cache_and_does_not_mark_completed(tmp_path, monkeypatch):
    root, plan = plan_for(tmp_path)
    source = mock_source(monkeypatch, tmp_path)
    def fail(*args, **kwargs):
        raise ValueError('private upstream payload must not appear in state')
    monkeypatch.setattr(h, 'convert_day', fail)
    h.convert_all(root, plan, 0, 0)
    state = (root / 'state.json').read_text()
    assert 'private' not in state
    assert json.loads(state)['failures'] == {
        DAY: {'stage': 'converting', 'error_type': 'ValueError'}
    }
    assert source.exists()
    assert not h.verify_receipt(root, plan, DAY)


def test_prepare_uses_calendar_and_per_output_catalog(tmp_path):
    root, _ = plan_for(tmp_path)
    calendar = tmp_path / 'calendar.parquet'
    pq.write_table(pa.Table.from_pylist([
        {'exchange': 'SSE', 'cal_date': date(2026, 3, 24), 'is_open': 1},
        {'exchange': 'SSE', 'cal_date': date(2026, 3, 25), 'is_open': 0},
    ]), calendar)
    entry = {'file_path': calendar.name, 'size_bytes': calendar.stat().st_size,
             'partition_key': DAY}
    class Fake:
        base = 'http://test'
        def call(self, path):
            if 'trade_cal' in path:
                return [entry]
            if path.startswith('/datasets/'):
                group = next(g for g, d in ALL_DATASET_IDS.items() if path.endswith(d))
                return {'status': 'active', 'schema': {'fields': fields_for(group)}}
            return [entry] if path.endswith(ALL_DATASET_IDS['sz']) else []
    p = h.prepare(root, tmp_path, tmp_path / 'scratch', date(2026, 3, 24),
                  date(2026, 3, 25), Fake())
    assert p['dates'] == {DAY: ['sh', 'etf_sz', 'etf_sh']}
    with pytest.raises(ValueError, match='计划已经存在'):
        h.prepare(root, tmp_path, tmp_path / 'scratch', date(2026, 3, 24),
                  date(2026, 3, 25), Fake())


def test_no_import_until_all_dates_converted(tmp_path, monkeypatch):
    root, plan = plan_for(tmp_path)
    monkeypatch.setattr(h, 'check_contract', lambda *a: None)
    class Fake:
        def call(self, path, payload=None):
            assert payload is None, '缺少完整成品时不应创建任务'
            return []
    with pytest.raises(ValueError, match='尚未完成全部转换'):
        h.import_all(root, plan, Fake())


def test_scanners_only_depth():
    for group, dataset in ALL_DATASET_IDS.items():
        op = get_scanner_operation('wind_depth', f'import_{group}')
        assert op.dataset_id == dataset
        assert op.filename == f'l2_depth_{group}.parquet'


@pytest.mark.parametrize('mode', ['move', 'copy', 'replace'])
def test_directory_import_four_depth_outputs(tmp_path, monkeypatch, mode):
    import os

    from quantstone_data import directory_import

    reviews = []
    original = directory_import._review_import

    def track(*args):
        reviews.append(args[1])
        return original(*args)

    monkeypatch.setattr(directory_import, '_review_import', track)
    from fastapi.testclient import TestClient
    from test_directory_import import _wait_status

    from quantstone_data.main import create_app
    data = tmp_path / 'data'
    source = tmp_path / 'source'
    for code in ['000001.SZ', '600000.SH', '159919.SZ', '510300.SZ']:
        write_csv(source, code)
    targets = {g: h.output_path(data / 'imports', g, DAY) for g in ALL_DATASET_IDS}
    h.convert_day(source, targets, date.fromisoformat(DAY))
    app = create_app(f'sqlite:///{tmp_path / "db.sqlite"}', data_root=data)
    with TestClient(app) as client:
        presets = {p['contract']['id']: p['contract']
                   for p in client.get('/api/v1/dataset-presets').json()}
        cal = 'tushare.cn.stock.trade_cal'
        assert client.post('/api/v1/datasets', json=presets[cal]).status_code == 201
        assert client.post(f'/api/v1/datasets/{cal}/activate').status_code == 200
        for group, dataset in ALL_DATASET_IDS.items():
            assert client.post('/api/v1/datasets', json=presets[dataset]).status_code == 201
            # 目录导入只要求契约；无需网络初始化交易日历。
            assert client.post(f'/api/v1/datasets/{dataset}/activate').status_code == 200
            r = client.post('/api/v1/import-jobs', json={
                'dataset_id': dataset, 'scanner_key': 'wind_depth',
                'operation': f'import_{group}', 'purpose': 'repair',
                'source_root': str(data / 'imports' / 'outputs' / group),
                'transfer_mode': 'copy' if mode == 'copy' else 'move',
            })
            assert r.status_code == 202, r.text
            job = r.json()['id']
            _wait_status(client, job, {'review_ready'})
            if mode == 'replace':
                target = targets[group]
                st = target.stat()
                tmp = target.with_suffix('.replacement')
                tmp.write_bytes(target.read_bytes())
                os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))
                tmp.replace(target)
                assert client.post(f'/api/v1/import-jobs/{job}/execute').status_code == 200
                _wait_status(client, job, {'failed'})
                assert target.exists()
                continue
            assert client.post(f'/api/v1/import-jobs/{job}/execute').status_code == 200
            _wait_status(client, job, {'succeeded'})
            assert targets[group].exists() == (mode == 'copy')
            assert reviews.count(dataset) == (2 if mode == 'copy' else 1)
            entries = client.get('/api/v1/catalog/partitions',
                                 params={'dataset_id': dataset}).json()
            assert len(entries) == 1 and entries[0]['row_count'] == 1


def test_all_reviews_finish_before_any_publish(tmp_path, monkeypatch):
    root, plan = plan_for(tmp_path)
    plan.update(start=DAY, end=DAY, data_root=str(tmp_path))
    mock_source(monkeypatch, tmp_path)
    h.convert_all(root, plan, 0, 0)
    monkeypatch.setattr(h, 'check_contract', lambda *a: None)
    monkeypatch.setattr(h.time, 'sleep', lambda *a: None)
    class Fake:
        def __init__(self):
            self.jobs = {}
            self.reviewed = set()
            self.published = set()
        def call(self, path, payload=None):
            if path.startswith('/import-jobs?'):
                return []
            if path == '/import-jobs':
                group = payload['operation'].removeprefix('import_')
                job = {'id': group, 'status': 'review_ready'}
                self.jobs[group] = job
                return job.copy()
            if '/manifest' in path:
                group = path.split('/')[2]
                self.reviewed.add(group)
                return {'files': [{'partition_key': DAY, 'status': 'ready'}]}
            if '/execute' in path:
                assert self.reviewed == set(ALL_DATASET_IDS)
                group = path.split('/')[2]
                self.published.add(group)
                self.jobs[group]['status'] = 'succeeded'
                return self.jobs[group]
            if path.startswith('/catalog'):
                group = next(g for g, d in ALL_DATASET_IDS.items() if path.endswith(d))
                p = h.output_path(root, group, DAY)
                return [{'partition_key': DAY, 'file_path': str(p.relative_to(tmp_path)),
                         'size_bytes': p.stat().st_size}]
            return self.jobs[path.split('/')[2]]
    api = Fake()
    hashed = []
    original_digest = h.digest

    def track_digest(path):
        hashed.append(path)
        return original_digest(path)

    monkeypatch.setattr(h, 'digest', track_digest)
    h.import_all(root, plan, api)
    assert len(hashed) == len(set(hashed)) == 5
    assert api.published == set(ALL_DATASET_IDS)
    assert json.loads((root / 'state.json').read_text())['status'] == 'published'


def test_overflow_trace_survives_cache_cleanup_and_is_verified(tmp_path, monkeypatch):
    root, plan = plan_for(tmp_path)
    source = mock_source(monkeypatch, tmp_path)
    write_csv(source, '510300.SZ', [{'成交量': str(2**64-1)}])
    h.convert_all(root, plan, 0, 0)
    assert not source.exists()
    assert h.verify_receipt(root, plan, DAY)
    receipt = json.loads((root / 'receipts' / f'{DAY}.json').read_text())
    assert receipt['anomalies']['count'] == 1
    trace = root / receipt['anomalies']['path']
    assert json.loads(trace.read_text())['raw_value'] == str(2**64-1)
    trace.unlink()
    with pytest.raises(ValueError, match='追溯'):
        h.verify_receipt(root, plan, DAY)


def test_identity_gap_receipt_survives_cache_cleanup(tmp_path, monkeypatch):
    root, plan = plan_for(tmp_path, ['etf_sh'])
    source = mock_source(monkeypatch, tmp_path)
    write_csv(source, '563000.sz', rows=[{'万得代码': '563010.SZ', '交易所代码': '563010'}])
    h.convert_one(root, plan, DAY, skip_etf_identity_mismatch=True)
    assert not source.exists()
    assert h.verify_receipt(root, plan, DAY)
    receipt = json.loads((root / 'receipts' / f'{DAY}.json').read_text())
    assert receipt['files']['etf_sh']['symbols'] == 1
    assert receipt['anomalies']['invalid_securities'] == 1
    assert receipt['anomalies']['empty_securities'] == 0
    trace = root / receipt['anomalies']['path']
    assert json.loads(trace.read_text())['csv_symbols'] == ['563010.SZ']
    trace.write_text('{}\n')
    with pytest.raises(ValueError, match='追溯记录'):
        h.verify_receipt(root, plan, DAY)


def test_cached_digest_detects_replacement_even_with_same_mtime(tmp_path):
    import os

    path = tmp_path / 'part'
    path.write_bytes(b'original')
    expected = h.digest(path)
    verified = {}
    assert h._matches_digest(path, expected, verified)
    st = path.stat()
    replacement = tmp_path / 'replacement'
    replacement.write_bytes(b'modified')
    replacement.replace(path)
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert not h._matches_digest(path, expected, verified)
