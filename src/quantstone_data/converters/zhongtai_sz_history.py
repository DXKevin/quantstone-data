"""深市历史盘口批处理：多源目录盘点、Rust转换、按月审核并移动发布。"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import shutil
import subprocess
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import pyarrow.parquet as pq

from .zhongtai_sh_history import KINDS, Batch, atomic_json, iso


@dataclass(frozen=True)
class SourceDay:
    path: Path
    name: str
    alternatives: tuple[str, ...] = ()

    def __str__(self):
        return str(self.path)


def inventory(sources: list[Path], start: str, end: str,
              duplicate_source: str = "error") -> list[SourceDay]:
    """识别YYYY/MM/DD、YYYY/MMDD、YYYY/YYYYMMDD；重复日期拒绝静默择一。"""
    if duplicate_source not in {"error", "first"}:
        raise ValueError("未知重复日期策略")
    found = {}
    for root in sources:
        if not root.is_dir():
            raise ValueError(f'原始目录不存在：{root}')
        for year in sorted(root.iterdir()):
            if not year.is_dir() or not year.name.isdigit() or len(year.name) != 4:
                continue
            for part in sorted(year.iterdir()):
                if not part.is_dir():
                    continue
                if len(part.name) == 2 and part.name.isdigit():
                    candidates = [(p, year.name + part.name + p.name)
                                  for p in sorted(part.iterdir()) if p.is_dir()]
                elif part.name.isdigit() and len(part.name) in (4, 8):
                    candidates = [(part, year.name + part.name if len(part.name) == 4
                                   else part.name)]
                else:
                    raise ValueError(f'未知日期目录：{part}')
                for path, day in candidates:
                    if len(day) != 8 or day[:4] != year.name:
                        raise ValueError(f'年份或日期目录错误：{path}')
                    key = iso(day)
                    if not start <= key <= end:
                        continue
                    if day in found:
                        old = found[day]
                        if duplicate_source == 'error':
                            raise ValueError(f'日期重复：{day} {old.path} {path}')
                        found[day] = SourceDay(old.path, day, old.alternatives + (str(path),))
                        continue
                    found[day] = SourceDay(path.resolve(), day)
    if not found:
        raise ValueError('指定范围没有原始日期')
    return [found[k] for k in sorted(found)]


def check_memory_budget(workers: int, memory_mib: int,
                        meminfo: Path = Path('/proc/meminfo'), pool_mib: int | None = None) -> None:
    """启动预检，不能替代运行期限额；每worker额外预留2GiB解压/输出空间。"""
    values = {key: int(value.split()[0]) for key, value in
              (line.split(':', 1) for line in meminfo.read_text().splitlines())}
    budget_kib = (pool_mib if pool_mib is not None else workers * (memory_mib + 2048)) * 1024
    total_ratio, available_ratio = (8, 9) if pool_mib is not None else (7, 8)
    available = min(values['MemTotal'] * total_ratio // 10,
                    values['MemAvailable'] * available_ratio // 10)
    if budget_kib > available:
        raise ValueError('内存模式并发预算过大：请减少workers或memory-mib，保留系统内存余量')


class ShenzhenBatch(Batch):
    scanner_key = 'zhongtai_l2_sz'

    def __init__(self, args, api=None):
        super().__init__(args, api)
        sources = [str(p.resolve()) for p in args.sources]
        if self.state.get('sources', sources) != sources:
            raise ValueError('续跑原始目录清单与原批次不一致')
        self.state['sources'] = sources
        self.state['sort_buffer_mib'] = getattr(args, 'sort_buffer_mib', 256)
        self.state['memory_mib'] = getattr(args, 'memory_mib', None)
        policy = args.duplicate_source
        if self.state.get('duplicate_source', policy) != policy:
            raise ValueError('续跑重复日期策略不一致')
        self.state['duplicate_source'] = policy
        scratch = getattr(args, 'scratch_root', None)
        self.scratch = scratch.resolve() if scratch else None
        previous = self.state.get('scratch_root')
        if previous and previous != str(self.scratch):
            raise ValueError('续跑必须保留原scratch-root，避免遗失SSD待发布文件')
        self.memory_pool = getattr(args, 'memory_pool_mib', None)
        self.memory_condition = threading.Condition()
        self.memory_reserved = 0
        self.memory_initial = (getattr(args, 'memory_start_mib', None)
                               or getattr(args, 'memory_mib', None))
        if self.memory_pool:
            self.memory_initial = max(self.memory_initial,
                                      self.state.get('adaptive_memory_mib', self.memory_initial))
            if not 1 <= self.memory_initial <= args.memory_mib < self.memory_pool - 2047:
                raise ValueError('共享内存预算无法容纳单日上限及2GiB余量')
        self.state['memory_pool_mib'] = self.memory_pool
        self.copy_lock = threading.Lock()
        self.space_lock = threading.Lock()
        self.reserved = 0
        if self.scratch:
            for path in [self.root, args.data_root.resolve(), *args.sources]:
                if self.scratch.is_relative_to(path) or path.is_relative_to(self.scratch):
                    raise ValueError('临时目录不能与原始目录、数据根或工作目录互相包含')
            # 必须显式预建目录，防止挂载丢失时偷偷在系统盘创建。
            if not self.scratch.is_dir():
                raise ValueError('scratch-root必须是已存在的独立临时目录')
            owner = self.scratch / 'owner.json'
            expected = {'work_root': str(self.root)}
            if owner.exists():
                if json.loads(owner.read_text()) != expected:
                    raise ValueError('scratch-root已属于其他批次')
            elif any(self.scratch.iterdir()):
                raise ValueError('scratch-root非空且没有批次归属记录')
            else:
                atomic_json(owner, expected)
            self.state['scratch_root'] = str(self.scratch)

    @contextmanager
    def scratch_space(self):
        reserve = getattr(self.args, 'scratch_day_reserve_gib', 64) * 1024**3
        minimum = getattr(self.args, 'scratch_min_free_gib', 200) * 1024**3
        with self.space_lock:
            if shutil.disk_usage(self.scratch).free < minimum + self.reserved + reserve:
                raise RuntimeError('SSD剩余空间不足以预留下一日期，停止接新任务')
            self.reserved += reserve
        try:
            yield
        finally:
            with self.space_lock:
                self.reserved -= reserve

    def prepare_day(self, source, published):
        if not self.scratch:
            return super().prepare_day(source, published)
        day = source.name
        month = self.root / day[:6]
        needed = any(iso(day) not in published[k]
                     and not (month / k / day / f'l2_depth_{k}.parquet').is_file()
                     for k in ('stock', 'etf'))
        completed = month / 'converted' / day
        if needed and not completed.exists():
            if (completed.parent / f'.{day}.partial').exists():
                raise ValueError('HDD存在中断的.partial，请人工检查；不自动重跑失败日期')
            scratch_month = self.scratch / day[:6]
            scratch_day = scratch_month / day
            with self.scratch_space():
                if not scratch_day.exists():
                    if (scratch_month / f'.{day}.partial').exists():
                        raise ValueError('SSD存在中断的.partial，请人工检查后再重试')
                    scratch_month.mkdir(parents=True, exist_ok=True)
                    self.save('converting', current_date=iso(day), scratch_root=str(self.scratch))
                    logs = self.root / 'logs'
                    logs.mkdir(exist_ok=True)
                    result = self.run_converter(source, scratch_month, logs / f'{day}.log')
                    if result.returncode < 0:
                        raise RuntimeError(f'转换进程被信号终止：{result.returncode}')
                    if result.returncode:
                        raise ValueError(f'转换失败（退出码{result.returncode}），见logs/{day}.log')
                self.validate_completed(scratch_day, day)
                with self.copy_lock:
                    self.copy_completed(scratch_day, completed, day)
        super().prepare_day(source, published)
        if completed.exists() and not any(completed.glob('*.parquet')):
            self.finish_completed(completed, day)
        if getattr(self.args, 'defer_review', False):
            with self.copy_lock:
                self.cleanup_staged(day)

    @contextmanager
    def memory_slot(self, day, requested=None):
        if not self.memory_pool:
            yield None
            return
        with self.memory_condition:
            # 等待时重新读取自适应下限，防止其他日期超限后仍启动旧小预算。
            while True:
                limit = max(requested or 0, self.memory_initial)
                reserved = limit + 2048
                if self.memory_reserved + reserved <= self.memory_pool:
                    self.memory_reserved += reserved
                    self.save('converting', memory_reserved_mib=self.memory_reserved,
                              admitted_date=iso(day), admitted_memory_mib=limit)
                    break
                self.memory_condition.wait()
        try:
            yield limit
        finally:
            with self.memory_condition:
                self.memory_reserved -= reserved
                self.save('converting', memory_reserved_mib=self.memory_reserved)
                self.memory_condition.notify_all()

    def run_converter(self, source, scratch_month, log):
        for attempt in range(2):
            with self.memory_slot(source.name) as limit:
                command = self.converter_command(source, scratch_month)
                if limit is not None:
                    command = [*command[:-1], str(limit)]
                with log.open('a') as stream:
                    result = subprocess.run(command, stdout=stream, stderr=subprocess.STDOUT,
                                            check=False)
            partial = scratch_month / f'.{source.name}.partial'
            error = partial / 'error.txt'
            if (attempt or not self.memory_pool or result.returncode <= 0
                    or limit >= self.args.memory_mib or not error.is_file()
                    or '内存排序工作区预算不足' not in error.read_text()
                    or sorted(p.name for p in partial.iterdir()) != ['error.txt']):
                return result
            # 只重试本次明确的工作区不足；信号终止/业务错误/已有Parquet均不自动重跑。
            with self.memory_condition:
                self.memory_initial = self.args.memory_mib
                self.save('converting', adaptive_memory_mib=self.memory_initial,
                          memory_retry_date=iso(source.name))
                self.memory_condition.notify_all()
            archive = self.scratch / 'memory-retries' / source.name
            archive.mkdir(parents=True, exist_ok=True)
            partial.rename(archive / f'{time.time_ns()}-{limit}MiB')
        raise AssertionError('unreachable')

    def copy_completed(self, source, target, day):
        """只复制最终小得多的成品；中断复制可重做，转换半成品不自动清除。"""
        files = [source / f'l2_depth_{k}.parquet' for k in ('stock', 'etf')]
        size = sum(p.stat().st_size for p in files)
        if shutil.disk_usage(self.root).free < self.args.min_free_gib * 1024**3 + size:
            raise RuntimeError('HDD空间不足，保留SSD成品并停止批次')
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.parent / f'.{day}.copying'
        owner = {'source': str(source), 'date': day}
        if temporary.exists():
            if json.loads((temporary / 'owner.json').read_text()) != owner:
                raise RuntimeError('复制暂存目录归属不一致')
        else:
            temporary.mkdir()
            atomic_json(temporary / 'owner.json', owner)
        self.save('copying', current_date=iso(day), bytes=size)
        receipt = {**owner, 'files': {}}
        for path in files:
            dest = temporary / path.name
            digest = hashlib.sha256()
            before = path.stat()
            with path.open('rb') as reader, dest.open('wb') as writer:
                while block := reader.read(8 * 1024**2):
                    digest.update(block)
                    writer.write(block)
                writer.flush()
                os.fsync(writer.fileno())
            after = path.stat()
            if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                raise RuntimeError('复制时SSD文件发生变化，拒绝入库')
            if dest.stat().st_size != before.st_size or file_digest(dest) != digest.hexdigest():
                raise RuntimeError('跨盘复制校验失败，保留SSD源文件')
            receipt['files'][path.name] = {'size': before.st_size, 'sha256': digest.hexdigest()}
        atomic_json(temporary / 'review.json', json.loads((source / 'review.json').read_text()))
        atomic_json(temporary / 'transfer.json', receipt)
        self.validate_completed(temporary, day)
        temporary.rename(target)
        sync_directory(target.parent)

    def cleanup_staged(self, day):
        """延后审核时只删除有完整、持久化HDD副本的NVMe成品。"""
        if not self.scratch:
            return
        source = self.scratch / day[:6] / day
        receipt_path = self.root / 'transfers' / f'{day}.json'
        if not source.exists() or not receipt_path.exists():
            return
        receipt = json.loads(receipt_path.read_text())
        names = {f'l2_depth_{k}.parquet' for k in KINDS}
        if receipt.get('source') != str(source) or set(receipt.get('files', {})) != names:
            raise RuntimeError('暂存清理凭据不一致，保留NVMe成品')
        allowed = names | {'review.json'}
        if source.is_symlink() or any(p.is_symlink() or p.name not in allowed
                                     for p in source.iterdir()):
            raise RuntimeError('NVMe目录存在未知文件，拒绝清理')
        for kind in KINDS:
            name = f'l2_depth_{kind}.parquet'
            expected = receipt['files'][name]
            dest = self.root / day[:6] / kind / day / name
            if not dest.exists():
                dest = self.root / day[:6] / 'retained' / day / name
            if not dest.exists():
                # 切换时可能一侧已发布、另一侧仍暂存；核对正式文件而非重新转换。
                entries = self.api.call(
                    f'/catalog/partitions?dataset_id={self.dataset_id(kind)}')
                entry = next((e for e in entries if e['partition_key'] == iso(day)), None)
                if entry:
                    dest = self.args.data_root / entry['file_path']
            if (not dest.resolve().is_relative_to(self.args.data_root.resolve())
                    or not dest.is_file()
                    or dest.stat().st_size != expected['size']
                    or file_digest(dest) != expected['sha256']):
                raise RuntimeError('HDD暂存文件缺失或校验不符，保留NVMe成品')
            local = source / name
            if local.exists() and file_digest(local) != expected['sha256']:
                raise RuntimeError('NVMe成品已改变，拒绝清理')
            # 跨盘复制已fsync文件；确保拆分后的目录项和凭据也持久化。
            for directory in (dest.parent, dest.parent.parent, dest.parent.parent.parent):
                sync_directory(directory)
        for directory in (self.root / 'reports', self.root / 'transfers', self.root):
            sync_directory(directory)
        for name in allowed:
            (source / name).unlink(missing_ok=True)
        source.rmdir()
        sync_directory(source.parent)
        self.save('scratch_staged_cleaned', current_date=iso(day))

    def exclude_verified_closed_days(self, days):
        # 只列入已核实休市且两份原始盘口文件为空的日期，不按空包推断休市。
        result = []
        for source in days:
            if source.name != '20150903':
                result.append(source)
                continue
            evidence = []
            for table in ('SNAPSHOT', 'SNAPSHOTDW'):
                candidates = sorted(source.path.glob(f'SZL2_{table}_{source.name}.7z*'))
                if (len(candidates) != 1 or candidates[0].name not in {
                        f'SZL2_{table}_{source.name}.7z',
                        f'SZL2_{table}_{source.name}.7z.001'}):
                    raise ValueError('休市空包验证需要唯一完整原始包')
                path = candidates[0]
                with subprocess.Popen(['7z', 'x', '-so', '-pcninfo', str(path)],
                                      stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
                    if process.stdout.read(1):
                        process.kill()
                        raise ValueError('已核实休市日期存在非空数据，拒绝跳过')
                    if process.wait() != 0:
                        raise ValueError('休市原始包完整性校验失败，拒绝跳过')
                evidence.append({'file': str(path), 'sha256': file_digest(path), 'rows': 0})
            self.state.setdefault('skipped_dates', {})[source.name] = {
                'reason': 'verified_market_closed', 'inputs': evidence,
                'reference': 'https://politics.people.com.cn/n/2015/0721/c70731-27339846.html',
            }
            self.state['failures'].pop(source.name, None)
            self.save('verified_closed_date_skipped', current_date=iso(source.name))
        return result

    def run(self, days):
        days = self.exclude_verified_closed_days(days)
        if not days:
            self.save('completed', phase='finished', missing={k: [] for k in KINDS})
            return
        if not getattr(self.args, 'defer_review', False):
            return super().run(days)
        self.save('running', total_dates=len(days), first=iso(days[0].name),
                  last=iso(days[-1].name), workers=self.args.workers, active_dates=[],
                  review_mode='after_conversion', phase='conversion')
        months = sorted({day.name[:6] for day in days})
        # 切换/续跑先认领已有导入，不与正在移动的文件竞争；不创建新导入任务。
        for month in months:
            self.check_stop()
            for kind in KINDS:
                self.recover_jobs(month, kind)
            self.cleanup_published(month)
        published = {k: self.published(k) for k in KINDS}
        # 全日期共用动态worker池，不在月底停下来等待审核。
        self.prepare_month(days, published)
        self.check_stop()
        ready = getattr(self.args, 'review_ready_file', None)
        if ready and not ready.is_file():
            self.save('waiting_reviewer', phase='waiting_review', review_ready_file=str(ready))
            while not ready.is_file():
                self.check_stop()
                time.sleep(self.args.poll_seconds)
        self.check_stop()
        self.save('conversion_finished', phase='review')
        for month in months:
            self.check_stop()
            for kind in KINDS:
                self.import_month(month, kind)
        published = {k: self.published(k) for k in KINDS}
        missing = {k: [iso(p.name) for p in days if iso(p.name) not in published[k]]
                   for k in KINDS}
        self.save('finished_with_gaps' if any(missing.values()) else 'completed',
                  phase='finished', missing=missing)

    def cleanup_published(self, month):
        if not self.scratch:
            return
        directory = self.scratch / month
        if not directory.exists():
            return
        entries = {}
        for kind in ('stock', 'etf'):
            entries[kind] = {e['partition_key']: e for e in self.api.call(
                f'/catalog/partitions?dataset_id={self.dataset_id(kind)}')}
        for day in sorted(directory.iterdir()):
            receipt_path = self.root / 'transfers' / f'{day.name}.json'
            if not day.name.isdigit() or len(day.name) != 8 or not receipt_path.exists():
                continue
            receipt = json.loads(receipt_path.read_text())
            if receipt['source'] != str(day):
                raise RuntimeError('SSD清理凭据路径不一致')
            # 必须两侧都已发布，且正式文件与复制凭据完全一致；其他任务的同日覆盖不算成功。
            if any(iso(day.name) not in entries[k] for k in ('stock', 'etf')):
                continue
            for kind in ('stock', 'etf'):
                entry = entries[kind][iso(day.name)]
                final = (self.args.data_root / entry['file_path']).resolve()
                expected = receipt['files'][f'l2_depth_{kind}.parquet']
                if (not final.is_relative_to(self.args.data_root.resolve())
                        or final.stat().st_size != expected['size']
                        or file_digest(final) != expected['sha256']):
                    raise RuntimeError('正式文件与SSD复制凭据不符，拒绝清理')
            allowed = {'review.json', 'l2_depth_stock.parquet', 'l2_depth_etf.parquet'}
            if any(p.name not in allowed or p.is_symlink() for p in day.iterdir()):
                raise RuntimeError('SSD日期目录存在未知文件，拒绝清理')
            for name, expected in receipt['files'].items():
                local = day / name
                if local.exists() and file_digest(local) != expected['sha256']:
                    raise RuntimeError('SSD成品已改变，拒绝清理')
            for name in allowed:
                (day / name).unlink(missing_ok=True)
            day.rmdir()
            self.save('scratch_cleaned', current_date=iso(day.name))

    def import_month(self, month, kind):
        super().import_month(month, kind)
        if kind == 'etf':
            self.cleanup_published(month)


    def dataset_id(self, kind):
        return f'zhongtai.cn.{kind}.l2_depth.sz'

    def converter_command(self, source, converted):
        command = [str(self.args.converter), str(source.path), source.name, str(converted)]
        memory = getattr(self.args, 'memory_mib', None)
        if memory is not None:
            return [*command, '--memory-mib', str(memory)]
        buffer = getattr(self.args, 'sort_buffer_mib', None)
        if buffer is not None:
            command.append(str(buffer))
        return command

    def validate_completed(self, completed, day):
        report_path = completed / 'review.json'
        if not report_path.exists():
            report_path = self.root / 'reports' / f'{day}.json'
        report = json.loads(report_path.read_text())
        if report.get('trade_date') != day or report.get('schema_version') != 3:
            raise ValueError('转换报告日期/版本不符，拒绝复用旧样本')
        if report.get('kinds') != ['stock', 'etf']:
            raise ValueError('转换报告品种错误')
        for i, kind in enumerate(report['kinds']):
            path = completed / f'l2_depth_{kind}.parquet'
            # 前次拆分中断时一侧可能已移动；缺失侧由基础编排的needed判断。
            if path.exists():
                reader = pq.ParquetFile(path)
                if reader.metadata.num_rows != report['output_rows'][i]:
                    raise ValueError('转换报告与文件行数不一致')
                if len(reader.schema_arrow) != 102 or 'record_no' not in reader.schema_arrow.names:
                    raise ValueError('转换文件不是正式102列格式')

    def finish_completed(self, completed, day):
        reports = self.root / 'reports'
        reports.mkdir(exist_ok=True)
        report = completed / 'review.json'
        target = reports / f'{day}.json'
        if target.exists():
            if report.exists() and target.read_bytes() != report.read_bytes():
                raise ValueError('已有转换报告不同，拒绝覆盖')
            report.unlink(missing_ok=True)
        else:
            report.rename(target)
        transfer = completed / 'transfer.json'
        if transfer.exists():
            receipts = self.root / 'transfers'
            receipts.mkdir(exist_ok=True)
            destination = receipts / f'{day}.json'
            if destination.exists() and destination.read_bytes() != transfer.read_bytes():
                raise RuntimeError('已有跨盘复制凭据不同，拒绝覆盖')
            transfer.replace(destination)
        (completed / 'owner.json').unlink(missing_ok=True)
        completed.rmdir()


def file_digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def sync_directory(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, action='append', required=True)
    parser.add_argument('--duplicate-source', choices=('error', 'first'), default='error',
                        help='重复日期默认拒绝；first明确采用第一个source并记录备用路径')
    parser.add_argument('--data-root', type=Path, required=True)
    parser.add_argument('--work-root', type=Path, required=True)
    parser.add_argument('--scratch-root', type=Path,
                        help='已预建的独立SSD转换目录；省略保持原HDD流程')
    parser.add_argument('--scratch-min-free-gib', type=int, default=200)
    parser.add_argument('--scratch-day-reserve-gib', type=int, default=64)
    parser.add_argument('--converter', type=Path, required=True)
    parser.add_argument('--api-url', default='http://127.0.0.1:5173/api/v1')
    parser.add_argument('--start', default='1900-01-01')
    parser.add_argument('--end', default='2099-12-31')
    parser.add_argument('--workers', type=int, choices=(1, 2, 3, 4, 6, 8, 10), default=1)
    parser.add_argument('--memory-mib', type=int,
                        help='全内存模式每worker文本/索引预算MiB；不生成中间TSV，另需解压和输出内存')
    parser.add_argument('--memory-pool-mib', type=int,
                        help='所有转换共享的内存预算，包含每worker额外2GiB')
    parser.add_argument('--memory-start-mib', type=int,
                        help='共享预算下的单日初始工作区；不足时最多按memory-mib重试一次')
    parser.add_argument('--sort-buffer-mib', type=int, default=256,
                        help='每个worker的排序缓冲MiB；总预算=workers乘此值，另留系统内存')
    parser.add_argument('--min-free-gib', type=int, default=300)
    parser.add_argument('--poll-seconds', type=float, default=5)
    parser.add_argument('--defer-review', action='store_true',
                        help='先转换全部日期并校验暂存到HDD，再按月审核入库；释放已校验的NVMe副本')
    parser.add_argument('--review-ready-file', type=Path,
                        help='与defer-review配合：转换结束后等部署就绪标记，再启动审核')
    parser.add_argument('--run', action='store_true')
    args = parser.parse_args()
    if args.memory_pool_mib is not None:
        if (args.memory_mib is None or not args.scratch_root
                or args.memory_pool_mib < args.memory_mib + 2048):
            parser.error('共享预算需要scratch-root、memory-mib且至少容纳单日上限加2GiB')
        if args.memory_start_mib is not None and not 1 <= args.memory_start_mib <= args.memory_mib:
            parser.error('初始工作区必须大于0且不超过memory-mib')
    elif args.memory_start_mib is not None:
        parser.error('memory-start-mib必须与memory-pool-mib一起使用')
    if args.memory_mib is not None and not 1 <= args.memory_mib <= 65536:
        parser.error('memory-mib必须为1至65536')
    if not 1 <= args.sort_buffer_mib <= 65536:
        parser.error('sort-buffer-mib必须为1至65536')
    if args.review_ready_file and not args.defer_review:
        parser.error("review-ready-file必须与defer-review一起使用")
    args.sources = [p.resolve() for p in args.source]
    args.source = args.sources[0]  # 与通用批次状态配置兼容；完整来源另存sources。
    for key in ('data_root', 'work_root', 'converter'):
        setattr(args, key, getattr(args, key).resolve())
    if not args.work_root.is_relative_to(args.data_root / 'imports'):
        parser.error('工作目录必须位于数据根imports下')
    if any(args.work_root.is_relative_to(p) or p.is_relative_to(args.work_root)
           for p in args.sources):
        parser.error('原始目录与工作目录不能包含彼此')
    if (min(args.min_free_gib, args.scratch_min_free_gib, args.scratch_day_reserve_gib) < 1
            or args.poll_seconds <= 0):
        parser.error('空间阈值和轮询间隔必须大于零')
    days = inventory(args.sources, iso(args.start), iso(args.end), args.duplicate_source)
    listing = [{'date': p.name, 'source': str(p), 'alternatives': list(p.alternatives)}
               for p in days]
    if not args.run:
        print(json.dumps({'dates': len(days), 'first': days[0].name,
                          'last': days[-1].name, 'inventory': listing}, ensure_ascii=False))
        return
    if args.memory_mib is not None:
        check_memory_budget(args.workers, args.memory_mib, pool_mib=args.memory_pool_mib)
    args.work_root.mkdir(parents=True, exist_ok=True)
    with (args.work_root / 'batch.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        batch = ShenzhenBatch(args)
        atomic_json(batch.root / 'inventory.json', listing)
        try:
            batch.run(days)
        except InterruptedError:
            batch.save('paused')
        except Exception as error:
            batch.save('stopped', error=str(error))
            raise


if __name__ == '__main__':
    main()
