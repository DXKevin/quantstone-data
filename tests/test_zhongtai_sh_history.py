import json
from pathlib import Path
from threading import Barrier, Event, Lock
from types import SimpleNamespace

import pytest

from quantstone_data.converters.zhongtai_sh_history import Batch, inventory


def make_batch(tmp_path, **overrides):
    args = SimpleNamespace(
        source=tmp_path / "raw", data_root=tmp_path / "data",
        work_root=tmp_path / "data/imports/history", api_url="http://test/api/v1",
        converter=tmp_path / "convert", min_free_gib=1, poll_seconds=0.001, workers=1,
    )
    for key, value in overrides.items():
        setattr(args, key, value)
    args.source.mkdir(exist_ok=True)
    return Batch(args)


def raw_day(batch, name):
    day = batch.args.source / name[:4] / name
    day.mkdir(parents=True)
    return day


def test_inventory_dates_and_invalid_year(tmp_path):
    batch = make_batch(tmp_path)
    raw_day(batch, "20150105")
    raw_day(batch, "20150202")
    assert [p.name for p in inventory(batch.args.source, "2015-02-01", "2015-12-31")] == [
        "20150202"
    ]
    (batch.args.source / "2015/20160101").mkdir()
    with pytest.raises(ValueError, match="年份"):
        inventory(batch.args.source, "2015-01-01", "2016-12-31")


def test_resume_split_output_and_skip_published(tmp_path, monkeypatch):
    batch = make_batch(tmp_path)
    day = raw_day(batch, "20150106")
    completed = batch.root / "201501/converted/20150106"
    completed.mkdir(parents=True)
    (completed / "l2_depth_etf.parquet").write_bytes(b"etf")
    stock = batch.root / "201501/stock/20150106/l2_depth_stock.parquet"
    stock.parent.mkdir(parents=True)
    stock.write_bytes(b"stock")
    monkeypatch.setattr("subprocess.run", lambda *a, **kw: pytest.fail("不应再次转换"))
    batch.prepare_day(day, {"stock": set(), "etf": set()})
    assert not completed.exists()
    assert stock.read_bytes() == b"stock"
    assert (batch.root / "201501/etf/20150106/l2_depth_etf.parquet").read_bytes() == b"etf"
    other = raw_day(batch, "20150107")
    batch.prepare_day(other, {"stock": {"2015-01-07"}, "etf": {"2015-01-07"}})


def test_disk_guard_and_partial_are_not_overwritten(tmp_path):
    batch = make_batch(tmp_path, min_free_gib=10**9)
    day = raw_day(batch, "20150106")
    with pytest.raises(RuntimeError, match="剩余空间"):
        batch.prepare_day(day, {"stock": set(), "etf": set()})
    partial = batch.root / "201501/converted/.20150106.partial"
    partial.mkdir()
    with pytest.raises(ValueError, match="partial"):
        batch.prepare_day(day, {"stock": set(), "etf": set()})
    assert partial.exists()


def test_review_rejection_cancellation_and_delayed_execute(tmp_path):
    batch = make_batch(tmp_path)
    calls = []
    bad = True
    polls = 0

    def call(path, payload=None):
        nonlocal polls
        calls.append(path)
        if path.endswith("manifest"):
            return {"files": [{"status": "invalid" if bad else "ready"}]}
        if path.endswith("execute"):
            return {"status": "review_ready"}
        polls += 1
        return {"id": "job", "status": "succeeded" if polls == 3 else "review_ready"}

    batch.api = SimpleNamespace(call=call)
    result = batch.wait_job({"id": "job", "status": "review_ready"}, execute=True)
    assert result["status"] == "review_ready"
    assert not any(p.endswith("execute") for p in calls)
    bad = False
    result = batch.wait_job({"id": "job", "status": "review_ready"}, execute=True)
    assert result["status"] == "succeeded"
    assert sum(p.endswith("execute") for p in calls) == 1
    with pytest.raises(InterruptedError, match="取消"):
        batch.wait_job({"id": "job", "status": "cancelled"}, execute=True)


@pytest.mark.parametrize("workers", [1, 2, 4, 8])
def test_batch_continues_bad_day_and_moves_month_via_api(tmp_path, monkeypatch, workers):
    batch = make_batch(tmp_path, workers=workers)
    days = [raw_day(batch, d) for d in ("20150106", "20150107", "20150202")]
    catalog = {"stock": [], "etf": []}
    jobs = {}
    executed = []

    def convert(cmd, **kwargs):
        day = Path(cmd[1]).name
        if day == "20150107":
            return SimpleNamespace(returncode=1)
        dest = Path(cmd[2]) / day
        dest.mkdir()
        for kind in catalog:
            (dest / f"l2_depth_{kind}.parquet").write_bytes(kind.encode())
        return SimpleNamespace(returncode=0)

    def call(path, payload=None):
        if path.startswith("/catalog/"):
            return catalog["stock" if ".stock." in path else "etf"]
        if path.startswith("/import-jobs?"):
            return list(jobs.values())
        if path == "/import-jobs":
            key = str(len(jobs))
            jobs[key] = {"id": key, "collection_job_id": f"c{key}", "status": "review_ready",
                         "parameters": payload, "error": None}
            return jobs[key]
        key = path.split("/")[2]
        job = jobs[key]
        if path.endswith("manifest"):
            return {"files": [{"status": "ready"}]}
        if path.endswith("execute"):
            executed.append(key)
            kind = "stock" if ".stock." in job["parameters"]["dataset_id"] else "etf"
            for source in Path(job["parameters"]["source_root"]).glob("*/*.parquet"):
                day = source.parent.name
                target = batch.args.data_root / "datasets" / kind / (day + ".parquet")
                target.parent.mkdir(parents=True, exist_ok=True)
                source.rename(target)
                catalog[kind].append({"partition_key": f"{day[:4]}-{day[4:6]}-{day[6:]}",
                                      "file_path": str(target.relative_to(batch.args.data_root)),
                                      "size_bytes": target.stat().st_size})
            job["status"] = "succeeded"
        return job

    batch.api = SimpleNamespace(call=call)
    monkeypatch.setattr("subprocess.run", convert)
    batch.run(days)
    assert batch.state["status"] == "finished_with_gaps"
    assert batch.state["missing"] == {k: ["2015-01-07"] for k in catalog}
    assert len(executed) == 4
    assert len(catalog["stock"]) == 2
    batch.run(days)  # 重新执行只重试失败日期，已发布文件和任务不重复。
    assert len(executed) == 4
    assert len(catalog["etf"]) == 2


@pytest.mark.parametrize("workers", [2, 4, 8, 10])
@pytest.mark.parametrize("stop_reason", ["STOP", "disk"])
def test_parallel_drains_started_days_without_starting_more(
    tmp_path, monkeypatch, stop_reason, workers,
):
    batch = make_batch(tmp_path, workers=workers)
    names = ("20150106", "20150107", "20150108", "20150109", "20150112",
             "20150113", "20150114", "20150115", "20150116", "20150119", "20150120")
    days = [raw_day(batch, d) for d in names[:workers + 1]]
    barrier = Barrier(workers, timeout=5)
    signalled = Event()
    fatal_seen = Event()
    started, finished = [], []
    save = batch.save

    def observe_save(event, **details):
        save(event, **details)
        if event == "conversion_stopped":
            fatal_seen.set()

    monkeypatch.setattr(batch, "save", observe_save)

    def prepare(source, published):
        started.append(source.name)
        barrier.wait()
        if source == days[0]:
            if stop_reason == "STOP":
                (batch.root / "STOP").touch()
            signalled.set()
            if stop_reason == "disk":
                raise RuntimeError("剩余空间不足")
        else:
            assert signalled.wait(5)
            if stop_reason == "disk":
                assert fatal_seen.wait(5)
        batch.save("converted", current_date=source.name)
        finished.append(source.name)

    monkeypatch.setattr(batch, "prepare_day", prepare)
    expected = InterruptedError if stop_reason == "STOP" else RuntimeError
    with pytest.raises(expected):
        batch.prepare_month(days, {"stock": set(), "etf": set()})
    assert set(started) == {p.name for p in days[:workers]}
    assert "20150107" in finished  # 另一日正常收尾，不能强杀或提前返回。
    assert batch.state["active_dates"] == []
    if stop_reason == "disk":
        assert "20150106" in batch.state["failures"]


@pytest.mark.parametrize("workers", [2, 4, 8, 10])
def test_parallel_failure_continues_and_import_waits_for_all_dates(tmp_path, monkeypatch, workers):
    batch = make_batch(tmp_path, workers=workers)
    names = ("20150106", "20150107", "20150108", "20150109", "20150112",
             "20150113", "20150114", "20150115", "20150116", "20150119", "20150120")
    days = [raw_day(batch, d) for d in names[:workers + 1]]
    barrier = Barrier(workers, timeout=5)
    lock = Lock()
    active = peak = 0
    finished, imports = [], []

    def prepare(source, published):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        try:
            if source in days[:workers]:
                barrier.wait()
            batch.save("converting", current_date=source.name)
            if source == days[0]:
                raise ValueError("损坏包")
        finally:
            with lock:
                active -= 1
                finished.append(source.name)

    def import_month(month, kind):
        assert active == 0
        assert set(finished) == {p.name for p in days}
        imports.append((month, kind))

    monkeypatch.setattr(batch, "prepare_day", prepare)
    monkeypatch.setattr(batch, "published", lambda kind: set())
    monkeypatch.setattr(batch, "recover_jobs", lambda month, kind: None)
    monkeypatch.setattr(batch, "import_month", import_month)
    batch.run(days)
    assert peak == workers
    assert batch.state["failures"] == {"20150106": "损坏包"}
    assert imports == [("201501", "stock"), ("201501", "etf")]
    assert batch.state["status"] == "finished_with_gaps"
    # 所有线程共享一个原子状态文件，事件必须都是完整JSON，不能互相截断。
    assert json.loads(batch.state_path.read_text())["active_dates"] == []
    events = (batch.root / "events.jsonl").read_text().splitlines()
    assert all(json.loads(line)["event"] for line in events)
