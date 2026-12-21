"""本地读取清单：短锁内固定Catalog快照，硬链接不复制数据内容。"""
from __future__ import annotations

import json
import operator
import os
import re
import shutil
import threading
import time
from datetime import date
from pathlib import Path
from uuid import uuid4

import pyarrow as pa
import pyarrow.dataset as ds
import pyarrow.fs as fs
import pyarrow.parquet as pq
from sqlalchemy import select

from .models import CatalogPartition, Dataset
from .publishing.service import catalog_write_lock
from .storage import (
    MissingCatalogFilesError,
    _glob_regex,
    _key_predicate,
    _selected_columns,
    _split_filters,
    _time_filters,
)

LEASE_SECONDS = 600


def _root(data_root: Path) -> Path:
    return data_root / '.local_reads'


def _lease_dir(data_root: Path, lease_id: str) -> Path:
    if not re.fullmatch(r'[0-9a-f]{32}', lease_id):
        raise ValueError('无效的本地读取租约ID')
    return _root(data_root) / lease_id


def cleanup_expired(data_root: Path) -> None:
    with catalog_write_lock():
        for directory in _root(data_root).glob('*'):
            if not directory.is_dir():
                continue
            metadata = directory / 'lease.json'
            try:
                expired = json.loads(metadata.read_text())['expires_at'] <= time.time()
            except (OSError, ValueError, KeyError):
                # 创建失败/进程中断的目录也在期限后清除，不删除刚创建的目录。
                expired = directory.stat().st_mtime + LEASE_SECONDS <= time.time()
            if expired:
                shutil.rmtree(directory)


def active_datasets(data_root: Path) -> set[str]:
    with catalog_write_lock():
        cleanup_expired(data_root)
        result = set()
        for metadata in _root(data_root).glob('*/lease.json'):
            result.add(json.loads(metadata.read_text())['dataset_id'])
        return result


def renew_lease(data_root: Path, lease_id: str) -> dict:
    with catalog_write_lock():
        directory = _lease_dir(data_root, lease_id)
        metadata = directory / 'lease.json'
        if not metadata.is_file():
            raise FileNotFoundError('本地读取租约不存在或已过期')
        document = json.loads(metadata.read_text())
        if document['expires_at'] <= time.time():
            shutil.rmtree(directory)
            raise FileNotFoundError('本地读取租约已过期，请重新读取')
        document['expires_at'] = time.time() + LEASE_SECONDS
        temporary = directory / 'lease.tmp'
        temporary.write_text(json.dumps(document))
        os.replace(temporary, metadata)
        return document


def release_lease(data_root: Path, lease_id: str) -> None:
    with catalog_write_lock():
        directory = _lease_dir(data_root, lease_id)
        if directory.exists():
            shutil.rmtree(directory)


class LeaseCleaner:
    def __init__(self, data_root: Path):
        self.root = data_root
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run, name='local-read-cleaner', daemon=True)

    def _run(self):
        while not self.stop.wait(60):
            cleanup_expired(self.root)

    def start(self):
        cleanup_expired(self.root)
        self.thread.start()

    def shutdown(self):
        self.stop.set()
        self.thread.join()


def _text(value):
    if hasattr(value, 'isoformat'):
        return value.isoformat()
    if isinstance(value, bool):
        return str(value).lower()
    return str(value)


def create_local_plan(session, data_root, dataset_id, filters, columns, start, end,
                      time_field, time_start, time_end):
    """同锁覆盖Catalog读与硬链接创建；锁外只读取已固定的文件footer。"""
    lease_id = uuid4().hex
    directory = _lease_dir(data_root, lease_id)
    try:
        with catalog_write_lock():
            cleanup_expired(data_root)
            session.rollback()  # 不沿用请求早期可能取得的旧SQLite快照。
            dataset = session.get(Dataset, dataset_id)
            if dataset is None:
                raise KeyError(dataset_id)
            schema = next(s for s in dataset.schemas if s.version == dataset.current_schema_version)
            selected = _selected_columns(schema, columns)
            times = _time_filters(schema, time_field, time_start, time_end)
            unknown = set(filters) - set(schema.primary_key_fields)
            if unknown:
                raise ValueError('只能按主键字段筛选')
            exact, wildcards = _split_filters(filters)
            partition_field = (dataset.storage_policy or {}).get('logical_partition_field')
            if partition_field and not filters and start is None and end is None:
                raise ValueError('分区数据读取必须指定日期范围或主键')
            if start is not None and end is not None and start > end:
                raise ValueError('开始日期不能晚于结束日期')
            query = select(CatalogPartition).where(CatalogPartition.dataset_id == dataset_id)
            if start is not None:
                query = query.where(CatalogPartition.partition_key >= start.isoformat())
            if end is not None:
                query = query.where(CatalogPartition.partition_key <= end.isoformat())
            by_file = {}
            for partition in session.scalars(query):
                by_file.setdefault(partition.file_path, set()).add(partition.partition_key)
            if not by_file:
                raise ValueError('数据集尚无已发布数据')
            directory.mkdir(parents=True)
            pinned = []
            for index, path in enumerate(sorted(by_file)):
                source = (data_root / path).resolve()
                if not source.is_relative_to(data_root.resolve()):
                    raise ValueError('Catalog文件不在数据根目录内')
                if not source.is_file():
                    raise MissingCatalogFilesError([path])
                target = directory / f'{index}.parquet'
                os.link(source, target)  # 不允许退化为整文件copy。
                pinned.append((target, by_file[path]))
            metadata = {'lease_id': lease_id, 'dataset_id': dataset_id,
                        'expires_at': time.time() + LEASE_SECONDS}
            (directory / 'lease.json').write_text(json.dumps(metadata))
        files = []
        for path, keys in pinned:
            physical = pq.read_schema(path)
            if selected is None:
                selected = physical.names
            predicates = []
            if partition_field:
                dtype = physical.field(partition_field).type
                values = [date.fromisoformat(k) for k in sorted(keys)] if pa.types.is_date(dtype) \
                    else sorted(keys)
                predicates.append((partition_field, 'in', values))
            predicates.extend(
                _key_predicate(k, v, physical.field(k).type) for k, v in exact.items()
            )
            predicates.extend(times)
            expression = None
            serialized = []
            for name, op, value in predicates:
                field = ds.field(name)
                expr = field.isin(value) if op == 'in' else {
                    '=': operator.eq, '>=': operator.ge, '<': operator.lt,
                }[op](field, value)
                expression = expr if expression is None else expression & expr
                serialized.append({'field': name, 'op': op,
                                   'values': [_text(v) for v in value] if op == 'in'
                                   else [_text(value)]})
            fragment = ds.ParquetFileFormat().make_fragment(
                str(path), filesystem=fs.LocalFileSystem()
            )
            groups = [g.id for f in fragment.split_by_row_group(filter=expression, schema=physical)
                      for g in f.row_groups]
            for name, pattern in wildcards.items():
                if not pa.types.is_string(physical.field(name).type):
                    raise ValueError(f'通配符只支持字符串主键：{name}')
                serialized.append({'field': name, 'op': 'regex', 'values': [_glob_regex(pattern)]})
            files.append({'path': path.relative_to(data_root).as_posix(),
                          'size_bytes': path.stat().st_size,
                          'row_groups': groups, 'predicates': serialized})
        renew_lease(data_root, lease_id)
        return {'version': 1, 'lease_id': lease_id, 'lease_seconds': LEASE_SECONDS,
                'columns': selected, 'files': files}
    except Exception:
        release_lease(data_root, lease_id)
        raise
