from datetime import date
from types import SimpleNamespace

from fastapi.testclient import TestClient

from quantstone_data.main import create_app
from quantstone_data.overview import build_coverage_cells, describe_review_errors

TODAY = date(2026, 11, 18)


def partition(key: str, rows: int = 100) -> SimpleNamespace:
    return SimpleNamespace(
        partition_key=key,
        row_count=rows,
        file_path=f"datasets/demo/delta/{key}.parquet",
    )


def test_coverage_cells_cover_all_states() -> None:
    dates = [date(2026, 11, 16), date(2026, 11, 17), date(2026, 11, 18)]
    partitions = {
        "2026-11-16": partition("2026-11-16"),
        "2026-11-17": partition("2026-11-17"),
    }
    missing_files = {"2026-11-17"}
    failures = {"2026-11-18": "频率超限"}

    cells, details = build_coverage_cells(
        dates,
        partitions,
        missing_files,
        failures,
        TODAY,
    )

    assert cells["2026-11-16"] == "complete"
    assert cells["2026-11-17"] == "abnormal"
    assert cells["2026-11-18"] == "failed"
    assert details["2026-11-16"]["row_count"] == 100
    assert details["2026-11-18"]["error"] == "频率超限"
    assert cells.get("2026-11-20") is None


def test_coverage_cells_mark_missing_partition() -> None:
    cells, details = build_coverage_cells(
        [date(2026, 11, 17)],
        {},
        set(),
        {},
        TODAY,
    )

    assert cells["2026-11-17"] == "missing"
    assert details == {}


def test_today_without_partition_is_pending() -> None:
    cells, _ = build_coverage_cells([TODAY], {}, set(), {}, TODAY)

    assert cells[TODAY.isoformat()] == "pending"


def test_describe_review_errors() -> None:
    text = describe_review_errors(
        [
            {"rule": "not_empty"},
            {
                "rule": "partition_matches_trade_date",
                "expected": "2026-11-18",
                "actual": ["2026-11-17"],
            },
        ]
    )

    assert "接口返回 0 行" in text
    assert "2026-11-18" in text


def test_coverage_endpoint_without_calendar_datasets(tmp_path) -> None:
    app = create_app(
        f"sqlite:///{(tmp_path / 'test.db').as_posix()}",
        data_root=tmp_path / "data",
    )
    with TestClient(app) as client:
        response = client.get("/api/v1/overview/coverage?days=30")

    assert response.status_code == 200
    body = response.json()
    assert body["dates"] == []
    assert body["datasets"] == []


def test_coverage_reads_only_visible_partitions_and_checks_shared_files_once(
    tmp_path, monkeypatch,
) -> None:
    from collections import Counter
    from datetime import timedelta
    from pathlib import Path

    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from quantstone_data import overview
    from quantstone_data.database import Base
    from quantstone_data.models import CatalogPartition, Dataset

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    today = date.today()
    dates = [today - timedelta(days=value) for value in range(29, -1, -1)]
    monkeypatch.setattr(overview, "_open_days", lambda *_: dates)
    checked = Counter()

    def is_file(path):
        checked[path.name] += 1
        return path.name != "missing.parquet"

    monkeypatch.setattr(Path, "is_file", is_file)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(data_root=tmp_path)))
    with Session(engine) as session:
        session.add(Dataset(
            id="demo.cn.stock.daily", provider="demo", region="cn", instrument="stock",
            dataset_name="daily", display_name="测试", status="active",
            storage_policy={"logical_partition_field": "trade_date",
                            "calendar_dataset_id": "demo.cn.stock.calendar"},
        ))
        session.flush()
        for index, day in enumerate(dates):
            path = "old.parquet" if index < 23 else "year.parquet"
            if index == 29:
                path = "missing.parquet"
            session.add(CatalogPartition(
                dataset_id="demo.cn.stock.daily", partition_key=day.isoformat(),
                file_path=path, row_count=10, size_bytes=100, sha256="test",
                collection_run_id="test",
            ))
        session.commit()
        body = overview.dataset_coverage(request, session, days=7)
    assert body["dates"] == [day.isoformat() for day in dates[-7:]]
    assert checked == {"year.parquet": 1, "missing.parquet": 1}
    assert body["datasets"][0]["summary"]["complete"] == 6
    assert body["datasets"][0]["summary"]["abnormal"] == 1
