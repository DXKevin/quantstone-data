from datetime import date
from io import BytesIO

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from test_collection import create_client, wait_for_job

from quantstone_data.collection_protocol import CollectionCancelled, CollectionContext
from quantstone_data.collectors.tushare_cn_stock import dividend as module
from quantstone_data.dataset_presets import DATASET_PRESETS
from quantstone_data.models import DatasetField, DatasetSchemaVersion
from quantstone_data.reviewer_types import ReviewContext
from quantstone_data.reviewers.tushare.cn.stock.dividend.reviewer import review

PRESET = next(p.contract for p in DATASET_PRESETS if p.contract.id == module.DATASET_ID)
FIELDS = [f.model_dump() for f in PRESET.fields]


def row(code="000001.SZ", **changes):
    return {
        **dict.fromkeys(module.SOURCE_FIELDS),
        "ts_code": code,
        "end_date": "20251231",
        "div_proc": "实施",
        "cash_div_tax": 0.12,
        **changes,
    }


def response(rows, fields, **extra):
    return {
        "code": 0,
        "data": {"fields": list(fields), "items": [[r[f] for f in fields] for r in rows], **extra},
    }


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    monkeypatch.setattr(module, "run_operation", lambda _key, _op, call, **kw: call())


def test_short_pages_and_source_duplicates(monkeypatch, tmp_path):
    offsets = []

    def post(_provider, _url, payload):
        offset = payload["params"]["offset"]
        offsets.append(offset)
        rows = [row(), row()] if offset == 0 else [row(div_proc="新阶段")] if offset == 2 else []
        return response(rows, module.SOURCE_FIELDS)

    monkeypatch.setattr(module, "post_json", post)
    monkeypatch.setattr(module, "_stock_codes", lambda ctx: {"000001.SZ"})
    result = module.collect(CollectionContext("run", tmp_path, "test"), {}, FIELDS)
    artifact = result.outputs[module.DATASET_ID][0]
    table = pq.read_table(artifact.path)
    assert offsets == [0, 2, 3]
    assert table["source_row_no"].to_pylist() == [1, 2, 3]
    assert table["ann_date"].null_count == 3
    assert table["end_date"].to_pylist() == [date(2025, 12, 31)] * 3
    schema = DatasetSchemaVersion(primary_key=",".join(PRESET.primary_key))
    schema.fields = [DatasetField(**f, position=i) for i, f in enumerate(FIELDS)]
    assert review(ReviewContext(artifact.path, schema)).passed


@pytest.mark.parametrize("failure", ["repeat", "missing", "width", "empty_more", "wrong_code"])
def test_invalid_pages_block_output(monkeypatch, tmp_path, failure):
    def post(_provider, _url, payload):
        fields = list(module.SOURCE_FIELDS)
        rows = [row("600000.SH" if failure == "wrong_code" else "000001.SZ")]
        if failure == "missing":
            fields.pop()
        data = response([] if failure == "empty_more" else rows, fields, has_more=True)
        if failure == "width":
            data["data"]["items"][0].pop()
        return data

    monkeypatch.setattr(module, "post_json", post)
    monkeypatch.setattr(module, "_stock_codes", lambda ctx: {"000001.SZ"})
    with pytest.raises(module.CollectionError):
        module.collect(CollectionContext("run", tmp_path, "test"), {}, FIELDS)
    assert not list(tmp_path.rglob("*.parquet"))


def test_all_stock_statuses_paged_and_previous_codes_refetched(monkeypatch, tmp_path):
    requests = []

    def post(_provider, _url, payload):
        params = payload["params"]
        requests.append((payload["api_name"], params))
        if payload["api_name"] == "stock_basic":
            codes = {"L": "000001.SZ", "D": "T600018.SH", "P": "000003.SZ"}
            r = {"ts_code": codes[params["list_status"]], "list_status": params["list_status"]}
            return response([r], ["ts_code", "list_status"], has_more=False)
        return response([row(params["ts_code"])], module.SOURCE_FIELDS, has_more=False)

    previous = tmp_path / "previous.parquet"
    pq.write_table(pa.table({"ts_code": ["920002.BJ"]}), previous)
    monkeypatch.setattr(module, "post_json", post)
    result = module.collect(CollectionContext("run", tmp_path, "test", previous), {}, FIELDS)
    assert result.provenance["queried_stocks"] == 4
    assert [p["list_status"] for api, p in requests if api == "stock_basic"] == ["L", "D", "P"]
    assert {p["ts_code"] for api, p in requests if api == "dividend"} == {
        "000001.SZ",
        "T600018.SH",
        "000003.SZ",
        "920002.BJ",
    }


def test_empty_existing_stock_blocks_replacement(monkeypatch, tmp_path):
    previous = tmp_path / "previous.parquet"
    pq.write_table(pa.table({"ts_code": ["000001.SZ"]}), previous)
    monkeypatch.setattr(module, "_stock_codes", lambda ctx: set())
    monkeypatch.setattr(module, "_pages", lambda *a: [])
    with pytest.raises(module.CollectionError, match="已有分红历史"):
        module.collect(CollectionContext("run", tmp_path / "new", "test", previous), {}, FIELDS)
    assert not (tmp_path / "new").exists()


def test_cancel_before_request(monkeypatch, tmp_path):
    monkeypatch.setattr(module, "post_json", lambda *a, **kw: pytest.fail("network after cancel"))
    context = CollectionContext("run", tmp_path, "test", cancel_requested=lambda: True)
    with pytest.raises(CollectionCancelled):
        module.collect(context, {}, FIELDS)


def test_page_limit_guard(monkeypatch, tmp_path):
    monkeypatch.setattr(module, "MAX_PAGES", 1)
    monkeypatch.setattr(module, "_request", lambda *a: ([row()], True))
    with pytest.raises(module.CollectionError, match="分页安全上限"):
        module._pages(
            CollectionContext("run", tmp_path, "test"), "dividend", {}, module.SOURCE_FIELDS
        )


@pytest.mark.parametrize(
    "change",
    [{"cash_div_tax": float("inf")}, {"ts_code": "bad"}, {"source_row_no": 2}, {"ts_code": None}],
)
def test_reviewer_rejects_invalid_data(tmp_path, change):
    values = {**row(), "end_date": date(2025, 12, 31), "source_row_no": 1, **change}
    schema = DatasetSchemaVersion(primary_key=",".join(PRESET.primary_key))
    schema.fields = [DatasetField(**f, position=i) for i, f in enumerate(FIELDS)]
    arrow_schema = pa.schema(
        [pa.field(f["name"], module.arrow_type(f["data_type"])) for f in FIELDS]
    )
    path = tmp_path / "bad.parquet"
    pq.write_table(pa.Table.from_pylist([values], schema=arrow_schema), path)
    assert not review(ReviewContext(path, schema)).passed


def test_full_chain_revisions_failures_and_schedule(monkeypatch, tmp_path):
    monkeypatch.setenv("TUSHARE_TOKEN", "test")
    monkeypatch.setattr(module, "_stock_codes", lambda ctx: {"000001.SZ", "920002.BJ"})
    version = [0]

    def pages(ctx, api, params, fields):
        if version[0] == 2 and params["ts_code"] == "920002.BJ":
            raise module.CollectionError("upstream failure")
        return [
            row(
                params["ts_code"],
                cash_div_tax=0.12 if version[0] == 0 else 0.25,
                div_proc="预案" if version[0] == 0 else "实施",
                ex_date=None if version[0] == 0 else "20260601",
            )
        ]

    monkeypatch.setattr(module, "_pages", pages)
    with create_client(tmp_path) as client:
        assert (
            client.post("/api/v1/datasets", json=PRESET.model_dump(mode="json")).status_code == 201
        )
        base = "/api/v1/datasets/" + module.DATASET_ID
        assert client.post(base + "/activate").status_code == 200
        for value in range(3):
            version[0] = value
            job = client.post(
                "/api/v1/collection-jobs",
                json={
                    "dataset_id": module.DATASET_ID,
                    "operation": "initial" if value == 0 else "incremental",
                    "input_method": "collector",
                },
            ).json()
            assert client.post(f"/api/v1/collection-jobs/{job['id']}/execute").status_code == 202
            done = wait_for_job(client, job["id"]).json()
            assert done["status"] == ("failed" if value == 2 else "succeeded")
            response_ = client.get(base + "/download", params={"ts_code": "000001.SZ"})
            assert response_.status_code == 200
            table = pq.read_table(BytesIO(response_.content))
            assert table.num_rows == 1
            assert table["cash_div_tax"][0].as_py() == (0.12 if value == 0 else 0.25)
            assert table["ex_date"][0].as_py() == (None if value == 0 else date(2026, 6, 1))
        schedule = client.post(
            "/api/v1/collection-schedules",
            json={"dataset_id": module.DATASET_ID, "frequency": "daily", "time_of_day": "22:10"},
        )
        assert schedule.status_code == 201
        assert schedule.json()["enabled"]
        assert client.get(base + "/coverage").json()["partition_count"] == 1


def test_snapshot_cooperative_cancellation_is_cancelled(monkeypatch, tmp_path):
    import threading

    entered, release = threading.Event(), threading.Event()
    monkeypatch.setenv("TUSHARE_TOKEN", "test")

    def stock_codes(context):
        entered.set()
        assert release.wait(5)
        assert context.job_id
        module._check_cancel(context)
        pytest.fail("cancel callback not set")

    monkeypatch.setattr(module, "_stock_codes", stock_codes)
    with create_client(tmp_path) as client:
        client.post("/api/v1/datasets", json=PRESET.model_dump(mode="json"))
        client.post("/api/v1/datasets/" + module.DATASET_ID + "/activate")
        job = client.post(
            "/api/v1/collection-jobs",
            json={
                "dataset_id": module.DATASET_ID,
                "operation": "initial",
                "input_method": "collector",
            },
        ).json()
        client.post(f"/api/v1/collection-jobs/{job['id']}/execute")
        assert entered.wait(5)
        try:
            assert client.post(f"/api/v1/collection-jobs/{job['id']}/cancel").status_code == 200
        finally:
            release.set()
        assert wait_for_job(client, job["id"]).json()["status"] == "cancelled"
        assert (
            client.get(
                "/api/v1/catalog/partitions", params={"dataset_id": module.DATASET_ID}
            ).json()
            == []
        )


def test_empty_new_stock_and_empty_market(monkeypatch, tmp_path):
    monkeypatch.setattr(module, "_stock_codes", lambda ctx: {"000001.SZ", "000002.SZ"})
    monkeypatch.setattr(
        module,
        "_pages",
        lambda ctx, api, params, fields: [row()] if params["ts_code"] == "000001.SZ" else [],
    )
    result = module.collect(CollectionContext("run", tmp_path, "test"), {}, FIELDS)
    assert result.provenance["empty_stocks"] == 1
    assert result.outputs[module.DATASET_ID][0].row_count == 1
    monkeypatch.setattr(module, "_pages", lambda *args: [])
    with pytest.raises(module.CollectionError, match="全市场结果为空"):
        module.collect(CollectionContext("next", tmp_path / "empty", "test"), {}, FIELDS)


@pytest.mark.parametrize("failure", ["empty_listed", "wrong_status", "duplicate", "bad_code"])
def test_invalid_stock_universe_is_not_published(monkeypatch, tmp_path, failure):
    def pages(ctx, api, params, fields):
        status = params["list_status"]
        if failure == "empty_listed" or status != "L":
            return []
        value = {
            "ts_code": "broken" if failure == "bad_code" else "000001.SZ",
            "list_status": "D" if failure == "wrong_status" else "L",
        }
        return [value, value] if failure == "duplicate" else [value]

    monkeypatch.setattr(module, "_pages", pages)
    with pytest.raises(module.CollectionError):
        module.collect(CollectionContext("run", tmp_path, "test"), {}, FIELDS)
    assert not list(tmp_path.rglob("*.parquet"))


def test_network_retry_is_per_page_with_shared_scope(monkeypatch, tmp_path):
    policies = []

    def run(key, operation, call, **kw):
        policies.append(
            (
                key,
                operation.rate_limit.scope,
                operation.rate_limit.calls,
                operation.retry.attempts,
                kw["job_id"],
            )
        )
        return call()

    monkeypatch.setattr(module, "run_operation", run)
    monkeypatch.setattr(module, "_request", lambda *args: ([row()], False))
    ctx = CollectionContext("run", tmp_path, "test", job_id="job")
    assert len(module._pages(ctx, "dividend", {"ts_code": "000001.SZ"}, module.SOURCE_FIELDS)) == 1
    assert policies == [("tushare_cn_stock", "dividend", 200, 5, "job")]
