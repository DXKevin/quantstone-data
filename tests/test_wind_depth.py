import csv
from datetime import date
from types import SimpleNamespace

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from quantstone_data.collection_protocol import CollectionCancelled, CollectionContext
from quantstone_data.collector_registry import COLLECTORS
from quantstone_data.collectors.wind_depth import pipeline
from quantstone_data.collectors.wind_depth.schema import (
    DATASET_IDS,
    ETF_SCHEMA,
    FIELDS,
    SCHEMA,
    SOURCE_NAMES,
    fields_for,
)
from quantstone_data.collectors.wind_l2_joint import DATASET_IDS as JOINT_IDS
from quantstone_data.collectors.wind_l2_sz import pipeline as ticks
from quantstone_data.dataset_presets import DATASET_PRESETS
from quantstone_data.reviewer_types import ReviewContext
from quantstone_data.reviewers.wind.depth import review_depth

DAY = date(2026, 3, 24)


def write_csv(root, symbol, rows=None, header=None):
    path = root / symbol / "行情.csv"
    path.parent.mkdir(parents=True, exist_ok=True)
    values = dict.fromkeys(SOURCE_NAMES, "0")
    values.update(
        {
            "万得代码": symbol,
            "交易所代码": symbol[:6],
            "自然日": "20260324",
            "时间": "93000000",
            "成交价": "123400",
            "成交标志": "",
            "BS标志": "",
        }
    )
    header = header if header is not None else [*SOURCE_NAMES, ""]
    with path.open("w", encoding="gbk", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(header)
        for changes in rows or [{}]:
            row = {**values, **changes}
            writer.writerow([row.get(k, "") for k in header])
    return path


def context(path):
    return ReviewContext(path, SimpleNamespace(fields=[SimpleNamespace(**f) for f in FIELDS]), DAY)


def test_convert_and_review_both_markets_preserves_duplicate_times(tmp_path):
    source = tmp_path / "source"
    write_csv(source, "302132.SZ", [{"时间": "93003000"}, {}, {"成交价": "123500"}])
    write_csv(source, "600000.SH", [{"时间": "84515000"}, {}])
    write_csv(source, "399001.SZ")
    write_csv(source, "159919.SZ")
    write_csv(source, "900901.SH")
    targets = {m: tmp_path / f"{m}.parquet" for m in DATASET_IDS}
    counts = pipeline.convert_day(source, targets, DAY)
    assert counts == {"sz": {"rows": 3, "symbols": 1}, "sh": {"rows": 2, "symbols": 1}}
    table = pq.read_table(targets["sz"])
    assert table.schema.equals(SCHEMA)
    assert table["source_row_no"].to_pylist() == [2, 3, 1]
    assert table["last_price"].to_pylist() == [123400, 123500, 123400]
    assert table["trade_flag"].null_count == 3
    assert table["exchange_code"].to_pylist() == ["302132"] * 3
    for market, path in targets.items():
        assert review_depth(context(path), market).passed


@pytest.mark.parametrize(
    "changes",
    [
        {"自然日": "20260323"},
        {"交易所代码": "999999"},
        {"万得代码": "300001.SZ"},
        {"时间": "93061000"},
        {"时间": "-1"},
        {"时间": "240000000"},
        {"申买量1": "1.5"},
        {"时间": "9223372036854775808"},
        {"": "unexpected"},
    ],
)
def test_bad_source_never_completes_output(tmp_path, changes):
    source = tmp_path / "source"
    write_csv(source, "000001.SZ", [changes])
    target = tmp_path / "sz.parquet"
    with pytest.raises((ValueError, pa.ArrowException)):
        pipeline.convert_day(source, {"sz": target}, DAY)
    assert not target.exists()
    assert not target.with_suffix(".parquet.tmp").exists()


def test_rejects_unknown_header_and_missing_stock_file(tmp_path):
    source = tmp_path / "source"
    p = write_csv(source, "000001.SZ", header=SOURCE_NAMES[:-1])
    with pytest.raises(ValueError, match="字段"):
        pipeline.convert_day(source, {"sz": tmp_path / "bad.parquet"}, DAY)
    p.unlink()
    with pytest.raises(FileNotFoundError):
        pipeline.convert_day(source, {"sz": tmp_path / "bad.parquet"}, DAY)


@pytest.mark.parametrize(
    "field,values,rule",
    [
        ("symbol", ["399001.SZ", "399001.SZ"], "stock_market"),
        ("event_time", [93000000, 93060000], "event_time"),
        ("source_row_no", [1, 1], "primary_key_unique"),
        ("source_row_no", [1, 3], "source_row_continuity"),
        ("trade_date", [DAY, date(2026, 3, 23)], "partition_matches_trade_date"),
        ("event_time", [93003000, 93000000], "sorted_rows"),
    ],
)
def test_reviewer_checks_all_rows_without_statistics(tmp_path, field, values, rule):
    source = tmp_path / "source"
    write_csv(source, "000001.SZ", [{}, {"时间": "93003000"}])
    p = tmp_path / "sz.parquet"
    pipeline.convert_day(source, {"sz": p}, DAY)
    table = pq.read_table(p)
    index = SCHEMA.get_field_index(field)
    table = table.set_column(index, SCHEMA.field(field), pa.array(values, SCHEMA.field(field).type))
    pq.write_table(table, p, write_statistics=False)
    report = review_depth(context(p), "sz")
    assert not report.passed
    assert report.errors[0]["rule"] == rule


def test_contracts_and_collector_registration():
    presets = {p.contract.id: p.contract for p in DATASET_PRESETS}
    collector = COLLECTORS["l2_sz_baidu"]
    for market, dataset_id in DATASET_IDS.items():
        contract = presets[dataset_id]
        assert contract.market == market
        assert contract.primary_key == ["trade_date", "symbol", "source_row_no"]
        assert len(contract.fields) == 67
        for binding in contract.collection_bindings:
            assert set(collector.operations[binding.operation].datasets) == set(
                JOINT_IDS
            )


def test_joint_collector_outputs_and_cache_cleanup(tmp_path, monkeypatch):
    source = tmp_path / "extracted"
    write_csv(source, "000001.SZ")
    write_csv(source, "600000.SH")
    write_joint_extra(source)
    calls = []

    def archive(day, target):
        calls.append("download")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.touch()

    monkeypatch.setattr(ticks, "ensure_archive", archive)
    def extract(*args, **kwargs):
        calls.append("extract")
        assert kwargs["joint"]
        return source

    monkeypatch.setattr(pipeline, "extract_quotes", extract)
    result = pipeline.collect_depth(
        CollectionContext("run", tmp_path / "staging", "", data_root=tmp_path),
        {"trade_date": DAY.isoformat()},
        [],
    )
    assert set(result.outputs) == set(JOINT_IDS)
    assert all(result.outputs[k][0].row_count == 1 for k in result.outputs)
    assert not source.exists()
    assert calls == ["download", "extract"]


def test_extract_only_quotes_with_real_7z(tmp_path):
    import shutil
    import subprocess

    if not shutil.which("7z"):
        pytest.skip("7z unavailable")
    source = tmp_path / "20260324"
    write_csv(source, "000001.SZ")
    (source / "000001.SZ" / "逐笔成交.csv").write_text("not a quote")
    archive = tmp_path / "day.7z"
    subprocess.run(
        ["7z", "a", str(archive), source.name], cwd=tmp_path, check=True, capture_output=True
    )
    extracted = pipeline.extract_quotes(archive, tmp_path / "extract", DAY)
    assert (extracted / "000001.SZ" / "行情.csv").is_file()
    assert not (extracted / "000001.SZ" / "逐笔成交.csv").exists()
    assert pipeline.extract_quotes(archive, tmp_path / "extract", DAY) == extracted
    (extracted / "000001.SZ" / "行情.csv").unlink()
    with pytest.raises(RuntimeError, match="缓存缺少"):
        pipeline.extract_quotes(archive, tmp_path / "extract", DAY)


def test_manifest_rejects_stock_missing_quote(tmp_path, monkeypatch):
    listing = "\n\n".join(
        f"Path = 20260324/{path}\nSize = 100\nAttributes = A"
        for path in ["000001.SZ/行情.csv", "600000.SH/逐笔成交.csv"]
    )
    monkeypatch.setattr(
        pipeline.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=0, stdout=listing)
    )
    with pytest.raises(ValueError, match="缺少行情"):
        pipeline._quote_manifest(tmp_path / "day.7z", DAY)


def test_cancel_during_conversion_keeps_source_and_removes_partial(tmp_path, monkeypatch):
    source = tmp_path / "source"
    write_csv(source, "000001.SZ")
    write_csv(source, "600000.SH")
    archive = tmp_path / "cache/wind_l2_joint/archives/202603/20260324.7z"
    archive.parent.mkdir(parents=True)
    archive.write_bytes(b"retained source")
    monkeypatch.setattr(ticks, "ensure_archive", lambda *args: archive)
    monkeypatch.setattr(pipeline, "extract_quotes", lambda *args, **kwargs: source)
    # 下载前后检查通过，在转换第一只证券时收到取消。
    checks = iter([False, False, True])
    ctx = CollectionContext(
        "run", tmp_path / "staging", "", data_root=tmp_path,
        cancel_requested=lambda: next(checks),
    )
    with pytest.raises(CollectionCancelled):
        pipeline.collect_depth(ctx, {"trade_date": DAY.isoformat()}, [])
    assert archive.is_file()
    assert (source / "000001.SZ/行情.csv").is_file()
    assert not list(ctx.staging_dir.iterdir())


@pytest.mark.parametrize("invalid_market", [None, "sh", "etf_sh"])
def test_joint_api_review_publish_and_filtered_read(tmp_path, monkeypatch, invalid_market):
    from test_collection import create_client, trade_calendar_payload, wait_for_job

    source = tmp_path / "source"
    write_csv(source, "000001.SZ", [{}, {"时间": "93003000"}])
    write_csv(source, "600000.SH")
    write_joint_extra(source)

    def fake_calendar(*args):
        return [
            {"exchange": "SSE", "cal_date": "20260324", "is_open": 1, "pretrade_date": "20260323"}
        ]

    def fake_archive(day, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()

    real_convert = pipeline.convert_day

    def convert(*args, **kwargs):
        counts = real_convert(*args, **kwargs)
        if invalid_market:
            p = args[1][invalid_market]
            table = pq.read_table(p)
            i = SCHEMA.get_field_index("event_time")
            table = table.set_column(i, SCHEMA.field(i), pa.array([240000000], pa.int32()))
            pq.write_table(table, p)
        return counts

    monkeypatch.setenv("TUSHARE_TOKEN", "test")
    monkeypatch.setattr(
        "quantstone_data.collectors.tushare_cn_stock.trade_cal._call_trade_cal", fake_calendar
    )
    monkeypatch.setattr(ticks, "ensure_archive", fake_archive)
    monkeypatch.setattr(pipeline, "extract_quotes", lambda *args, **kwargs: source)
    monkeypatch.setattr(pipeline, "convert_day", convert)
    with create_client(tmp_path) as client:
        calendar = trade_calendar_payload()
        assert client.post("/api/v1/datasets", json=calendar).status_code == 201
        assert client.post(f"/api/v1/datasets/{calendar['id']}/activate").status_code == 200

        def run(dataset_id):
            created = client.post(
                "/api/v1/collection-jobs",
                json={
                    "dataset_id": dataset_id,
                    "operation": "initial",
                    "input_method": "collector",
                    "start_date": DAY.isoformat(),
                    "end_date": DAY.isoformat(),
                },
            )
            assert created.status_code == 201, created.text
            job = created.json()["id"]
            assert client.post(f"/api/v1/collection-jobs/{job}/execute").status_code == 202
            return wait_for_job(client, job).json()

        assert run(calendar["id"])["status"] == "succeeded"
        for preset in DATASET_PRESETS:
            if preset.contract.id in JOINT_IDS:
                contract = preset.contract.model_dump(mode="json")
                assert client.post("/api/v1/datasets", json=contract).status_code == 201
                assert client.post(f"/api/v1/datasets/{contract['id']}/activate").status_code == 200
        result = run(DATASET_IDS["sz"])
        assert result["status"] == ("review_failed" if invalid_market else "succeeded"), result
        for dataset_id in JOINT_IDS:
            coverage = client.get(f"/api/v1/datasets/{dataset_id}/coverage").json()
            assert coverage["partition_count"] == (0 if invalid_market else 1), coverage
        if not invalid_market:
            import io

            response = client.get(
                f"/api/v1/datasets/{DATASET_IDS['sz']}/download",
                params=[
                    ("start", DAY.isoformat()),
                    ("end", DAY.isoformat()),
                    ("symbol", "000001.SZ"),
                    ("time_start", "93000000"),
                    ("time_end", "93003000"),
                    ("columns", "symbol"),
                    ("columns", "last_price"),
                ],
            )
            assert response.status_code == 200, response.text
            table = pq.read_table(io.BytesIO(response.content))
            assert table.to_pylist() == [{"symbol": "000001.SZ", "last_price": 123400}]

            schedule = client.post("/api/v1/collection-schedules", json={
                "dataset_id": ticks.ORDER_ID, "time_of_day": "22:10",
            })
            assert schedule.status_code == 201, schedule.text
            assert set(schedule.json()["output_dataset_ids"]) == set(JOINT_IDS)
            duplicate = client.post("/api/v1/collection-schedules", json={
                "dataset_id": DATASET_IDS["sh"], "time_of_day": "22:11",
            })
            assert duplicate.status_code == 409

            # 模拟逐笔已到26日而盘口只到24日，从逐笔发起也必须从25日继续。
            from sqlalchemy import update

            from quantstone_data.models import CatalogPartition

            with client.app.state.session_factory() as session:
                session.execute(update(CatalogPartition).where(
                    CatalogPartition.dataset_id.in_([ticks.ORDER_ID, ticks.TRADE_ID])
                ).values(partition_key="2026-03-26"))
                session.commit()
            ranges = []

            def no_dates(dataset, start, end, *args):
                ranges.append((start, end))
                return []

            monkeypatch.setattr("quantstone_data.collection._trading_dates", no_dates)
            created = client.post("/api/v1/collection-jobs", json={
                "dataset_id": ticks.ORDER_ID, "operation": "incremental",
                "input_method": "collector", "parameters": {"end_date": "2026-03-25"},
            })
            assert created.status_code == 201, created.text
            job = created.json()["id"]
            assert client.post(f"/api/v1/collection-jobs/{job}/execute").status_code == 202
            assert wait_for_job(client, job).json()["status"] == "succeeded"
            assert ranges == [(date(2026, 3, 25), date(2026, 3, 25))]


def write_joint_extra(source):
    write_csv(source, "159919.SZ")
    write_csv(source, "510300.SZ")
    directory = source / "000001.SZ"
    (directory / "逐笔委托.csv").write_text(
        "万得代码,交易所代码,自然日,时间,委托编号,交易所委托号,委托类型,委托代码,委托价格,委托数量\n"
        "000001.SZ,000001,20260324,93000000,1,10001,0,B,123400,100\n", encoding="gbk")
    (directory / "逐笔成交.csv").write_text(
        "万得代码,交易所代码,自然日,时间,成交编号,成交代码,委托代码,BS标志,成交价格,成交数量,叫卖序号,叫买序号\n"
        "000001.SZ,000001,20260324,93000000,20001,,,B,123400,100,11,12\n", encoding="gbk")


def test_etf_market_correction_and_original_code(tmp_path):
    source = tmp_path / "source"
    write_csv(source, "159919.SZ")
    write_csv(source, "510300.SZ")
    write_csv(source, "501001.SZ")  # LOF不能按所有5开头纳入ETF
    targets = {g: tmp_path / (g + ".parquet") for g in ("etf_sz", "etf_sh")}
    counts = pipeline.convert_day(source, targets, DAY)
    assert counts == {g: {"rows": 1, "symbols": 1} for g in targets}
    for group, path in targets.items():
        table = pq.read_table(path)
        assert table.schema.equals(ETF_SCHEMA)
        row = table.to_pylist()[0]
        assert row["source_symbol"].endswith(".SZ")
        assert row["symbol"].endswith("." + group[-2:].upper())
        schema = SimpleNamespace(fields=[SimpleNamespace(**f) for f in fields_for(group)])
        report = review_depth(ReviewContext(path, schema, DAY), group)
        assert report.passed
        assert bool(report.warnings) == (group == "etf_sh")
        if group == "etf_sh":
            index = table.schema.get_field_index("source_symbol")
            table = table.set_column(index, table.schema.field(index), pa.array(["159919.SZ"]))
            pq.write_table(table, path)
            assert not review_depth(ReviewContext(path, schema, DAY), group).passed


def test_joint_extraction_manifest_and_selected_files(tmp_path):
    import shutil
    import subprocess

    if not shutil.which("7z"):
        pytest.skip("7z unavailable")
    source = tmp_path / "20260324"
    write_csv(source, "000001.SZ")
    write_csv(source, "600000.SH")
    write_joint_extra(source)
    (source / "510300.SZ/逐笔委托.csv").write_text("out of scope")
    (source / "600000.SH/逐笔成交.csv").write_text("out of scope")
    write_csv(source, "501001.SZ")
    archive = tmp_path / "day.7z"
    subprocess.run(["7z", "a", str(archive), source.name], cwd=tmp_path,
                   check=True, capture_output=True)
    inventory = {}
    extracted = pipeline.extract_quotes(
        archive, tmp_path / "extract", DAY, joint=True, inventory=inventory,
    )
    assert inventory["501"] == 1  # 筛选前清单也必须包含未纳入的来源号段。
    assert len(list(extracted.glob("*/*.csv"))) == 6
    assert (extracted / "000001.SZ/逐笔委托.csv").is_file()
    assert not (extracted / "510300.SZ/逐笔委托.csv").exists()
    assert not (extracted / "600000.SH/逐笔成交.csv").exists()
    (source / "000001.SZ/逐笔成交.csv").unlink()
    broken = tmp_path / "missing.7z"
    subprocess.run(["7z", "a", str(broken), source.name], cwd=tmp_path,
                   check=True, capture_output=True)
    with pytest.raises(ValueError, match="缺少行情/逐笔"):
        pipeline.extract_quotes(broken, tmp_path / "bad", DAY, joint=True)


@pytest.mark.parametrize("source_symbol,symbol,group", [
    ("158000.SZ", "158000.SZ", "etf_sz"),
    ("526000.SZ", "526000.SH", "etf_sh"),
    ("581000.SZ", "581000.SH", "etf_sh"),
])
def test_new_2026_etf_prefixes(tmp_path, source_symbol, symbol, group):
    source = tmp_path / "source"
    write_csv(source, source_symbol)
    target = tmp_path / "etf.parquet"
    counts = pipeline.convert_day(source, {group: target}, DAY)
    assert counts[group] == {"rows": 1, "symbols": 1}
    row = pq.read_table(target).to_pylist()[0]
    assert row["symbol"] == symbol
    assert row["source_symbol"] == source_symbol
    schema = SimpleNamespace(fields=[SimpleNamespace(**f) for f in fields_for(group)])
    assert review_depth(ReviewContext(target, schema, DAY), group).passed


def test_integer_overflow_becomes_null_with_trace_and_passes_review(tmp_path):
    import json
    source = tmp_path / 'source'
    write_csv(source, '000001.SZ', [
        {'成交量': str(2**64 - 69700), '成交额': str(-(2**63)-1), '时间': '93003000'},
        {'成交量': str(2**63-1), '成交额': str(-(2**63))},
        {'成交量': '', '成交额': '0'},
    ])
    target = tmp_path / 'out/sz.parquet'
    diagnostic = tmp_path / 'trace.jsonl'
    result = pipeline.convert_day(source, {'sz': target}, DAY, diagnostics_path=diagnostic)
    table = pq.read_table(target)
    assert result['sz']['rows'] == 3
    assert table['source_row_no'].to_pylist() == [2, 3, 1]
    assert table['volume'].to_pylist() == [2**63-1, None, None]
    assert table['amount'].to_pylist() == [-(2**63), 0, None]
    assert table['last_price'].to_pylist() == [123400]*3
    assert review_depth(context(target), 'sz').passed
    records = [json.loads(line) for line in diagnostic.read_text().splitlines()]
    assert len(records) == 2
    assert {r['field'] for r in records} == {'volume', 'amount'}
    assert all(r['source_row_no'] == 1 and r['source_symbol'] == '000001.SZ' for r in records)
    assert records[0]['raw_value'] == str(2**64-69700)


def test_overflow_does_not_hide_malformed_value(tmp_path):
    source = tmp_path / 'source'
    write_csv(source, '000001.SZ', [{'成交量': str(2**64)}, {'成交量': 'bad'}])
    target = tmp_path / 'out.parquet'
    with pytest.raises(pa.ArrowInvalid):
        pipeline.convert_day(source, {'sz': target}, DAY)
    assert not target.exists()


def test_volume_wrap_restores_each_boundary_and_keeps_small_correction(tmp_path):
    modulus = 2**32
    jump = {"当日累计成交量": "10", "成交量": str(20 - modulus), "成交额": "20",
            "最高价": "10100", "最低价": "9900"}
    high = {"当日累计成交量": str(modulus - 10)}
    path = write_csv(tmp_path, "600000.SH", [
        high, jump, high, jump, {"当日累计成交量": "9", "成交量": "-1"},
    ])
    events = []
    table = pipeline._read_stock(path, DAY, "600000.SH", anomaly_sink=events.append)
    assert table["total_volume"].type == pa.int64()
    assert table["total_volume"].to_pylist() == [
        modulus - 10, modulus + 10, 2 * modulus - 10, 2 * modulus + 10, 2 * modulus + 9]
    assert table["volume"].to_pylist() == [0, 20, 0, 20, -1]
    assert [e["source_row_no"] for e in events] == [2, 4]
    assert pipeline.restore_volume(table).equals(table)
    artifact = tmp_path / "depth.parquet"
    pq.write_table(table, artifact)
    assert review_depth(context(artifact), "sh").passed
    field = table.schema.field("total_volume")
    bad = table.set_column(table.schema.get_field_index(field.name), field,
                           pa.array([modulus - 10, 10, 1, 2, 3]))
    pq.write_table(bad, artifact)
    assert not review_depth(context(artifact), "sh").passed


def test_volume_wrap_without_price_evidence_blocks_conversion(tmp_path):
    path = write_csv(tmp_path, "600000.SH", [
        {"当日累计成交量": "4294967290"},
        {"当日累计成交量": "0", "成交量": "-4294967290", "成交笔数": "1"},
    ])
    with pytest.raises(ValueError, match="量价不符"):
        pipeline._read_stock(path, DAY, "600000.SH")


def test_midday_zero_snapshot_does_not_add_high_bits(tmp_path):
    path = write_csv(tmp_path, "600000.SH", [
        {"当日累计成交量": "3000000000"},
        {"时间": "113000000", "成交量": "-3000000000"},
        {"时间": "113002000", "当日累计成交量": "3000000001"},
    ])
    table = pipeline._read_stock(path, DAY, "600000.SH")
    assert table["total_volume"].to_pylist() == [3000000000, 0, 3000000001]
    artifact = tmp_path / "depth.parquet"
    pq.write_table(table, artifact)
    assert review_depth(context(artifact), "sh").passed


@pytest.mark.parametrize("amount", [0, 20])
def test_volume_wrap_zero_increment_needs_independent_evidence(tmp_path, amount):
    rows = [
        {"当日累计成交量": str(2**32 - 10), "当日成交额": "500", "成交笔数": "10"},
        {"当日累计成交量": "10", "成交量": "0", "成交额": str(amount),
         "当日成交额": "520", "成交笔数": "11", "最高价": "10100", "最低价": "9900"},
    ]
    path = write_csv(tmp_path, "600000.SH", rows)
    t = pipeline._read_stock(path, DAY, "600000.SH")
    assert t["volume"][1].as_py() == t["amount"][1].as_py() == 20
    assert sum(t["volume"].to_pylist()) == 2**32 + 10
    if amount == 0:
        assert sum(t["amount"].to_pylist()) == 520
    assert t["total_volume"][1].as_py() == 2**32 + 10
    assert pipeline.restore_volume(t).equals(t)
    rows[1]["成交笔数"] = "10"
    path = write_csv(tmp_path, "600001.SH", rows)
    with pytest.raises(ValueError, match="量价不符"):
        pipeline._read_stock(path, DAY, "600001.SH")
