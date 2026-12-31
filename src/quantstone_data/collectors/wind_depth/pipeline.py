from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
from datetime import date
from pathlib import Path, PurePosixPath
from uuid import uuid4

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.csv as pacsv
import pyarrow.parquet as pq

from ...collection_protocol import (
    CollectionCancelled,
    CollectionContext,
    CollectionResult,
)
from .schema import (
    SCHEMA,
    SOURCE_FIELDS,
    SOURCE_NAMES,
    canonical_symbol,
    depth_group,
    schema_for,
)
from .volume import restore_volume


def _check_cancel(context):
    if context.cancel_requested and context.cancel_requested():
        raise CollectionCancelled("Wind L2 联合采集已取消")


class EmptyQuoteError(ValueError):
    """格式正确但只有表头的行情文件；不等于可以直接忽略。"""


class QuoteIdentityError(ValueError):
    """证券身份不匹配，携带整份来源文件的核对证据。"""

    def __init__(self, symbol, raw):
        super().__init__(f"Wind 行情证券代码与目录不一致：{symbol}")
        self.evidence = {
            'rows': raw.num_rows,
            'csv_symbols': sorted(pc.unique(raw['万得代码']).to_pylist()),
            'csv_exchange_codes': sorted(pc.unique(raw['交易所代码']).to_pylist()),
        }


def _empty_tick_evidence(archive: Path | None, expected: date, symbol: str) -> dict:
    if archive is None:
        raise ValueError('空行情缺少原包核验，不能跳过证券')
    headers = {
        '逐笔委托.csv': ('万得代码,交易所代码,自然日,时间,委托编号,交易所委托号,'
                     '委托类型,委托代码,委托价格,委托数量'),
        '逐笔成交.csv': ('万得代码,交易所代码,自然日,时间,成交编号,成交代码,委托代码,'
                     'BS标志,成交价格,成交数量,叫卖序号,叫买序号'),
    }
    evidence = {}
    for name, header in headers.items():
        member = f'{expected:%Y%m%d}/{symbol}/{name}'
        listing = subprocess.run(
            ['7z', 'l', '-slt', str(archive), member], capture_output=True, text=True, check=True,
        )
        entries = [dict(line.split(' = ', 1) for line in block.splitlines() if ' = ' in line)
                   for block in listing.stdout.split('\n\n')]
        matches = [e for e in entries if e.get('Path') == member]
        if len(matches) != 1 or not 0 < int(matches[0].get('Size', '0')) <= 4096:
            raise ValueError(f'空行情的{name}缺失或非空，不能跳过证券：{symbol}')
        data = subprocess.run(
            ['7z', 'x', '-so', str(archive), member], capture_output=True, check=True,
        ).stdout
        rows = list(csv.reader(io.StringIO(data.decode('gbk'))))
        expected_header = header.split(',')
        if len(rows) != 1 or rows[0] not in (expected_header, [*expected_header, '']):
            raise ValueError(f'空行情的{name}不是仅表头，不能跳过证券：{symbol}')
        evidence[name] = {'rows': 0, 'bytes': len(data),
                          'sha256': hashlib.sha256(data).hexdigest()}
    return evidence


def _read_stock(path: Path, expected: date, symbol: str, *, anomaly_sink=None) -> pa.Table:
    with path.open(encoding="gbk", newline="") as handle:
        header = next(csv.reader(handle), [])
    if header not in (SOURCE_NAMES, [*SOURCE_NAMES, ""]):
        raise ValueError(f"Wind 行情 CSV 字段不符合已确认格式：{path.name}")
    raw = pacsv.read_csv(
        path,
        read_options=pacsv.ReadOptions(encoding="gbk"),
        convert_options=pacsv.ConvertOptions(
            column_types=dict.fromkeys(header, pa.string()),
            strings_can_be_null=False,
        ),
    )
    if not raw.num_rows:
        raise EmptyQuoteError(f"Wind 行情为空：{symbol}")
    if "" in header and pc.any(pc.not_equal(raw[""], "")).as_py():
        raise ValueError(f"Wind 行情无名尾列存在内容：{symbol}")
    group = depth_group(symbol)
    codes = pc.utf8_upper(raw['万得代码'])
    if group == 'etf_sh':
        # 沪市ETF目录和CSV可能分别使用不同后缀，六位证券代码必须逐行一致。
        matches = pc.is_in(codes, value_set=pa.array([symbol[:6] + '.SH', symbol[:6] + '.SZ']))
    else:
        matches = pc.equal(codes, symbol.upper())
    if (not pc.all(matches).as_py()
            or not pc.all(pc.equal(raw['交易所代码'], symbol[:6])).as_py()):
        raise QuoteIdentityError(symbol, raw)
    arrays = []
    for field in SOURCE_FIELDS:
        value = raw[field["source_name"]]
        if field["nullable"]:
            value = pc.if_else(pc.equal(value, ""), None, value)
        if field["data_type"] == "date":
            value = pc.cast(pc.strptime(value, format="%Y%m%d", unit="s"), pa.date32())
        else:
            try:
                value = pc.cast(value, SCHEMA.field(field["name"]).type, safe=True)
            except pa.ArrowInvalid:
                if not field['nullable'] or field['data_type'] != 'int64':
                    raise
                # 仅整数越界置空；小数、乱码等格式错误继续阻断，不能泛化吞掉解析错误。
                cleaned = []
                anomalies = []
                for row_no, original in enumerate(value.to_pylist(), 1):
                    if original is None:
                        cleaned.append(None)
                        continue
                    if not re.fullmatch(r'[+-]?[0-9]+', original):
                        raise
                    number = int(original)
                    if -(2**63) <= number < 2**63:
                        cleaned.append(number)
                    else:
                        cleaned.append(None)
                        anomalies.append({
                            'trade_date': expected.isoformat(), 'source_symbol': symbol,
                            'source_row_no': row_no, 'field': field['name'],
                            'source_field': field['source_name'], 'raw_value': original,
                            'reason': 'int64_overflow', 'action': 'set_null',
                        })
                value = pa.array(cleaned, pa.int64())
                if anomaly_sink:
                    for anomaly in anomalies:
                        anomaly_sink(anomaly)
        arrays.append(value)
    arrays.append(pa.array(range(1, raw.num_rows + 1), type=pa.int64()))
    table = pa.Table.from_arrays(arrays, schema=SCHEMA)
    if not pc.all(pc.equal(table["trade_date"], pa.scalar(expected))).as_py():
        raise ValueError(f"Wind 行情日期与目标日期不一致：{symbol}")
    times = table["event_time"].to_pylist()
    if any(
        t is None or t < 0 or t // 10000000 > 23 or t // 100000 % 100 > 59 or t // 1000 % 100 > 59
        for t in times
    ):
        raise ValueError(f"Wind 行情时间不是有效 HHMMSSmmm：{symbol}")
    if group and group.startswith("etf_"):
        table = table.append_column(schema_for(group).field("source_symbol"), table["symbol"])
        table = table.set_column(
            0, SCHEMA.field("symbol"),
            pa.array([canonical_symbol(symbol, group)] * table.num_rows, pa.string()),
        )
    table = table.sort_by([("event_time", "ascending"), ("source_row_no", "ascending")])
    return restore_volume(table, anomaly_sink)


def convert_day(
    source: Path, targets: dict[str, Path], expected: date, *, context=None,
    diagnostics_path: Path | None = None,
    source_archive: Path | None = None,
    skip_etf_identity_mismatch: bool = False,
) -> dict:
    """每次只读一只证券，保留来源行号及所有同时间记录，按64K行写出。"""
    writers = {}
    pending = {market: [] for market in targets}
    pending_rows = dict.fromkeys(targets, 0)
    counts = {market: {"rows": 0, "symbols": 0} for market in targets}
    temporaries = {m: p.with_suffix(".parquet.tmp") for m, p in targets.items()}
    diagnostics_path = diagnostics_path or next(iter(targets.values())).parent / 'anomalies.jsonl'
    diagnostics_path.parent.mkdir(parents=True, exist_ok=True)
    diagnostics = diagnostics_path.open('w', encoding='utf-8')
    def record(anomaly):
        diagnostics.write(json.dumps(anomaly, ensure_ascii=False) + '\n')
    try:
        for market, p in temporaries.items():
            p.parent.mkdir(parents=True, exist_ok=True)
            writers[market] = pq.ParquetWriter(p, schema_for(market), compression="zstd")
        for directory in sorted(source.iterdir()):
            market = depth_group(directory.name)
            if not directory.is_dir() or market not in targets:
                continue
            if context:
                _check_cancel(context)
            try:
                table = _read_stock(
                    directory / "行情.csv", expected, directory.name, anomaly_sink=record,
                )
            except QuoteIdentityError as error:
                if not skip_etf_identity_mismatch or not market.startswith('etf_'):
                    raise
                record({'trade_date': expected.isoformat(), 'source_symbol': directory.name,
                        'symbol': canonical_symbol(directory.name, market),
                        'reason': 'quote_identity_mismatch', 'action': 'skip_invalid_security',
                        'quote_sha256': hashlib.sha256(
                            (directory / '行情.csv').read_bytes()).hexdigest(),
                        **error.evidence})
                continue
            except EmptyQuoteError:
                if not market.startswith('etf_'):
                    raise
                evidence = _empty_tick_evidence(source_archive, expected, directory.name)
                record({'trade_date': expected.isoformat(), 'source_symbol': directory.name,
                        'symbol': canonical_symbol(directory.name, market),
                        'reason': 'all_three_files_header_only', 'action': 'skip_empty_security',
                        'quote_sha256': hashlib.sha256(
                            (directory / '行情.csv').read_bytes()).hexdigest(),
                        'tick_evidence': evidence})
                continue
            pending[market].append(table)
            pending_rows[market] += table.num_rows
            counts[market]["rows"] += table.num_rows
            counts[market]["symbols"] += 1
            if pending_rows[market] >= 65536:
                writers[market].write_table(pa.concat_tables(pending[market]), row_group_size=65536)
                pending[market].clear()
                pending_rows[market] = 0
        for market in targets:
            if not counts[market]["rows"]:
                raise ValueError(f"Wind 行情没有 {market} 数据")
            if pending[market]:
                writers[market].write_table(pa.concat_tables(pending[market]), row_group_size=65536)
        for writer in writers.values():
            writer.close()
        writers.clear()
        for market, p in temporaries.items():
            os.replace(p, targets[market])
        return counts
    except BaseException:
        for writer in writers.values():
            writer.close()
        for p in temporaries.values():
            p.unlink(missing_ok=True)
        raise
    finally:
        try:
            diagnostics.flush()
            os.fsync(diagnostics.fileno())
        finally:
            diagnostics.close()


def _quote_manifest(
    archive: Path, expected: date, *, joint: bool = False, inventory: dict | None = None,
) -> list[str]:
    result = subprocess.run(["7z", "l", "-slt", str(archive)], capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError("Wind 日包目录读取失败")
    day = f"{expected:%Y%m%d}"
    stocks, quotes, required = set(), [], set()
    identities = {}
    for block in result.stdout.split("\n\n"):
        entry = dict(line.split(" = ", 1) for line in block.splitlines() if " = " in line)
        if "Attributes" not in entry or "Path" not in entry:
            continue
        path = PurePosixPath(entry["Path"])
        if path.is_absolute() or ".." in path.parts or path.parts[0] != day:
            raise ValueError("Wind 日包目录不属于目标日期")
        if len(path.parts) == 3 and path.name == "行情.csv" and inventory is not None:
            prefix = path.parts[1][:3]
            inventory[prefix] = inventory.get(prefix, 0) + 1
        if len(path.parts) >= 2 and (group := depth_group(path.parts[1])):
            stocks.add(path.parts[1])
            identity = canonical_symbol(path.parts[1], group)
            if identity in identities and identities[identity] != path.parts[1]:
                raise ValueError("Wind 日包证券代码归一后重复")
            identities[identity] = path.parts[1]
            names = ["行情.csv"]
            if joint and group == "sz":
                names += ["逐笔委托.csv", "逐笔成交.csv"]
            required.update(f"{day}/{path.parts[1]}/{name}" for name in names)
            if len(path.parts) == 3 and path.name in names:
                if int(entry.get("Size", "0")) <= 0:
                    raise ValueError("Wind 日包必需输入文件为空")
                quotes.append(path.as_posix())
    if not stocks or len(set(quotes)) != len(quotes):
        raise ValueError("Wind 日包没有股票行情或包含重复文件")
    if set(quotes) != required:
        raise ValueError("Wind 日包部分股票或ETF缺少行情/逐笔CSV，不能发布残缺分区")
    return sorted(quotes)


def extract_quotes(
    archive: Path, root: Path, expected: date, *, joint: bool = False,
    inventory: dict | None = None,
) -> Path:
    """按清单解压行情及可选逐笔；成功目录原子rename，失败保留现场。"""
    target = root / f"{expected:%Y%m%d}"
    manifest = _quote_manifest(archive, expected, joint=joint, inventory=inventory)
    marker = {"archive_bytes": archive.stat().st_size, "files": manifest}
    if target.is_dir() and (target / ".complete").is_file():
        if json.loads((target / ".complete").read_text()) != marker:
            raise RuntimeError("Wind 行情缓存与当前日包清单不一致")
        if not all((root / p).is_file() for p in manifest):
            raise RuntimeError("Wind 行情缓存缺少清单文件")
        return target
    if target.exists():
        raise RuntimeError("Wind 行情缓存缺少完成标记，请检查未完成的解压目录")
    temporary = root / f".{expected:%Y%m%d}-{uuid4().hex}.partial"
    temporary.mkdir(parents=True)
    include = temporary / "include.txt"
    include.write_text("\n".join(manifest) + "\n", encoding="utf-8")
    result = subprocess.run(
        ["7z", "x", "-y", f"-o{temporary}", str(archive), "-scsUTF-8", f"-i@{include}"],
        capture_output=True,
        text=True,
    )
    if result.returncode:
        raise RuntimeError(f"Wind 行情解压校验失败（退出码{result.returncode}），现场：{temporary}")
    day = temporary / f"{expected:%Y%m%d}"
    if not day.is_dir():
        raise RuntimeError("Wind 行情压缩包缺少目标日期目录")
    if not all((temporary / p).is_file() for p in manifest):
        raise RuntimeError("Wind 行情解压结果缺少清单文件")
    (day / ".complete").write_text(json.dumps(marker, ensure_ascii=False))
    os.replace(day, target)
    shutil.rmtree(temporary)
    return target


def collect_depth(context: CollectionContext, parameters: dict, _fields: list) -> CollectionResult:
    # 兼容已启用股票盘口契约的旧绑定，同样执行六路联合流程。
    from ..wind_l2_joint import collect_joint

    return collect_joint(context, parameters, _fields)
