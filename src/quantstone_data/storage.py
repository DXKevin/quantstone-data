"""数据读取与文件合并：读取时按文件分组，合并时减少小文件数量。"""

from __future__ import annotations

import hashlib
import os
import re
from collections import Counter
from datetime import date, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.csv as pacsv
import pyarrow.parquet as pq
from sqlalchemy import select
from sqlalchemy.orm import Session

from .field_types import arrow_type, normalize_value
from .file_cleanup import remove_empty_parent_directories
from .models import CatalogFile, CatalogPartition, Dataset
from .publishing.catalog_writer import upsert_file
from .publishing.service import catalog_write_lock


class MissingCatalogFilesError(RuntimeError):
    def __init__(self, paths: list[str]) -> None:
        self.paths = paths
        super().__init__("Catalog 指向的文件缺失：" + "；".join(paths))


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while chunk := source.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def read_dataset_rows(
    session: Session,
    data_root: Path,
    dataset_id: str,
    start: date | None = None,
    end: date | None = None,
    limit: int = 1000,
    primary_key_filters: dict[str, str | list[str]] | None = None,
    time_field: str | None = None,
    time_start: str | None = None,
    time_end: str | None = None,
    columns: list[str] | None = None,
) -> dict:
    dataset = session.get(Dataset, dataset_id)
    if dataset is None:
        raise KeyError(dataset_id)
    policy = dataset.storage_policy or {}
    partition_field = policy.get("logical_partition_field")
    schema_version = next(
        item for item in dataset.schemas if item.version == dataset.current_schema_version
    )
    selected_columns = _selected_columns(schema_version, columns)
    time_filters = _time_filters(schema_version, time_field, time_start, time_end)
    primary_keys = set(schema_version.primary_key_fields)
    filters = primary_key_filters or {}
    query_mode = bool(filters or time_filters) or start is not None or end is not None
    unknown_filters = set(filters) - primary_keys
    if unknown_filters:
        raise ValueError(f"只能按主键字段筛选：{', '.join(sorted(primary_keys))}")
    exact_filters, wildcard_filters = _split_filters(filters)

    query = select(CatalogPartition).where(CatalogPartition.dataset_id == dataset_id)
    if start is not None:
        query = query.where(CatalogPartition.partition_key >= start.isoformat())
    if end is not None:
        query = query.where(CatalogPartition.partition_key <= end.isoformat())
    partitions = list(session.scalars(query.order_by(CatalogPartition.partition_key)))

    by_file: dict[str, set[str]] = {}
    for item in partitions:
        by_file.setdefault(item.file_path, set()).add(item.partition_key)

    missing_files = sorted(path for path in by_file if not (data_root / path).is_file())
    if missing_files:
        raise MissingCatalogFilesError(missing_files)

    rows: list[dict] = []
    result_columns: list[str] = selected_columns or []
    files_read = 0
    matched_count = 0
    for path in sorted(by_file):
        file_path = data_root / path
        parquet_filters: list[tuple[str, str, object]] = []
        schema = pq.read_schema(file_path)
        if partition_field:
            if partition_field not in schema.names:
                raise ValueError(f"文件 {path} 缺少逻辑分区字段 {partition_field}")
            field_type = schema.field(partition_field).type
            wanted = sorted(by_file[path])
            filter_values = (
                [date.fromisoformat(value) for value in wanted]
                if pa.types.is_date(field_type)
                else wanted
            )
            parquet_filters.append((partition_field, "in", filter_values))
        for field_name, raw_value in exact_filters.items():
            if field_name not in schema.names:
                raise ValueError(f"文件 {path} 缺少主键字段 {field_name}")
            parquet_filters.append(
                _key_predicate(field_name, raw_value, schema.field(field_name).type)
            )
        parquet_filters.extend(time_filters)
        # 历史快照可能含数亿行，默认预览只需首批记录。
        if not partition_field and not query_mode:
            batches = pq.ParquetFile(file_path).iter_batches(
                batch_size=max(1, limit - len(rows)), columns=selected_columns
            )
            batch = next(batches, None)
            result_columns = selected_columns or schema.names
            files_read += 1
            if batch is not None:
                rows.extend(batch.to_pylist())
            if len(rows) >= limit:
                break
            continue
        table = pq.read_table(
            file_path, filters=parquet_filters or None,
            columns=_read_columns(selected_columns, wildcard_filters),
        )
        table = _apply_wildcard_filters(table, wildcard_filters)
        if selected_columns is not None:
            table = table.select(selected_columns)
        files_read += 1
        result_columns = table.column_names
        matched_count += table.num_rows
        remaining = limit - len(rows)
        if remaining > 0:
            rows.extend(table.slice(0, remaining).to_pylist())
        if not query_mode and len(rows) >= limit:
            break

    return {
        "dataset_id": dataset_id,
        "files_read": files_read,
        "row_count": min(len(rows), limit),
        "matched_count": matched_count if query_mode else None,
        "truncated": bool(query_mode and matched_count > limit),
        "filtered": query_mode,
        "columns": result_columns,
        "rows": rows[:limit],
    }


def _selected_columns(schema, columns: list[str] | None) -> list[str] | None:
    if columns is None:
        return None
    if not columns or any(not name for name in columns):
        raise ValueError("columns不能为空")
    if len(set(columns)) != len(columns):
        raise ValueError("columns不能包含重复字段")
    unknown = set(columns) - {field.name for field in schema.fields}
    if unknown:
        raise ValueError(f"字段不存在：{', '.join(sorted(unknown))}")
    return columns


def _split_filters(filters):
    exact, wildcard = {}, {}
    for name, value in filters.items():
        if isinstance(value, list):
            if not value or any(not item for item in value):
                raise ValueError(f"多值筛选不能为空：{name}")
            if any(_has_wildcard(item) for item in value):
                raise ValueError(f"多值筛选只支持精确值，通配符请使用单值筛选：{name}")
            exact[name] = value
        elif _has_wildcard(value):
            wildcard[name] = value
        else:
            exact[name] = value
    return exact, wildcard


def _key_predicate(name, value, field_type):
    try:
        if isinstance(value, list):
            values = [_coerce_filter_value(item, field_type) for item in value]
            pa.array(values, type=field_type)
            return name, "in", values
        converted = _coerce_filter_value(value, field_type)
        pa.scalar(converted, type=field_type)
        return name, "=", converted
    except (ValueError, OverflowError, pa.ArrowException) as error:
        raise ValueError(f"主键筛选值与字段类型不匹配：{name}") from error


def _read_columns(selected, wildcard_filters):
    # 精确/时间/分区谓词由Arrow读取器处理；仅通配符需要额外加载筛选列。
    if selected is None:
        return None
    return list(dict.fromkeys([*selected, *wildcard_filters]))


def _time_filters(schema, field, lower, upper):
    """按契约类型生成[left, right)谓词；不猜测供应商的整数时间编码。"""
    if lower is None and upper is None:
        if field is not None:
            raise ValueError("指定time_field时必须提供time_start或time_end")
        return []
    name = field or schema.time_field
    definition = next((f for f in schema.fields if f.name == name), None)
    if definition is None:
        raise ValueError("时间字段不存在，请用time_field指定契约中的字段")
    if definition.data_type not in {"timestamp", "int32", "int64"}:
        raise ValueError("时间范围仅支持timestamp或整数编码字段，请显式指定time_field")
    values = []
    for raw in (lower, upper):
        if raw is None:
            values.append(None)
            continue
        if definition.data_type == "timestamp" and not re.fullmatch(
            r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?", raw
        ):
            raise ValueError("时间边界须为无时区完整日期时间，最多6位小数秒")
        try:
            value = normalize_value(raw, definition.data_type)
            if value is None:
                raise ValueError("时间边界不能为空")
            pa.scalar(value, type=arrow_type(definition.data_type))
        except (ValueError, OverflowError, pa.ArrowException) as exc:
            raise ValueError(f"时间边界与字段类型不匹配：{name}") from exc
        values.append(value)
    left, right = values
    if left is not None and right is not None and left >= right:
        raise ValueError("time_start必须早于time_end（含开始、不含结束）")
    return [(name, op, value) for op, value in zip((">=", "<"), values, strict=True)
            if value is not None]


def _coerce_filter_value(value: str, field_type: pa.DataType) -> object:
    """把 URL 中的主键文本转换为 Parquet 字段类型。"""
    if pa.types.is_date(field_type):
        return date.fromisoformat(value)
    if pa.types.is_timestamp(field_type):
        return datetime.fromisoformat(value)
    if pa.types.is_integer(field_type):
        return int(value)
    if pa.types.is_floating(field_type):
        return float(value)
    if pa.types.is_boolean(field_type):
        normalized = value.strip().lower()
        if normalized not in {"true", "false", "1", "0"}:
            raise ValueError(f"布尔值必须是 true/false 或 1/0：{value}")
        return normalized in {"true", "1"}
    return value


def _has_wildcard(value: str) -> bool:
    return "*" in value or "?" in value


def _glob_regex(pattern: str) -> str:
    return "^" + re.escape(pattern).replace(r"\*", ".*").replace(r"\?", ".") + "$"


def _apply_wildcard_filters(
    table: pa.Table, filters: dict[str, str]
) -> pa.Table:
    """Apply glob-style string filters after Parquet exact/partition pruning."""
    if not filters:
        return table
    mask = pa.array([True] * table.num_rows)
    for field_name, pattern in filters.items():
        if field_name not in table.column_names:
            raise ValueError(f"文件缺少主键字段 {field_name}")
        column = table[field_name]
        if not pa.types.is_string(column.type) and not pa.types.is_large_string(column.type):
            raise ValueError(f"通配符只支持字符串主键：{field_name}")
        matched = pc.match_substring_regex(column, _glob_regex(pattern))
        mask = pc.and_(mask, pc.fill_null(matched, False))
    return table.filter(mask)


def export_dataset_rows(
    session: Session,
    data_root: Path,
    dataset_id: str,
    primary_key_filters: dict[str, str | list[str]],
    target: Path,
    file_format: str,
    start: date | None = None,
    end: date | None = None,
    time_field: str | None = None,
    time_start: str | None = None,
    time_end: str | None = None,
    columns: list[str] | None = None,
) -> dict:
    """把主键筛选出的完整结果写为临时 CSV 或 Parquet 文件。"""
    dataset = session.get(Dataset, dataset_id)
    if dataset is None:
        raise KeyError(dataset_id)
    schema_version = next(
        item for item in dataset.schemas if item.version == dataset.current_schema_version
    )
    selected_columns = _selected_columns(schema_version, columns)
    time_filters = _time_filters(schema_version, time_field, time_start, time_end)
    primary_keys = set(schema_version.primary_key_fields)
    partition_field = (dataset.storage_policy or {}).get("logical_partition_field")
    if partition_field and not primary_key_filters and start is None and end is None:
        raise ValueError("分区数据下载前必须指定日期范围或至少一个主键筛选条件")
    if start is not None and end is not None and start > end:
        raise ValueError("开始日期不能晚于结束日期")
    unknown_filters = set(primary_key_filters) - primary_keys
    if unknown_filters:
        raise ValueError(f"只能按主键字段筛选：{', '.join(sorted(primary_keys))}")
    exact_filters, wildcard_filters = _split_filters(primary_key_filters)
    if file_format not in {"csv", "parquet"}:
        raise ValueError("下载格式只支持 csv 或 parquet")

    query = select(CatalogPartition).where(CatalogPartition.dataset_id == dataset_id)
    if start is not None:
        query = query.where(CatalogPartition.partition_key >= start.isoformat())
    if end is not None:
        query = query.where(CatalogPartition.partition_key <= end.isoformat())
    partitions = list(session.scalars(query.order_by(CatalogPartition.partition_key)))
    by_file: dict[str, set[str]] = {}
    for item in partitions:
        by_file.setdefault(item.file_path, set()).add(item.partition_key)
    if not by_file:
        raise ValueError("数据集尚无已发布数据")
    missing_files = sorted(path for path in by_file if not (data_root / path).is_file())
    if missing_files:
        raise MissingCatalogFilesError(missing_files)

    target.parent.mkdir(parents=True, exist_ok=True)
    parquet_writer: pq.ParquetWriter | None = None
    csv_writer: pacsv.CSVWriter | None = None
    csv_sink: pa.OSFile | None = None
    row_count = 0
    files_read = 0
    failed = False
    try:
        for path in sorted(by_file):
            file_path = data_root / path
            arrow_schema = pq.read_schema(file_path)
            parquet_filters: list[tuple[str, str, object]] = []
            if partition_field:
                if partition_field not in arrow_schema.names:
                    raise ValueError(f"文件 {path} 缺少逻辑分区字段 {partition_field}")
                field_type = arrow_schema.field(partition_field).type
                wanted = sorted(by_file[path])
                filter_values = (
                    [date.fromisoformat(value) for value in wanted]
                    if pa.types.is_date(field_type)
                    else wanted
                )
                parquet_filters.append((partition_field, "in", filter_values))
            for field_name, raw_value in exact_filters.items():
                if field_name not in arrow_schema.names:
                    raise ValueError(f"文件 {path} 缺少主键字段 {field_name}")
                parquet_filters.append(
                    _key_predicate(field_name, raw_value, arrow_schema.field(field_name).type)
                )
            parquet_filters.extend(time_filters)
            table = pq.read_table(
                file_path, filters=parquet_filters or None,
                columns=_read_columns(selected_columns, wildcard_filters),
            )
            table = _apply_wildcard_filters(table, wildcard_filters)
            if selected_columns is not None:
                table = table.select(selected_columns)
            files_read += 1
            row_count += table.num_rows
            if file_format == "parquet":
                if parquet_writer is None:
                    parquet_writer = pq.ParquetWriter(target, table.schema, compression="zstd")
                parquet_writer.write_table(table)
            else:
                if csv_writer is None:
                    csv_sink = pa.OSFile(str(target), "wb")
                    csv_writer = pacsv.CSVWriter(csv_sink, table.schema)
                csv_writer.write_table(table)
    except Exception:
        failed = True
        raise
    finally:
        if parquet_writer is not None:
            parquet_writer.close()
        if csv_writer is not None:
            csv_writer.close()
        if csv_sink is not None:
            csv_sink.close()
        if failed:
            target.unlink(missing_ok=True)

    return {
        "dataset_id": dataset_id,
        "row_count": row_count,
        "files_read": files_read,
        "path": target,
        "format": file_format,
    }


def compact_year(
    session: Session,
    data_root: Path,
    dataset_id: str,
    year: int,
) -> dict:
    dataset = session.get(Dataset, dataset_id)
    if dataset is None:
        raise KeyError(dataset_id)

    prefix = f"{year:04d}-"
    partitions = list(
        session.scalars(
            select(CatalogPartition)
            .where(
                CatalogPartition.dataset_id == dataset_id,
                CatalogPartition.partition_key.like(f"{prefix}%"),
            )
            .order_by(CatalogPartition.partition_key)
        )
    )
    if not partitions:
        return {"dataset_id": dataset_id, "year": year, "status": "empty", "partitions": 0}

    target_rel = f"datasets/{dataset_id}/annual/{year}.parquet"
    sources = sorted({item.file_path for item in partitions})
    if sources == [target_rel]:
        return {
            "dataset_id": dataset_id,
            "year": year,
            "status": "already_compacted",
            "partitions": len(partitions),
            "files": 1,
        }

    missing_sources = [path for path in sources if not (data_root / path).is_file()]
    if missing_sources:
        return {
            "dataset_id": dataset_id,
            "year": year,
            "status": "missing_files",
            "partitions": len(partitions),
            "missing_files": missing_sources,
        }

    partition_field = (dataset.storage_policy or {}).get("logical_partition_field")
    if not partition_field:
        raise ValueError("年度合并要求数据集配置 logical_partition_field")

    expected_keys = {item.partition_key for item in partitions}
    expected_rows = {item.partition_key: item.row_count for item in partitions}
    keys_by_source: dict[str, set[str]] = {}
    for item in partitions:
        keys_by_source.setdefault(item.file_path, set()).add(item.partition_key)

    snapshot = _partition_snapshot(partitions)
    target = data_root / target_rel
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f"{target.name}.tmp-{uuid4().hex}")
    merged_rows, actual_rows = _write_year_candidate(
        data_root=data_root,
        sources=sources,
        keys_by_source=keys_by_source,
        partition_field=partition_field,
        temporary=temporary,
    )

    actual_keys = set(actual_rows)
    if actual_keys != expected_keys:
        temporary.unlink(missing_ok=True)
        missing = sorted(expected_keys - actual_keys)
        unexpected = sorted(actual_keys - expected_keys)
        raise ValueError(
            f"年度合并分区校验失败，缺少 {missing or '无'}，额外 {unexpected or '无'}"
        )
    mismatched_rows = {
        key: {"expected": expected_rows[key], "actual": actual_rows[key]}
        for key in sorted(expected_keys)
        if actual_rows[key] != expected_rows[key]
    }
    if mismatched_rows:
        temporary.unlink(missing_ok=True)
        raise ValueError(f"年度合并分区行数与 Catalog 不一致：{mismatched_rows}")
    if not temporary.is_file():
        raise ValueError("年度合并没有生成任何数据")

    try:
        compacted_size = temporary.stat().st_size
        compacted_sha256 = _sha256(temporary)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise

    with catalog_write_lock():
        session.rollback()
        current_partitions = list(
            session.scalars(
                select(CatalogPartition)
                .where(
                    CatalogPartition.dataset_id == dataset_id,
                    CatalogPartition.partition_key.like(f"{prefix}%"),
                )
                .order_by(CatalogPartition.partition_key)
            )
        )
        if _partition_snapshot(current_partitions) != snapshot:
            temporary.unlink(missing_ok=True)
            raise RuntimeError("年度合并期间 Catalog 分区发生变化，请重新提交合并任务")

        revisions = data_root / "revisions" / dataset_id / f"{year:04d}"
        revisions.mkdir(parents=True, exist_ok=True)
        previous_annual: Path | None = None
        if target.is_file():
            previous_annual = revisions / f"{year}.before-{uuid4().hex}.parquet"
            os.replace(target, previous_annual)
        try:
            os.replace(temporary, target)
        except Exception:
            if previous_annual is not None and previous_annual.is_file():
                os.replace(previous_annual, target)
            raise

        try:
            file_row = upsert_file(
                session,
                dataset_id=dataset_id,
                path=target_rel,
                row_count=merged_rows,
                size_bytes=compacted_size,
                sha256=compacted_sha256,
            )
            for item in current_partitions:
                item.file_id = file_row.id
                item.file_path = target_rel
            session.commit()
        except Exception:
            session.rollback()
            target.unlink(missing_ok=True)
            if previous_annual is not None and previous_annual.is_file():
                os.replace(previous_annual, target)
            raise

        cleanup_warnings = _archive_compacted_sources(
            session,
            data_root=data_root,
            dataset_id=dataset_id,
            sources=[path for path in sources if path != target_rel],
            revisions=revisions,
        )

    return {
        "dataset_id": dataset_id,
        "year": year,
        "status": "compacted",
        "partitions": len(partitions),
        "source_files": len(sources),
        "rows": merged_rows,
        "path": target_rel,
        "cleanup_warnings": cleanup_warnings,
    }


def _partition_snapshot(partitions: list[CatalogPartition]) -> tuple[tuple[Any, ...], ...]:
    """记录合并输入；发布前必须逐项一致，避免覆盖并发修复。"""
    return tuple(
        (
            item.partition_key,
            item.file_id,
            item.file_path,
            item.row_count,
            item.sha256,
            item.collection_run_id,
            item.published_at.isoformat() if item.published_at else None,
        )
        for item in partitions
    )


def _write_year_candidate(
    *,
    data_root: Path,
    sources: list[str],
    keys_by_source: dict[str, set[str]],
    partition_field: str,
    temporary: Path,
) -> tuple[int, Counter[str]]:
    """分批读取当前有效分区，避免把整个年度一次载入内存。"""
    writer: pq.ParquetWriter | None = None
    output_schema: pa.Schema | None = None
    actual_rows: Counter[str] = Counter()
    merged_rows = 0
    try:
        for path in sources:
            parquet = pq.ParquetFile(data_root / path)
            source_schema = parquet.schema_arrow
            if partition_field not in source_schema.names:
                raise ValueError(f"文件 {path} 缺少逻辑分区字段 {partition_field}")
            if output_schema is None:
                output_schema = source_schema
            elif not source_schema.equals(output_schema, check_metadata=False):
                raise ValueError(f"文件 {path} 的 Schema 与其他合并输入不一致")
            wanted = keys_by_source[path]
            for batch in parquet.iter_batches(batch_size=131_072):
                table = pa.Table.from_batches([batch])
                normalized = [
                    value.isoformat() if hasattr(value, "isoformat") else str(value)
                    for value in table[partition_field].to_pylist()
                ]
                mask = [value in wanted for value in normalized]
                if not any(mask):
                    continue
                filtered = table.filter(mask)
                filtered_keys = [
                    value for value, keep in zip(normalized, mask, strict=True) if keep
                ]
                actual_rows.update(filtered_keys)
                if writer is None:
                    writer = pq.ParquetWriter(temporary, output_schema, compression="zstd")
                writer.write_table(filtered)
                merged_rows += filtered.num_rows
        if writer is not None:
            writer.close()
            writer = None
        return merged_rows, actual_rows
    except Exception:
        if writer is not None:
            writer.close()
        temporary.unlink(missing_ok=True)
        raise


def _archive_compacted_sources(
    session: Session,
    *,
    data_root: Path,
    dataset_id: str,
    sources: list[str],
    revisions: Path,
) -> list[str]:
    """Catalog 切换成功后才归档旧 delta；清理失败不影响已发布年度文件。"""
    warnings: list[str] = []
    for path in sources:
        try:
            stale = session.scalar(select(CatalogFile).where(CatalogFile.path == path))
            if stale is None:
                continue
            referenced = session.scalar(
                select(CatalogPartition.id)
                .where(CatalogPartition.file_id == stale.id)
                .limit(1)
            )
            if referenced is not None:
                continue
            source = data_root / path
            if source.is_file():
                revision = revisions / source.name
                if revision.exists():
                    revision = revisions / f"{source.stem}-{uuid4().hex}{source.suffix}"
                os.replace(source, revision)
                remove_empty_parent_directories(
                    source,
                    stop=data_root / "datasets" / dataset_id,
                )
            session.delete(stale)
            session.commit()
        except Exception as error:
            session.rollback()
            warnings.append(f"旧文件 {path} 归档失败：{error}")
    return warnings
