"""深市历史盘口批处理：多源目录盘点、Rust转换、按月审核并移动发布。"""
from __future__ import annotations

import argparse
import fcntl
import json
from dataclasses import dataclass
from pathlib import Path

import pyarrow.parquet as pq

from .zhongtai_sh_history import Batch, atomic_json, iso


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


class ShenzhenBatch(Batch):
    scanner_key = 'zhongtai_l2_sz'

    def __init__(self, args, api=None):
        super().__init__(args, api)
        sources = [str(p.resolve()) for p in args.sources]
        if self.state.get('sources', sources) != sources:
            raise ValueError('续跑原始目录清单与原批次不一致')
        self.state['sources'] = sources
        policy = args.duplicate_source
        if self.state.get('duplicate_source', policy) != policy:
            raise ValueError('续跑重复日期策略不一致')
        self.state['duplicate_source'] = policy

    def dataset_id(self, kind):
        return f'zhongtai.cn.{kind}.l2_depth.sz'

    def converter_command(self, source, converted):
        return [str(self.args.converter), str(source.path), source.name, str(converted)]

    def validate_completed(self, completed, day):
        report = json.loads((completed / 'review.json').read_text())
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
            if target.read_bytes() != report.read_bytes():
                raise ValueError('已有转换报告不同，拒绝覆盖')
            report.unlink()
        else:
            report.rename(target)
        completed.rmdir()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, action='append', required=True)
    parser.add_argument('--duplicate-source', choices=('error', 'first'), default='error',
                        help='重复日期默认拒绝；first明确采用第一个source并记录备用路径')
    parser.add_argument('--data-root', type=Path, required=True)
    parser.add_argument('--work-root', type=Path, required=True)
    parser.add_argument('--converter', type=Path, required=True)
    parser.add_argument('--api-url', default='http://127.0.0.1:5173/api/v1')
    parser.add_argument('--start', default='1900-01-01')
    parser.add_argument('--end', default='2099-12-31')
    parser.add_argument('--workers', type=int, choices=(1, 2, 4, 8, 10), default=1)
    parser.add_argument('--min-free-gib', type=int, default=300)
    parser.add_argument('--poll-seconds', type=float, default=5)
    parser.add_argument('--run', action='store_true')
    args = parser.parse_args()
    args.sources = [p.resolve() for p in args.source]
    args.source = args.sources[0]  # 与通用批次状态配置兼容；完整来源另存sources。
    for key in ('data_root', 'work_root', 'converter'):
        setattr(args, key, getattr(args, key).resolve())
    if not args.work_root.is_relative_to(args.data_root / 'imports'):
        parser.error('工作目录必须位于数据根imports下')
    if any(args.work_root.is_relative_to(p) or p.is_relative_to(args.work_root)
           for p in args.sources):
        parser.error('原始目录与工作目录不能包含彼此')
    if args.min_free_gib < 1 or args.poll_seconds <= 0:
        parser.error('空间阈值和轮询间隔必须大于零')
    days = inventory(args.sources, iso(args.start), iso(args.end), args.duplicate_source)
    listing = [{'date': p.name, 'source': str(p), 'alternatives': list(p.alternatives)}
               for p in days]
    if not args.run:
        print(json.dumps({'dates': len(days), 'first': days[0].name,
                          'last': days[-1].name, 'inventory': listing}, ensure_ascii=False))
        return
    batch = ShenzhenBatch(args)
    with (batch.root / 'batch.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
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
