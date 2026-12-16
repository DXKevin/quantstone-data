import json
import sqlite3
from datetime import date

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from quantstone_data.collection_protocol import CollectionContext
from quantstone_data.collectors.tushare_cn_etf import pcf, pcf_disclosure
from quantstone_data.collectors.tushare_cn_stock.stock_basic import CollectionError
from quantstone_data.database import Base, create_session_factory
from quantstone_data.dataset_presets import DATASET_PRESETS
from quantstone_data.execution import reset_rate_limiters
from quantstone_data.migrations.pcf_ann_date import (
    DATASETS,
    apply,
    connect,
    digest,
    prepare,
    snapshot,
)
from quantstone_data.models import CatalogFile, CatalogPartition, Dataset, DatasetSchemaVersion


@pytest.fixture(autouse=True)
def limits():
    reset_rate_limiters()
    yield
    reset_rate_limiters()


def test_ann_collection_merges_trade_days_filters_and_caches(tmp_path, monkeypatch):
    api = "etf_bs_sh_detail"
    preset = next(p.contract for p in DATASET_PRESETS if p.contract.id == DATASETS[0])
    calls = []

    def request(_api, token, params, fields):
        assert "ann_date" not in params and "trade_date" not in params
        calls.append(params.copy())
        if params["offset"]:
            return []
        return [
            {"trade_date": "20261211", "ann_date": "20261216", "ts_code": "510300.SH"},
            {"trade_date": "20261215", "ann_date": "20261216", "ts_code": "510300.SH"},
            {"trade_date": "20261215", "ann_date": "20261217", "ts_code": "510300.SH"},
        ]

    monkeypatch.setattr(pcf, "_request", request)
    context = CollectionContext("run", tmp_path / "run", "token", partition_field="ann_date")
    result = pcf.collect(
        api, context, {"trade_date": "2026-12-16"}, [f.model_dump() for f in preset.fields]
    )
    artifact = result.outputs[preset.id][0]
    table = pq.ParquetFile(artifact.path).read()
    assert artifact.partition == {"ann_date": "2026-12-16"}
    assert table.num_rows == 2
    assert set(table["trade_date"].to_pylist()) == {date(2026, 12, 11), date(2026, 12, 15)}
    assert preset.time_field == "ann_date"
    assert calls[0]["start_date"] == "20261116"
    pcf.collect(api, context, {"trade_date": "2026-12-16"}, [f.model_dump() for f in preset.fields])
    assert len(calls) == 2


@pytest.mark.parametrize("problem", ["ignored_filter", "duplicate", "null_date"])
def test_disclosure_bad_source_rejected(tmp_path, monkeypatch, problem):
    row = {"trade_date": "20261215", "ann_date": "20261216", "ts_code": "510300.SH"}
    if problem == "ignored_filter":
        row["trade_date"] = "20200101"
    if problem == "null_date":
        row["ann_date"] = None
    monkeypatch.setattr(pcf, "_request", lambda *a: [row])
    with pytest.raises(CollectionError):
        pcf_disclosure.fetch_range(
            "etf_bs_sh_detail",
            CollectionContext("r", tmp_path, "t"),
            date(2026, 12, 15),
            date(2026, 12, 15),
            list(row),
        )


@pytest.fixture
def migration(tmp_path):
    database, root, audit = tmp_path / "db.sqlite", tmp_path / "data", tmp_path / "audit"
    root.mkdir()
    factory = create_session_factory(f"sqlite:///{database}")
    Base.metadata.create_all(factory.kw["bind"])
    with factory() as session:
        for dataset in DATASETS:
            session.add(
                Dataset(
                    id=dataset,
                    provider="tushare",
                    region="cn",
                    instrument="etf",
                    dataset_name=dataset.split(".")[-1],
                    display_name=dataset,
                    storage_policy={"layout": "daily", "logical_partition_field": "trade_date"},
                )
            )
            session.flush()
            session.add(
                DatasetSchemaVersion(dataset_id=dataset, version=1, time_field="trade_date")
            )
            for i, day in enumerate(("2026-12-11", "2026-12-14")):
                path = root / f"{dataset}-{day}.parquet"
                # 一个交易日对应两披露日；一个披露日汇合两个交易日。
                rows = [date(2026, 12, 14), date(2026, 12, 15)] if i == 0 else [date(2026, 12, 15)]
                pq.write_table(
                    pa.table(
                        {
                            "trade_date": [date.fromisoformat(day)] * len(rows),
                            "ann_date": rows,
                            "ts_code": ["510300.SH"] * len(rows),
                            "value": [None] * len(rows),
                        }
                    ),
                    path,
                )
                file = CatalogFile(
                    dataset_id=dataset,
                    path=path.name,
                    row_count=len(rows),
                    size_bytes=path.stat().st_size,
                    sha256=digest(path),
                )
                session.add(file)
                session.flush()
                session.add(
                    CatalogPartition(
                        dataset_id=dataset,
                        partition_key=day,
                        file_path=path.name,
                        file_id=file.id,
                        row_count=len(rows),
                        size_bytes=file.size_bytes,
                        sha256=file.sha256,
                        collection_run_id="old",
                    )
                )
        session.commit()
    yield database, root, audit
    factory.kw["bind"].dispose()


def test_migration_preserves_values_and_atomically_switches_both(migration):
    database, root, audit = migration
    plan = prepare(database, root, audit)
    with connect(database) as db:
        assert snapshot(db, DATASETS[0]) == plan["datasets"][DATASETS[0]]["before"]
    apply(database, root, audit)
    apply(database, root, audit)
    with connect(database) as db:
        for dataset in DATASETS:
            current = snapshot(db, dataset)
            assert (
                json.loads(current["dataset"]["storage_policy"])["logical_partition_field"]
                == "ann_date"
            )
            assert current["schemas"][0]["time_field"] == "ann_date"
            assert [(p["partition_key"], p["row_count"]) for p in current["partitions"]] == [
                ("2026-12-14", 1),
                ("2026-12-15", 2),
            ]
            for old in plan["datasets"][dataset]["before"]["partitions"]:
                assert digest(root / old["file_path"]) == old["sha256"]


@pytest.mark.parametrize("problem", ["stale", "corrupt", "active", "transaction_error"])
def test_migration_refuses_unsafe_cutover(migration, problem):
    database, root, audit = migration
    plan = prepare(database, root, audit)
    with connect(database) as db:
        if problem == "stale":
            db.execute("UPDATE datasets SET display_name='changed' WHERE id=?", (DATASETS[1],))
        elif problem == "active":
            db.execute(
                "INSERT INTO collection_jobs (id,dataset_id,operation,input_method,status,"
                "parameters,created_at,updated_at) VALUES ('job',?,'repair','collector',"
                "'running','{}','2026-12-16','2026-12-16')",
                (DATASETS[1],),
            )
        elif problem == "transaction_error":
            db.execute(
                "CREATE TRIGGER fail_update BEFORE UPDATE ON dataset_schema_versions "
                "BEGIN SELECT RAISE(ABORT, 'test failure'); END"
            )
        db.commit()
        before = [snapshot(db, d) for d in DATASETS]
    if problem == "corrupt":
        (root / plan["datasets"][DATASETS[0]]["outputs"][0]["file_path"]).write_bytes(b"corrupt")
    with pytest.raises((ValueError, sqlite3.IntegrityError)):
        apply(database, root, audit)
    with connect(database) as db:
        assert [snapshot(db, d) for d in DATASETS] == before


def test_rollback_restores_old_catalog_without_deleting_files(migration):
    from quantstone_data.migrations.pcf_ann_date import rollback

    database, root, audit = migration
    plan = prepare(database, root, audit)
    apply(database, root, audit)
    rollback(database, root, audit)
    with connect(database) as db:
        for dataset, item in plan["datasets"].items():
            state = snapshot(db, dataset)
            assert state["dataset"] == item["before"]["dataset"]
            assert state["schemas"] == item["before"]["schemas"]
            assert [
                (p["partition_key"], p["file_path"], p["row_count"]) for p in state["partitions"]
            ] == [
                (p["partition_key"], p["file_path"], p["row_count"])
                for p in item["before"]["partitions"]
            ]
            assert all((root / p["file_path"]).exists() for p in item["outputs"])


def test_rollback_refuses_new_data(migration):
    from quantstone_data.migrations.pcf_ann_date import rollback

    database, root, audit = migration
    prepare(database, root, audit)
    apply(database, root, audit)
    with connect(database) as db:
        db.execute("UPDATE catalog_partitions SET row_count=row_count+1")
        db.commit()
        before = [snapshot(db, d) for d in DATASETS]
    with pytest.raises(ValueError, match="已有分区更新"):
        rollback(database, root, audit)
    with connect(database) as db:
        assert [snapshot(db, d) for d in DATASETS] == before


def test_legacy_trade_task_cannot_be_reinterpreted():
    from fastapi import HTTPException

    from quantstone_data.collection import _execute_daily_job, retry_collection_job
    from quantstone_data.models import CollectionJob

    job = CollectionJob(parameters={"legacy_partition_field": "trade_date"})

    class Session:
        def get(self, *args):
            return job

    with pytest.raises(HTTPException, match="请按披露日新建任务"):
        retry_collection_job("old", Session())
    with pytest.raises(HTTPException, match="请按披露日新建任务"):
        _execute_daily_job(job, None, None, None, None, None)
