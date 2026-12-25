"""Wind 盘口离线回补：冻结计划、独立转换、显式集中审核入库。"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import shutil
import time
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pyarrow.parquet as pq

from ..collectors.wind_depth.pipeline import convert_day, extract_quotes
from ..collectors.wind_depth.schema import ALL_DATASET_IDS, fields_for, schema_for
from ..collectors.wind_l2_sz.baidu import ensure_archive
from .zhongtai_sh_history import API


def save_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix('.tmp')
    with tmp.open('w') as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    tmp.replace(path)
    sync_dir(path.parent)


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


@contextmanager
def locked(root):
    root.mkdir(parents=True, exist_ok=True)
    with (root / '.lock').open('a') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def event(root, status, **kwargs):
    record = {'status': status, 'updated_at': datetime.now(UTC).isoformat(), **kwargs}
    save_json(root / 'state.json', record)
    with (root / 'events.jsonl').open('a') as stream:
        stream.write(json.dumps(record, ensure_ascii=False) + '\n')
    print(json.dumps(record, ensure_ascii=False), flush=True)


def local_file(data_root, entry):
    path = (data_root / entry['file_path']).resolve()
    if not path.is_relative_to(data_root) or not path.is_file():
        raise ValueError('Catalog文件缺失或路径越界')
    if path.stat().st_size != entry['size_bytes']:
        raise ValueError('Catalog文件大小不一致')
    return path


def check_contract(api, group):
    contract = api.call(f'/datasets/{ALL_DATASET_IDS[group]}')
    if contract['status'] != 'active':
        raise ValueError('盘口契约尚未启用')
    fields = contract['schema']['fields']
    actual = [(f['name'], f['data_type'], f['nullable']) for f in fields]
    expected = [(f['name'], f['data_type'], f['nullable']) for f in fields_for(group)]
    if actual != expected:
        raise ValueError('线上盘口契约与固定转换器不一致')


def prepare(root, data_root, scratch, start, end, api):
    if (root / 'plan.json').exists():
        raise ValueError('计划已经存在；续跑直接使用convert，不覆盖原计划')
    if start > end:
        raise ValueError('开始日期晚于结束日期')
    if not root.is_relative_to(data_root / 'imports'):
        raise ValueError('工作根须位于数据根imports下')
    if scratch == root or scratch.is_relative_to(root) or root.is_relative_to(scratch):
        raise ValueError('工作根与临时根必须独立')
    baseline = {}
    for group, dataset in ALL_DATASET_IDS.items():
        check_contract(api, group)
        entries = api.call(f'/catalog/partitions?dataset_id={dataset}')
        for entry in entries:
            local_file(data_root, entry)
        baseline[group] = entries
    calendar = api.call('/catalog/partitions?dataset_id=tushare.cn.stock.trade_cal')
    if len(calendar) != 1:
        raise ValueError('需要完整交易日历快照')
    rows = pq.read_table(local_file(data_root, calendar[0])).to_pylist()
    days = {str(r['cal_date']): r['is_open'] for r in rows if r['exchange'] == 'SSE'}
    needed = {}
    current = start
    while current <= end:
        day = current.isoformat()
        if day not in days:
            raise ValueError(f'交易日历缺少{day}')
        if days[day] == 1:
            groups = [g for g in ALL_DATASET_IDS
                      if day not in {e['partition_key'] for e in baseline[g]}]
            if groups:
                needed[day] = groups
        current += timedelta(days=1)
    plan = {'version': 1, 'data_root': str(data_root), 'work_root': str(root),
            'scratch_root': str(scratch), 'api_url': api.base,
            'start': start.isoformat(), 'end': end.isoformat(), 'dates': needed,
            'datasets': ALL_DATASET_IDS, 'created_at': datetime.now(UTC).isoformat()}
    save_json(root / 'baseline.json', baseline)
    save_json(root / 'plan.json', plan)
    event(root, 'prepared', total_dates=len(needed),
          partitions=sum(map(len, needed.values())))
    return plan


def output_path(root, group, day):
    return root / 'outputs' / group / day.replace('-', '') / f'l2_depth_{group}.parquet'


def _file_stamp(path):
    st = path.stat()
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _matches_digest(path, expected, verified):
    if verified is None:
        return digest(path) == expected
    stamp = _file_stamp(path)
    if path in verified:
        return verified[path] == (stamp, expected)
    if digest(path) != expected or stamp != _file_stamp(path):
        return False
    verified[path] = (stamp, expected)
    return True


def verify_receipt(root, plan, day, only_group=None, *, verified=None):
    receipt_path = root / 'receipts' / f'{day}.json'
    if not receipt_path.is_file():
        return False
    receipt = json.loads(receipt_path.read_text())
    if receipt['day'] != day or set(receipt['files']) != set(plan['dates'][day]):
        raise ValueError('转换完成凭据与计划不匹配')
    if 'anomalies' in receipt:
        info = receipt['anomalies']
        path = root / info['path']
        if not path.is_file() or not _matches_digest(path, info['sha256'], verified):
            raise ValueError(f'异常追溯记录缺失或变化：{day}')
    for group, info in receipt['files'].items():
        if only_group is not None and group != only_group:
            continue
        path = output_path(root, group, day)
        if not path.is_file() or path.stat().st_size != info['bytes']:
            raise ValueError(f'暂存成品缺失或大小变化：{day}/{group}')
        if not _matches_digest(path, info['sha256'], verified):
            raise ValueError(f'暂存成品摘要变化：{day}/{group}')
    return True


def convert_one(root, plan, day, *, skip_etf_identity_mismatch=False):
    scratch = Path(plan['scratch_root'])
    expected = date.fromisoformat(day)
    archive = scratch / 'archives' / f'{expected:%Y%m}' / f'{expected:%Y%m%d}.7z'
    event(root, 'downloading', current_date=day, total_dates=len(plan['dates']))
    ensure_archive(expected, archive)
    inventory = {}
    event(root, 'extracting', current_date=day, total_dates=len(plan['dates']))
    source = extract_quotes(archive, scratch / 'extracted', expected, inventory=inventory)
    groups = plan['dates'][day]
    partial = root / 'pending' / day
    if partial.exists():
        # 仅归档本批次未提交的成品；下载和完整CSV缓存仍可复用。
        retained = root / 'interrupted' / f'{day}-{time.time_ns()}'
        retained.parent.mkdir(exist_ok=True)
        partial.rename(retained)
    targets = {g: partial / f'l2_depth_{g}.parquet' for g in groups}
    event(root, 'converting', current_date=day, total_dates=len(plan['dates']))
    diagnostics = root / 'diagnostics' / f'{day}-overflow.jsonl'
    counts = convert_day(
        source, targets, expected, diagnostics_path=diagnostics, source_archive=archive,
        skip_etf_identity_mismatch=skip_etf_identity_mismatch,
    )
    files = {}
    for group, path in targets.items():
        with pq.ParquetFile(path) as parquet:
            if (not parquet.schema_arrow.equals(schema_for(group), check_metadata=False)
                    or parquet.metadata.num_rows != counts[group]['rows']):
                raise ValueError('转换结果Schema/行数不一致')
        with path.open('rb') as stream:
            os.fsync(stream.fileno())
        files[group] = {'bytes': path.stat().st_size, 'sha256': digest(path), **counts[group]}
    for group, path in targets.items():
        dest = output_path(root, group, day)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            # 上次崩溃可能已移动部分成品，但尚未提交凭据；保留现场再完成新一轮。
            retained = root / 'interrupted' / f'{day}-{group}-{time.time_ns()}.parquet'
            retained.parent.mkdir(exist_ok=True)
            dest.rename(retained)
        path.rename(dest)
        sync_dir(dest.parent)
    with diagnostics.open(encoding='utf-8') as stream:
        reasons = [json.loads(line)['reason'] for line in stream]
    save_json(root / 'receipts' / f'{day}.json', {
        'day': day, 'files': files, 'quote_prefix_counts': inventory,
        'archive_bytes': archive.stat().st_size,
        'anomalies': {'path': str(diagnostics.relative_to(root)),
                      'sha256': digest(diagnostics),
                      'count': len(reasons),
                      'nullified_fields': reasons.count('int64_overflow'),
                      'empty_securities': reasons.count('all_three_files_header_only'),
                      'invalid_securities': reasons.count('quote_identity_mismatch')},
    })
    # 完成凭据持久化之后才清理本批次下载缓存；源分享/远端转存不删除。
    shutil.rmtree(source)
    archive.unlink()
    partial.rmdir()


def convert_all(root, plan, min_free_gib=200, scratch_free_gib=100):
    scratch = Path(plan['scratch_root'])
    scratch.mkdir(parents=True, exist_ok=True)
    failures = {}
    completed = 0
    for day in plan['dates']:
        if (root / 'STOP').exists():
            event(root, 'paused', completed_dates=completed, failures=failures)
            return
        if verify_receipt(root, plan, day):
            completed += 1
            continue
        if (shutil.disk_usage(root).free < min_free_gib * 1024**3
                or shutil.disk_usage(scratch).free < scratch_free_gib * 1024**3):
            event(root, 'space_required', completed_dates=completed, failures=failures)
            return
        try:
            convert_one(root, plan, day)
            completed += 1
        except Exception as error:
            # 第三方下载异常可能携带签名URL，不记录异常原文。
            stage = json.loads((root / 'state.json').read_text())['status']
            failures[day] = {'stage': stage, 'error_type': type(error).__name__}
            event(root, 'date_failed', current_date=day, **failures[day])
        event(root, 'progress', completed_dates=completed, total_dates=len(plan['dates']),
              failures=failures)
    event(root, 'conversion_failed' if failures else 'converted_waiting_review',
          completed_dates=completed, total_dates=len(plan['dates']), failures=failures)


def wait_job(api, job):
    deadline = time.monotonic() + 24 * 3600
    while job['status'] in {'created', 'scanning', 'importing'}:
        if time.monotonic() > deadline:
            raise TimeoutError('等待目录任务超过24小时，保留任务供恢复')
        time.sleep(5)
        job = api.call(f"/import-jobs/{job['id']}")
    if job['status'] not in {'review_ready', 'succeeded'}:
        raise RuntimeError(f"目录任务需要处理：{job['id']} / {job['status']}")
    return job


def import_all(root, plan, api):
    """所有转换齐全后才创建审核；所有清单通过后逐数据集发布，非跨历史事务。"""
    verified = {}  # 仅本次进程复用，恢复时重新校验待发布文件。
    jobs = {}
    for group, dataset in ALL_DATASET_IDS.items():
        check_contract(api, group)
        source = root / 'outputs' / group
        expected = {day for day, groups in plan['dates'].items() if group in groups}
        if not expected:
            continue
        existing = api.call(f'/import-jobs?dataset_id={dataset}&limit=500')
        matching = [j for j in existing if j['parameters'].get('source_root') == str(source)]
        if len(matching) > 1:
            raise ValueError('存在多个同批次导入，请人工核对')
        jobs[group] = matching[0] if matching else None
    # 已进入审核阶段后允许move成品缺失；通过任务清单和最终Catalog恢复核对。
    if not any(jobs.values()):
        for day in plan['dates']:
            if not verify_receipt(root, plan, day, verified=verified):
                raise ValueError(f'尚未完成全部转换：{day}')
    for group, job in jobs.items():
        if job is None:
            for day, groups in plan['dates'].items():
                if group in groups and not verify_receipt(
                        root, plan, day, group, verified=verified):
                    raise ValueError(f'缺少转换凭据：{day}')
            job = api.call('/import-jobs', {
                'dataset_id': ALL_DATASET_IDS[group], 'scanner_key': 'wind_depth',
                'operation': f'import_{group}', 'purpose': 'repair',
                'source_root': str(root / 'outputs' / group), 'transfer_mode': 'move',
                'start_date': plan['start'], 'end_date': plan['end'],
            })
        jobs[group] = wait_job(api, job)
        manifest = api.call(f"/import-jobs/{job['id']}/manifest")
        expected = {d for d, groups in plan['dates'].items() if group in groups}
        if ({e['partition_key'] for e in manifest['files']} != expected
                or any(e['status'] not in {'ready', 'duplicate'} for e in manifest['files'])):
            raise ValueError(f'{group}审核清单不完整或有异常，未继续发布')
        if jobs[group]['status'] == 'review_ready':
            for entry in manifest['files']:
                if entry['status'] == 'ready' and not verify_receipt(
                        root, plan, entry['partition_key'], group, verified=verified):
                    raise ValueError('审核后转换凭据缺失')
        save_json(root / 'reviews' / f'{group}.json', manifest)
    for job in jobs.values():
        if (root / 'STOP').exists():
            event(root, 'review_paused')
            return
        if job['status'] == 'review_ready':
            api.call(f"/import-jobs/{job['id']}/execute", {})
            # execute返回时后台线程可能还未将review_ready改为importing。
            time.sleep(2)
            job = api.call(f"/import-jobs/{job['id']}")
            if job['status'] == 'review_ready':
                raise RuntimeError('导入提交结果未确定；请检查已有任务，不重复提交')
            wait_job(api, job)
    for group, dataset in ALL_DATASET_IDS.items():
        entries = api.call(f'/catalog/partitions?dataset_id={dataset}')
        published = {e['partition_key'] for e in entries}
        expected = {d for d, groups in plan['dates'].items() if group in groups}
        if not expected <= published:
            raise ValueError(f'{group}正式覆盖仍有缺口')
        for entry in entries:
            if entry['partition_key'] in expected:
                local_file(Path(plan['data_root']), entry)
    event(root, 'published', total_dates=len(plan['dates']))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['prepare', 'convert', 'import'])
    parser.add_argument('--work-root', type=Path, required=True)
    parser.add_argument('--data-root', type=Path)
    parser.add_argument('--scratch-root', type=Path)
    parser.add_argument('--start', type=date.fromisoformat)
    parser.add_argument('--end', type=date.fromisoformat)
    parser.add_argument('--api-url', default='http://127.0.0.1:5173/api/v1')
    parser.add_argument('--min-free-gib', type=int, default=200)
    parser.add_argument('--scratch-free-gib', type=int, default=100)
    args = parser.parse_args(argv)
    if args.min_free_gib < 0 or args.scratch_free_gib < 0:
        parser.error('空间保留值不能为负数')
    root = args.work_root.resolve()
    with locked(root):
        if args.action == 'prepare':
            if not all([args.data_root, args.scratch_root, args.start, args.end]):
                parser.error('prepare需要data-root/scratch-root/start/end')
            prepare(root, args.data_root.resolve(), args.scratch_root.resolve(),
                    args.start, args.end, API(args.api_url))
        else:
            plan = json.loads((root / 'plan.json').read_text())
            if plan['work_root'] != str(root) or plan['datasets'] != ALL_DATASET_IDS:
                raise ValueError('批次路径或输出数据集与计划不一致')
            if args.action == 'convert':
                convert_all(root, plan, args.min_free_gib, args.scratch_free_gib)
            else:
                import_all(root, plan, API(plan['api_url']))


if __name__ == '__main__':
    main()
