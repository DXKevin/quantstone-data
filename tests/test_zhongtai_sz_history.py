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
        '--converter', str(tmp_path / 'converter'), '--workers', '10', '--defer-review',
    ], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)['dates'] == 1
    assert not (tmp_path / 'data').exists()


def ssd_batch(tmp_path):
    obj = batch(tmp_path)
    obj.args.scratch_root = tmp_path / 'ssd'
    obj.args.scratch_root.mkdir()
    obj.args.scratch_min_free_gib = 1
    obj.args.scratch_day_reserve_gib = 1
    return ShenzhenBatch(obj.args)


def completed_sample(root, day='20140103'):
    done = root / day[:6] / day
    done.mkdir(parents=True)
    schema = pa.schema([pa.field('record_no', pa.int64())]
                       + [pa.field(f'f{i}', pa.int64()) for i in range(101)])
    for kind in ('stock', 'etf'):
        pq.write_table(pa.Table.from_arrays([pa.array([1])] * 102, schema=schema),
                       done / f'l2_depth_{kind}.parquet')
    (done / 'review.json').write_text(json.dumps({
        'trade_date': day, 'schema_version': 3, 'kinds': ['stock', 'etf'], 'output_rows': [1, 1],
    }))
    return done


def test_ssd_copy_resume_and_cleanup_only_after_verified_publication(tmp_path, monkeypatch):
    import shutil

    obj = ssd_batch(tmp_path)
    source = completed_sample(obj.scratch)
    day = SourceDay(obj.args.source / '2014/01/03', '20140103')
    monkeypatch.setattr('subprocess.run', lambda *a, **k: pytest.fail('不应重复转换'))
    obj.prepare_day(day, {'stock': set(), 'etf': set()})
    assert source.exists()
    assert (obj.root / 'transfers/20140103.json').exists()
    obj.prepare_day(day, {'stock': set(), 'etf': set()})
    published = {'stock': [], 'etf': []}
    obj.api = SimpleNamespace(call=lambda path: published['stock' if '.stock.' in path else 'etf'])
    for kind in ('stock', 'etf'):
        obj.cleanup_published('201401')
        assert source.exists()
        file = obj.root / f'201401/{kind}/20140103/l2_depth_{kind}.parquet'
        target = obj.args.data_root / f'datasets/{kind}/2014-01-03/data.parquet'
        target.parent.mkdir(parents=True)
        shutil.move(file, target)
        published[kind] = [{'partition_key': '2014-01-03',
                            'file_path': str(target.relative_to(obj.args.data_root)),
                            'size_bytes': target.stat().st_size}]
    obj.cleanup_published('201401')
    assert not source.exists()
    assert (obj.root / 'reports/20140103.json').is_file()
    assert (obj.root / 'transfers/20140103.json').is_file()


def test_ssd_failed_copy_keeps_source_and_retries_without_conversion(tmp_path, monkeypatch):
    import quantstone_data.converters.zhongtai_sz_history as module

    obj = ssd_batch(tmp_path)
    source = completed_sample(obj.scratch)
    day = SourceDay(obj.args.source, '20140103')
    real_digest = module.file_digest
    monkeypatch.setattr(module, 'file_digest', lambda path: 'bad')
    with pytest.raises(RuntimeError, match='校验失败'):
        obj.prepare_day(day, {'stock': set(), 'etf': set()})
    assert source.exists()
    assert not (obj.root / '201401/stock/20140103').exists()
    monkeypatch.setattr(module, 'file_digest', real_digest)
    monkeypatch.setattr('subprocess.run', lambda *a, **k: pytest.fail('不应重复转换'))
    obj.prepare_day(day, {'stock': set(), 'etf': set()})
    assert (obj.root / '201401/stock/20140103/l2_depth_stock.parquet').is_file()


def test_ssd_conflicting_catalog_does_not_delete_source(tmp_path):
    obj = ssd_batch(tmp_path)
    source = completed_sample(obj.scratch)
    obj.prepare_day(SourceDay(obj.args.source, '20140103'), {'stock': set(), 'etf': set()})
    bad = obj.args.data_root / 'bad.parquet'
    bad.write_bytes(b'bad')
    obj.api = SimpleNamespace(call=lambda path: [
        {'partition_key': '2014-01-03', 'file_path': 'bad.parquet'}])
    with pytest.raises(RuntimeError, match='拒绝清理'):
        obj.cleanup_published('201401')
    assert (source / 'l2_depth_stock.parquet').is_file()
    assert (source / 'l2_depth_etf.parquet').is_file()


def test_ssd_space_reservations_and_path_resume_guards(tmp_path, monkeypatch):
    obj = ssd_batch(tmp_path)
    monkeypatch.setattr('shutil.disk_usage', lambda path: SimpleNamespace(free=3 * 1024**3))
    with obj.scratch_space():
        with obj.scratch_space():
            with pytest.raises(RuntimeError, match='SSD剩余空间'):
                with obj.scratch_space():
                    pytest.fail('不能接第三个任务')
    assert obj.reserved == 0
    obj.save('paused')
    obj.args.scratch_root = None
    with pytest.raises(ValueError, match='scratch-root'):
        ShenzhenBatch(obj.args)


def test_ssd_legacy_partial_is_not_silently_reconverted(tmp_path, monkeypatch):
    obj = ssd_batch(tmp_path)
    old = obj.root / '201401/converted/.20140103.partial'
    old.mkdir(parents=True)
    monkeypatch.setattr('subprocess.run', lambda *a, **k: pytest.fail('不应重新转换'))
    with pytest.raises(ValueError, match='HDD存在中断'):
        obj.prepare_day(SourceDay(obj.args.source, '20140103'), {'stock': set(), 'etf': set()})
    assert old.exists()


def test_ssd_resume_after_outputs_moved_before_metadata_archived(tmp_path, monkeypatch):
    obj = ssd_batch(tmp_path)
    source = completed_sample(obj.scratch)
    target = obj.root / '201401/converted/20140103'
    obj.copy_completed(source, target, '20140103')
    for kind in ('stock', 'etf'):
        dest = obj.root / f'201401/{kind}/20140103/l2_depth_{kind}.parquet'
        dest.parent.mkdir(parents=True)
        (target / dest.name).rename(dest)
    monkeypatch.setattr('subprocess.run', lambda *a, **k: pytest.fail('不应重新转换'))
    obj.prepare_day(SourceDay(obj.args.source, '20140103'), {'stock': set(), 'etf': set()})
    assert not target.exists()
    assert (obj.root / 'transfers/20140103.json').exists()


def test_ssd_low_hdd_space_keeps_complete_output(tmp_path, monkeypatch):
    obj = ssd_batch(tmp_path)
    source = completed_sample(obj.scratch)
    monkeypatch.setattr('shutil.disk_usage', lambda path: SimpleNamespace(
        free=(100 if path == obj.scratch else 0) * 1024**3))
    with pytest.raises(RuntimeError, match='HDD空间不足'):
        obj.prepare_day(SourceDay(obj.args.source, '20140103'), {'stock': set(), 'etf': set()})
    assert (source / 'l2_depth_stock.parquet').exists()
    assert not (obj.root / '201401/stock').exists()


def test_ssd_rejects_source_overlap_and_other_batch_owner(tmp_path):
    obj = batch(tmp_path)
    obj.args.scratch_root = obj.args.source / 'cache'
    with pytest.raises(ValueError, match='互相包含'):
        ShenzhenBatch(obj.args)
    scratch = tmp_path / 'ssd'
    scratch.mkdir()
    (scratch / 'owner.json').write_text('{"work_root":"/another/batch"}')
    obj.args.scratch_root = scratch
    with pytest.raises(ValueError, match='其他批次'):
        ShenzhenBatch(obj.args)


def test_ssd_copy_queue_is_serial(tmp_path, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    obj = ssd_batch(tmp_path)
    for d in ('20140103', '20140106'):
        completed_sample(obj.scratch, d)
    entered, release = threading.Event(), threading.Event()
    count = 0
    original = obj.copy_completed

    def copy(*args):
        nonlocal count
        count += 1
        if count == 1:
            entered.set()
            assert release.wait(5)
        return original(*args)

    monkeypatch.setattr(obj, 'copy_completed', copy)
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(obj.prepare_day, SourceDay(obj.args.source, '20140103'),
                            {'stock': set(), 'etf': set()})
        assert entered.wait(5)
        second = pool.submit(obj.prepare_day, SourceDay(obj.args.source, '20140106'),
                             {'stock': set(), 'etf': set()})
        assert count == 1
        release.set()
        first.result()
        second.result()
    assert count == 2


def test_deferred_review_converts_all_months_before_import(tmp_path, monkeypatch):
    obj = batch(tmp_path)
    obj.args.defer_review = True
    days = [SourceDay(obj.args.source, d) for d in ['20140103', '20140203']]
    events = []
    published = {k: set() for k in ('stock', 'etf')}
    monkeypatch.setattr(obj, 'recover_jobs', lambda m, k: events.append(('recover', m, k)))
    monkeypatch.setattr(obj, 'published', lambda k: published[k])
    monkeypatch.setattr(obj, 'prepare_day', lambda d, p: events.append(('convert', d.name)))

    def publish(month, kind):
        events.append(('import', month, kind))
        published[kind].add(month[:4] + '-' + month[4:] + '-03')

    monkeypatch.setattr(obj, 'import_month', publish)
    obj.run(days)
    assert max(i for i, e in enumerate(events) if e[0] == 'convert') < min(
        i for i, e in enumerate(events) if e[0] == 'import')
    assert obj.state['status'] == 'completed'
    assert obj.state['review_mode'] == 'after_conversion'
    assert obj.state['missing'] == {'stock': [], 'etf': []}


def test_deferred_stop_never_starts_review(tmp_path, monkeypatch):
    obj = batch(tmp_path)
    obj.args.defer_review = True
    monkeypatch.setattr(obj, 'recover_jobs', lambda *a: None)
    monkeypatch.setattr(obj, 'published', lambda k: set())
    monkeypatch.setattr(obj, 'prepare_month', lambda *a: (obj.root / 'STOP').touch())
    monkeypatch.setattr(obj, 'import_month', lambda *a: pytest.fail('暂停后不得导入'))
    with pytest.raises(InterruptedError):
        obj.run([SourceDay(obj.args.source, '20140103')])


def test_deferred_staging_releases_nvme_and_resumes_without_conversion(tmp_path, monkeypatch):
    obj = ssd_batch(tmp_path)
    obj.args.defer_review = True
    source = completed_sample(obj.scratch)
    day = SourceDay(obj.args.source, '20140103')
    monkeypatch.setattr('subprocess.run', lambda *a, **k: pytest.fail('不应重新转换'))
    obj.prepare_day(day, {'stock': set(), 'etf': set()})
    assert not source.exists()
    for kind in ('stock', 'etf'):
        assert (obj.root / f'201401/{kind}/20140103/l2_depth_{kind}.parquet').is_file()
    assert (obj.root / 'reports/20140103.json').exists()
    assert (obj.root / 'transfers/20140103.json').exists()
    obj.prepare_day(day, {'stock': set(), 'etf': set()})


@pytest.mark.parametrize('damage', ['missing', 'corrupt', 'unexpected'])
def test_deferred_cleanup_preserves_nvme_on_uncertain_hdd(tmp_path, damage):
    obj = ssd_batch(tmp_path)
    source = completed_sample(obj.scratch)
    obj.prepare_day(SourceDay(obj.args.source, '20140103'), {'stock': set(), 'etf': set()})
    target = obj.root / '201401/etf/20140103/l2_depth_etf.parquet'
    obj.api = SimpleNamespace(call=lambda path: [])
    if damage == 'missing':
        target.unlink()
    elif damage == 'corrupt':
        target.write_bytes(b'bad')
    else:
        (source / 'unknown').touch()
    with pytest.raises(RuntimeError):
        obj.cleanup_staged('20140103')
    assert (source / 'l2_depth_stock.parquet').exists()
    assert (source / 'l2_depth_etf.parquet').exists()


def test_deferred_cleanup_resumes_partial_cleanup(tmp_path):
    obj = ssd_batch(tmp_path)
    source = completed_sample(obj.scratch)
    obj.prepare_day(SourceDay(obj.args.source, '20140103'), {'stock': set(), 'etf': set()})
    (source / 'l2_depth_stock.parquet').unlink()
    obj.cleanup_staged('20140103')
    assert not source.exists()


def test_deferred_disk_failure_stops_before_review(tmp_path, monkeypatch):
    obj = batch(tmp_path)
    obj.args.defer_review = True
    monkeypatch.setattr(obj, 'recover_jobs', lambda *a: None)
    monkeypatch.setattr(obj, 'published', lambda k: set())
    monkeypatch.setattr(obj, 'import_month', lambda *a: pytest.fail('磁盘错误后不得导入'))

    def fail(*args):
        raise RuntimeError('HDD空间不足')

    monkeypatch.setattr(obj, 'prepare_day', fail)
    with pytest.raises(RuntimeError, match='HDD空间不足'):
        obj.run([SourceDay(obj.args.source, '20140103')])


def test_deferred_switch_with_one_side_already_published(tmp_path):
    obj = ssd_batch(tmp_path)
    source = completed_sample(obj.scratch)
    day = SourceDay(obj.args.source, '20140103')
    obj.prepare_day(day, {'stock': set(), 'etf': set()})
    staged = obj.root / '201401/stock/20140103/l2_depth_stock.parquet'
    final = obj.args.data_root / 'datasets/stock/2014-01-03/data.parquet'
    final.parent.mkdir(parents=True)
    staged.rename(final)
    obj.api = SimpleNamespace(call=lambda path: [{
        'partition_key': '2014-01-03', 'file_path': str(final.relative_to(obj.args.data_root))}])
    obj.args.defer_review = True
    obj.prepare_day(day, {'stock': {'2014-01-03'}, 'etf': set()})
    assert not source.exists()
    assert final.is_file()
    assert (obj.root / '201401/etf/20140103/l2_depth_etf.parquet').is_file()


@pytest.mark.parametrize('stop', [False, True])
def test_deferred_waits_for_reviewer_deployment(tmp_path, monkeypatch, stop):
    obj = batch(tmp_path)
    obj.args.defer_review = True
    obj.args.review_ready_file = tmp_path / 'READY'
    monkeypatch.setattr(obj, 'recover_jobs', lambda *a: None)
    monkeypatch.setattr(obj, 'published', lambda k: set())
    monkeypatch.setattr(obj, 'prepare_month', lambda *a: None)
    imported = []
    monkeypatch.setattr(obj, 'import_month', lambda *a: imported.append(a))

    def tick(seconds):
        assert not imported
        assert obj.state['phase'] == 'waiting_review'
        if stop:
            (obj.root / 'STOP').touch()
        else:
            obj.args.review_ready_file.touch()

    monkeypatch.setattr('quantstone_data.converters.zhongtai_sz_history.time.sleep', tick)
    if stop:
        with pytest.raises(InterruptedError):
            obj.run([SourceDay(obj.args.source, '20140103')])
        assert not imported
    else:
        obj.run([SourceDay(obj.args.source, '20140103')])
        assert len(imported) == 2


@pytest.mark.parametrize('nonempty,exitcode', [(False, 0), (True, 0), (False, 2)])
def test_verified_closed_day_requires_intact_empty_archives(
        tmp_path, monkeypatch, nonempty, exitcode):
    import io

    obj = batch(tmp_path)
    folder = obj.args.source / '20150903'
    folder.mkdir()
    for table in ('SNAPSHOT', 'SNAPSHOTDW'):
        (folder / f'SZL2_{table}_20150903.7z.001').write_bytes(b'archive')
    class Process:
        stdout = io.BytesIO(b'x' if nonempty else b'')

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def wait(self):
            return exitcode

        def kill(self):
            pass

    monkeypatch.setattr('subprocess.Popen', lambda *a, **k: Process())
    obj.state['failures']['20150903'] = 'old failure'
    days = [SourceDay(folder, '20150903'), SourceDay(folder, '20150902')]
    if nonempty or exitcode:
        with pytest.raises(ValueError):
            obj.exclude_verified_closed_days(days)
        assert '20150903' in obj.state['failures']
    else:
        assert obj.exclude_verified_closed_days(days) == days[1:]
        assert '20150903' not in obj.state['failures']
        assert obj.state['skipped_dates']['20150903']['reason'] == 'verified_market_closed'


def test_explicit_sort_buffer_forwarded(tmp_path):
    obj = batch(tmp_path)
    obj.args.sort_buffer_mib = 4096
    day = SourceDay(obj.args.source / '2020/0102', '20200102')
    assert obj.converter_command(day, Path('/out')) == [
        str(obj.args.converter), str(day.path), day.name, '/out', '4096']


def test_memory_mode_command_and_machine_budget(tmp_path):
    from quantstone_data.converters.zhongtai_sz_history import check_memory_budget

    obj = batch(tmp_path)
    obj.args.memory_mib = 16384
    obj.args.sort_buffer_mib = 4096
    day = SourceDay(obj.args.source / '2020/0102', '20200102')
    assert obj.converter_command(day, Path('/out')) == [
        str(obj.args.converter), str(day.path), day.name, '/out', '--memory-mib', '16384']
    mem = tmp_path / 'meminfo'
    mem.write_text(f'MemTotal: {91 * 1024**2} kB\nMemAvailable: {82 * 1024**2} kB\n')
    check_memory_budget(2, 16384, mem)
    check_memory_budget(3, 18432, mem)
    with pytest.raises(ValueError, match='预算过大'):
        check_memory_budget(10, 16384, mem)
    mem.write_text(f'MemTotal: {91 * 1024**2} kB\nMemAvailable: {20 * 1024**2} kB\n')
    with pytest.raises(ValueError, match='预算过大'):
        check_memory_budget(2, 16384, mem)


def pooled_batch(tmp_path):
    obj = batch(tmp_path)
    obj.memory_pool = 73728
    obj.memory_initial = 10240
    obj.args.memory_mib = 18432
    obj.scratch = tmp_path / 'scratch'
    obj.scratch.mkdir()
    return obj


def test_shared_budget_blocks_and_releases(tmp_path):
    import threading
    from contextlib import ExitStack

    obj = pooled_batch(tmp_path)
    entered = threading.Event()
    done = threading.Event()

    def wait_slot():
        with obj.memory_slot('20200103') as limit:
            assert limit == 18432  # 等待期间提升预算必须生效。
            entered.set()
        done.set()

    with ExitStack() as stack:
        for _ in range(6):
            assert stack.enter_context(obj.memory_slot('20200102')) == 10240
        assert obj.memory_reserved == 73728
        thread = threading.Thread(target=wait_slot)
        thread.start()
        assert not entered.wait(0.05)
        with obj.memory_condition:
            obj.memory_initial = 18432
    assert done.wait(2)
    thread.join()
    assert obj.memory_reserved == 0
    with pytest.raises(RuntimeError):
        with obj.memory_slot('20200104'):
            raise RuntimeError('process failed')
    assert obj.memory_reserved == 0


@pytest.mark.parametrize('failure', ['budget', 'business', 'signal', 'with_output'])
def test_only_memory_budget_failure_retries(tmp_path, monkeypatch, failure):
    obj = pooled_batch(tmp_path)
    day = SourceDay(obj.args.source / '2020/0102', '20200102')
    month = obj.scratch / '202001'
    month.mkdir()
    attempts = []

    def execute(command, **kwargs):
        attempts.append(command[-1])
        assert obj.memory_reserved == int(command[-1]) + 2048
        if len(attempts) == 1:
            partial = month / '.20200102.partial'
            partial.mkdir()
            (partial / 'error.txt').write_text(
                '业务字段错误' if failure == 'business' else '内存排序工作区预算不足')
            if failure == 'with_output':
                (partial / 'l2_depth_stock.parquet').write_bytes(b'preserve')
            return SimpleNamespace(returncode=-9 if failure == 'signal' else 1)
        assert not (month / '.20200102.partial').exists()
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr('subprocess.run', execute)
    result = obj.run_converter(day, month, tmp_path / 'convert.log')
    assert obj.memory_reserved == 0
    if failure == 'budget':
        assert result.returncode == 0
        assert attempts == ['10240', '18432']
        assert obj.state['adaptive_memory_mib'] == 18432
        assert len(list((obj.scratch / 'memory-retries/20200102').glob('*/error.txt'))) == 1
    else:
        assert result.returncode != 0
        assert attempts == ['10240']
        assert (month / '.20200102.partial/error.txt').exists()


def test_shared_budget_machine_limits(tmp_path):
    from quantstone_data.converters.zhongtai_sz_history import check_memory_budget
    mem = tmp_path / 'meminfo'
    mem.write_text(f'MemTotal: {91 * 1024**2} kB\nMemAvailable: {82 * 1024**2} kB\n')
    check_memory_budget(6, 18432, mem, pool_mib=73728)
    with pytest.raises(ValueError, match='预算过大'):
        check_memory_budget(6, 18432, mem, pool_mib=81920)
