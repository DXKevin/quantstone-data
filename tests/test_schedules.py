from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from quantstone_data import schedules
from quantstone_data.main import create_app
from quantstone_data.models import CollectionJob, CollectionSchedule
from quantstone_data.schedules import ScheduleInput, as_utc, next_run


def test_calendar_and_timezone():
    config = ScheduleInput(dataset_id="demo", time_of_day="08:00")
    assert next_run(config, datetime(2026, 12, 14, tzinfo=UTC)) == datetime(
        2026, 12, 15, tzinfo=UTC
    )
    config.frequency = "weekly"
    config.weekdays = [0]
    assert next_run(config, datetime(2026, 12, 14, tzinfo=UTC)).day == 21
    config.frequency = "monthly"
    config.day_of_month = 31
    assert next_run(config, datetime(2026, 2, 1, tzinfo=UTC)) == datetime(2026, 2, 28, tzinfo=UTC)
    with pytest.raises(ValueError):
        ScheduleInput(dataset_id="demo", frequency="weekly", weekdays=[])
    with pytest.raises(ValueError):
        ScheduleInput(dataset_id="demo", time_of_day="24:00")


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(schedules.CollectionScheduler, "_loop", lambda self: self.stop_event.wait())
    app = create_app(f"sqlite:///{tmp_path / 'test.db'}", data_root=tmp_path / "data")
    with TestClient(app) as client:
        contract = next(
            p["contract"]
            for p in client.get("/api/v1/dataset-presets").json()
            if p["contract"]["id"] == "tushare.cn.stock.stock_basic"
        )
        assert client.post("/api/v1/datasets", json=contract).status_code == 201
        dataset_id = contract["id"]
        assert client.post(f"/api/v1/datasets/{dataset_id}/activate").status_code == 200
        payload = {"dataset_id": dataset_id, "time_of_day": "18:00"}
        assert client.post("/api/v1/collection-schedules", json=payload).status_code == 409
        with app.state.session_factory() as session:
            session.add(
                CollectionJob(
                    id="initial",
                    dataset_id=dataset_id,
                    operation="initial",
                    input_method="collector",
                    status="succeeded",
                    parameters={},
                )
            )
            session.commit()
        yield app, client, payload


def test_crud_and_validation(setup):
    app, client, payload = setup
    created = client.post("/api/v1/collection-schedules", json=payload)
    assert created.status_code == 201, created.text
    item = created.json()
    url = f"/api/v1/collection-schedules/{item['id']}"
    assert item["timezone"] == "Asia/Shanghai"
    assert item["next_run_at"].endswith("+00:00")
    assert client.post("/api/v1/collection-schedules", json=payload).status_code == 409
    assert client.patch(url, json={"enabled": False}).json()["next_run_at"] is None
    assert client.patch(url, json={"enabled": True}).json()["next_run_at"]
    assert (
        client.put(url, json={**payload, "frequency": "monthly", "day_of_month": 31}).status_code
        == 200
    )
    assert client.put(url, json={**payload, "end_date_offset_days": 1}).status_code == 422
    assert client.delete(url).status_code == 204
    assert client.get("/api/v1/collection-schedules").json() == []


def test_dispatch_coalesces_skips_busy_and_preserves_history(setup, monkeypatch):
    app, client, payload = setup
    item = client.post("/api/v1/collection-schedules", json=payload).json()
    now = datetime(2026, 12, 14, 12, tzinfo=UTC)

    def due():
        with app.state.session_factory() as session:
            schedule = session.get(CollectionSchedule, item["id"])
            schedule.next_run_at = datetime(2026, 12, 1, tzinfo=UTC)
            session.commit()

    calls = []

    def enqueue(job_id, state, session):
        calls.append(job_id)
        job = session.get(CollectionJob, job_id)
        job.status = "queued"
        session.commit()

    monkeypatch.setattr(schedules, "enqueue_collection_job", enqueue)
    due()
    app.state.collection_scheduler.tick(now)
    schedules.CollectionScheduler(app.state).tick(now)
    assert len(calls) == 1
    with app.state.session_factory() as session:
        job = session.get(CollectionJob, calls[0])
        assert job.operation == "incremental"
        assert job.schedule_id == item["id"]
        assert as_utc(job.scheduled_for).day == 1
    due()
    app.state.collection_scheduler.tick(now)
    assert len(calls) == 1
    assert client.get("/api/v1/collection-schedules").json()[0]["last_status"] == "skipped"
    with app.state.session_factory() as session:
        session.get(CollectionJob, calls[0]).status = "succeeded"
        session.commit()
    due()

    def fail(*args):
        raise RuntimeError("executor unavailable")

    monkeypatch.setattr(schedules, "enqueue_collection_job", fail)
    app.state.collection_scheduler.tick(now)
    latest = client.get("/api/v1/collection-schedules").json()[0]
    assert latest["last_status"] == "failed"
    assert latest["last_job_status"] == "failed"
    assert client.delete(f"/api/v1/collection-schedules/{item['id']}").status_code == 204
    with app.state.session_factory() as session:
        assert len(list(session.scalars(select(CollectionJob)))) == 3


def test_paused_schedule_blocks_dataset_deletion_and_does_not_fire(setup, monkeypatch):
    app, client, payload = setup
    item = client.post("/api/v1/collection-schedules", json={**payload, "enabled": False}).json()
    review = client.post(
        "/api/v1/datasets/deletion-review", json={"dataset_ids": [payload["dataset_id"]]}
    ).json()
    assert not review["can_delete"]
    assert any("定时任务" in blocker for blocker in review["blockers"])
    monkeypatch.setattr(schedules, "enqueue_collection_job", lambda *args: pytest.fail("paused"))
    app.state.collection_scheduler.tick(datetime(2030, 1, 1, tzinfo=UTC))
    assert client.get("/api/v1/collection-schedules").json()[0]["last_triggered_at"] is None
    client.delete(f"/api/v1/collection-schedules/{item['id']}")


def test_restart_recovers_committed_but_not_enqueued_job(setup):
    app, _, payload = setup
    with app.state.session_factory() as session:
        session.add(
            CollectionJob(
                id="orphan",
                dataset_id=payload["dataset_id"],
                operation="incremental",
                input_method="collector",
                status="created",
                parameters={},
                schedule_id="old-plan",
            )
        )
        session.commit()
    scheduler = schedules.CollectionScheduler(app.state)
    scheduler.start()
    scheduler.shutdown()
    with app.state.session_factory() as session:
        assert session.get(CollectionJob, "orphan").status == "failed"


def test_scheduled_job_runs_review_and_publishes_snapshot(setup, monkeypatch):
    import time

    from quantstone_data.models import CatalogPartition

    app, client, payload = setup
    monkeypatch.setenv("TUSHARE_TOKEN", "test-token")
    monkeypatch.setattr(
        "quantstone_data.collectors.tushare_cn_stock.stock_basic.call_api",
        lambda token, status, fields: [{"ts_code": f"test-{status}", "list_status": status}],
    )
    item = client.post("/api/v1/collection-schedules", json=payload).json()
    with app.state.session_factory() as session:
        session.get(CollectionSchedule, item["id"]).next_run_at = datetime(2020, 1, 1, tzinfo=UTC)
        session.commit()
    app.state.collection_scheduler.tick()
    job_id = client.get("/api/v1/collection-schedules").json()[0]["last_job_id"]
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        job = client.get(f"/api/v1/collection-jobs/{job_id}").json()
        if job["status"] in {"succeeded", "failed", "review_failed"}:
            break
        time.sleep(0.01)
    assert job["status"] == "succeeded", job
    assert job["scheduled_for"].endswith("+00:00")
    with app.state.session_factory() as session:
        partition = session.scalar(select(CatalogPartition))
        assert partition.partition_key == "snapshot"
        assert partition.row_count == 3
        assert (app.state.data_root / partition.file_path).is_file()
