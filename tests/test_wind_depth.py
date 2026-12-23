import csv
from datetime import date
from types import SimpleNamespace

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from quantstone_data.collection_protocol import CollectionCancelled, CollectionContext
from quantstone_data.collector_registry import COLLECTORS
from quantstone_data.collectors.wind_depth import pipeline
from quantstone_data.collectors.wind_depth.schema import DATASET_IDS, FIELDS, SCHEMA, SOURCE_NAMES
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
        {"成交价": "9223372036854775808"},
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
    collector = COLLECTORS["l2_depth_baidu"]
    for market, dataset_id in DATASET_IDS.items():
        contract = presets[dataset_id]
        assert contract.market == market
        assert contract.primary_key == ["trade_date", "symbol", "source_row_no"]
        assert len(contract.fields) == 67
        for binding in contract.collection_bindings:
            assert set(collector.operations[binding.operation].datasets) == set(
                DATASET_IDS.values()
            )


def test_joint_collector_outputs_and_cache_cleanup(tmp_path, monkeypatch):
    source = tmp_path / "extracted"
    write_csv(source, "000001.SZ")
    write_csv(source, "600000.SH")

    def archive(day, target):
        target.parent.mkdir(parents=True, exist_ok=True)
        target.touch()

    monkeypatch.setattr(pipeline, "ensure_archive", archive)
    monkeypatch.setattr(pipeline, "extract_quotes", lambda *args: source)
    result = pipeline.collect_depth(
        CollectionContext("run", tmp_path / "staging", "", data_root=tmp_path),
        {"trade_date": DAY.isoformat()},
        [],
    )
    assert set(result.outputs) == set(DATASET_IDS.values())
    assert all(result.outputs[k][0].row_count == 1 for k in result.outputs)
    assert not source.exists()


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
    with pytest.raises(ValueError, match="部分股票缺少行情"):
        pipeline._quote_manifest(tmp_path / "day.7z", DAY)


def test_cancel_during_conversion_keeps_source_and_removes_partial(tmp_path, monkeypatch):
    source = tmp_path / "source"
    write_csv(source, "000001.SZ")
    write_csv(source, "600000.SH")
    archive = tmp_path / "cache/wind_depth/archives/202603/20260324.7z"
    archive.parent.mkdir(parents=True)
    archive.write_bytes(b"retained source")
    monkeypatch.setattr(pipeline, "ensure_archive", lambda *args: archive)
    monkeypatch.setattr(pipeline, "extract_quotes", lambda *args: source)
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


@pytest.mark.parametrize("invalid_market", [None, "sh"])
def test_joint_api_review_publish_and_filtered_read(tmp_path, monkeypatch, invalid_market):
    from test_collection import create_client, trade_calendar_payload, wait_for_job

    source = tmp_path / "source"
    write_csv(source, "000001.SZ", [{}, {"时间": "93003000"}])
    write_csv(source, "600000.SH")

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
    monkeypatch.setattr(pipeline, "ensure_archive", fake_archive)
    monkeypatch.setattr(pipeline, "extract_quotes", lambda *args: source)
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
            if preset.contract.id in DATASET_IDS.values():
                contract = preset.contract.model_dump(mode="json")
                assert client.post("/api/v1/datasets", json=contract).status_code == 201
                assert client.post(f"/api/v1/datasets/{contract['id']}/activate").status_code == 200
        result = run(DATASET_IDS["sz"])
        assert result["status"] == ("review_failed" if invalid_market else "succeeded"), result
        for dataset_id in DATASET_IDS.values():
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
