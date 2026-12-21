"""QuantStone Data 的 Python 量化数据读取 SDK。"""

from __future__ import annotations

import json
import os
import re
import shutil
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.csv as pacsv
import pyarrow.parquet as pq


class QuantStoneError(RuntimeError):
    """服务端拒绝请求或网络访问失败。"""


class QuantStoneClient:
    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8000/api/v1",
        *,
        timeout: float = 120,
        mode: str = "http",
        local_data_root: str | Path | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        if mode not in {"http", "local"}:
            raise ValueError("mode必须为http或local")
        if mode == "local" and local_data_root is None:
            raise ValueError("local模式需要指定local_data_root")
        self.mode = mode
        self.local_data_root = Path(local_data_root).resolve() if local_data_root else None

    def datasets(self, *, active_only: bool = True) -> list[dict[str, Any]]:
        items = self._json("/datasets")
        return [item for item in items if not active_only or item["status"] == "active"]

    def contracts(self, *, active_only: bool = True) -> list[dict[str, Any]]:
        """一次返回所有数据集的完整契约，包括字段、主键和存储策略。"""
        return self._json(
            "/datasets/contracts",
            {"active_only": str(active_only).lower()},
        )

    def describe(self, dataset_id: str) -> dict[str, Any]:
        return self._json(f"/datasets/{dataset_id}")

    def coverage(self, dataset_id: str) -> dict[str, Any]:
        return self._json(f"/datasets/{dataset_id}/coverage")

    def read(
        self,
        dataset_id: str,
        *,
        start: date | str | None = None,
        end: date | str | None = None,
        time_field: str | None = None,
        time_start: datetime | int | str | None = None,
        time_end: datetime | int | str | None = None,
        columns: Sequence[str] | None = None,
        filters: Mapping[str, object] | None = None,
        **primary_key_filters: object,
    ) -> pa.Table:
        """按日期、主键及可选的半开时间区间读取数据，保留契约中的 Arrow 类型。"""
        if self.mode == "local":
            parameters = self._parameters(start, end, time_field, time_start, time_end,
                                          columns, filters, primary_key_filters)
            return self._read_local(dataset_id, parameters)
        with NamedTemporaryFile(suffix=".parquet") as target:
            self.download(
                dataset_id,
                target.name,
                start=start,
                end=end,
                time_field=time_field, time_start=time_start, time_end=time_end,
                columns=columns, filters=filters,
                **primary_key_filters,
            )
            return pq.read_table(target.name)

    def read_pandas(
        self,
        dataset_id: str,
        *,
        start: date | str | None = None,
        end: date | str | None = None,
        time_field: str | None = None,
        time_start: datetime | int | str | None = None,
        time_end: datetime | int | str | None = None,
        columns: Sequence[str] | None = None,
        filters: Mapping[str, object] | None = None,
        **primary_key_filters: object,
    ):
        return self.read(
            dataset_id,
            start=start,
            end=end,
            time_field=time_field, time_start=time_start, time_end=time_end,
            columns=columns, filters=filters,
            **primary_key_filters,
        ).to_pandas()

    def download(
        self,
        dataset_id: str,
        target: str | Path,
        *,
        start: date | str | None = None,
        end: date | str | None = None,
        time_field: str | None = None,
        time_start: datetime | int | str | None = None,
        time_end: datetime | int | str | None = None,
        format: str = "parquet",
        columns: Sequence[str] | None = None,
        filters: Mapping[str, object] | None = None,
        **primary_key_filters: object,
    ) -> Path:
        if format not in {"parquet", "csv"}:
            raise ValueError("format必须为parquet或csv")
        parameters = self._parameters(start, end, time_field, time_start, time_end,
                                      columns, filters, primary_key_filters)
        if self.mode == "local":
            table = self._read_local(dataset_id, parameters)
            destination = Path(target)
            destination.parent.mkdir(parents=True, exist_ok=True)
            if format == "parquet":
                pq.write_table(table, destination, compression="zstd")
            else:
                pacsv.write_csv(table, destination)
            return destination
        parameters["format"] = format
        destination = Path(target)
        destination.parent.mkdir(parents=True, exist_ok=True)
        request = Request(self._url(f"/datasets/{dataset_id}/download", parameters))
        try:
            with urlopen(request, timeout=self.timeout) as response, destination.open("wb") as sink:
                shutil.copyfileobj(response, sink)
        except (HTTPError, URLError, TimeoutError, OSError) as error:
            destination.unlink(missing_ok=True)
            raise self._error(error) from error
        return destination

    @staticmethod
    def _parameters(start, end, time_field, time_start, time_end,
                    columns, filters, primary_key_filters):
        supplied = dict(filters or {})
        if supplied.keys() & primary_key_filters.keys():
            raise ValueError("filters与关键字筛选不能重复指定同一字段")
        supplied.update(primary_key_filters)
        reserved = {"format", "start", "end", "time_field", "time_start", "time_end", "columns"}
        if supplied.keys() & reserved:
            raise ValueError("filters不能使用API保留参数名")
        for key, value in supplied.items():
            if isinstance(value, (list, tuple)) and (
                not value or any(item is None or str(item) == "" for item in value)
            ):
                raise ValueError(f"多值筛选不能为空：{key}")
        parameters: dict[str, object] = dict(supplied)
        if columns is not None:
            if isinstance(columns, str) or not columns or any(not name for name in columns):
                raise ValueError("columns必须是非空字段列表")
            parameters["columns"] = list(columns)
        if start is not None:
            parameters["start"] = start.isoformat() if isinstance(start, date) else start
        if end is not None:
            parameters["end"] = end.isoformat() if isinstance(end, date) else end
        for key, value in (("time_field", time_field), ("time_start", time_start),
                           ("time_end", time_end)):
            if value is not None:
                parameters[key] = value.isoformat() if isinstance(value, datetime) else value
        return parameters

    def _read_local(self, dataset_id: str, parameters: dict) -> pa.Table:
        plan = self._json(f"/datasets/{dataset_id}/local-read", parameters, method="POST")
        lease_id = plan["lease_id"]
        if not re.fullmatch(r"[0-9a-f]{32}", lease_id):
            raise QuantStoneError("无效本地租约ID")
        lease_path = f"/datasets/local-reads/{lease_id}"
        try:
            if plan["version"] != 1:
                raise QuantStoneError("不支持的本地读取清单版本")
            tables = []
            for item in plan["files"]:
                self._json(lease_path + "/renew", method="POST")
                root = self.local_data_root / ".local_reads" / lease_id
                path = (self.local_data_root / item["path"]).resolve()
                if not path.is_relative_to(root):
                    raise QuantStoneError("读取清单路径不在指定的本地租约目录内")
                # 打开文件后，即使租约过期删除硬链接，POSIX句柄仍固定原文件。
                with path.open("rb") as source:
                    if os.fstat(source.fileno()).st_size != item["size_bytes"]:
                        raise QuantStoneError("本地文件与读取清单不匹配")
                    schema = pq.read_schema(source)
                    predicates, regex = [], []
                    for predicate in item["predicates"]:
                        name, op = predicate["field"], predicate["op"]
                        if op == "regex":
                            regex.append((name, predicate["values"][0]))
                            continue
                        values = pc.cast(pa.array(predicate["values"], type=pa.string()),
                                         schema.field(name).type).to_pylist()
                        predicates.append((name, op, values if op == "in" else values[0]))
                    columns = list(dict.fromkeys([*plan["columns"], *(k for k, _ in regex)]))
                    table = pq.read_table(source, columns=columns, filters=predicates or None)
                    for name, pattern in regex:
                        table = table.filter(pc.fill_null(
                            pc.match_substring_regex(table[name], pattern), False))
                    tables.append(table.select(plan["columns"]))
            return pa.concat_tables(tables)
        except (OSError, pa.ArrowException) as error:
            raise QuantStoneError(f"本地读取失败，请确认与服务端共享数据根目录：{error}") from error
        finally:
            try:
                self._json(lease_path, method="DELETE")
            except QuantStoneError:
                pass  # 服务不可达时由持久化租约过期回收。

    def _json(
        self, path: str, parameters: dict[str, object] | None = None, *, method: str = "GET"
    ) -> Any:
        try:
            with urlopen(
                Request(self._url(path, parameters), method=method), timeout=self.timeout
            ) as response:
                return json.load(response)
        except (HTTPError, URLError, TimeoutError, OSError) as error:
            raise self._error(error) from error

    def _url(self, path: str, parameters: dict[str, object] | None = None) -> str:
        url = self.base_url + path
        values = {
            key: [str(item) for item in value] if isinstance(value, (list, tuple)) else str(value)
            for key, value in (parameters or {}).items() if value is not None
        }
        return f"{url}?{urlencode(values, doseq=True)}" if values else url

    @staticmethod
    def _error(error: Exception) -> QuantStoneError:
        if isinstance(error, HTTPError):
            try:
                detail = json.loads(error.read().decode("utf-8")).get("detail")
            except (ValueError, UnicodeDecodeError):
                detail = None
            return QuantStoneError(detail or f"QuantStone API 返回 HTTP {error.code}")
        return QuantStoneError(f"无法访问 QuantStone API：{error}")


Client = QuantStoneClient
