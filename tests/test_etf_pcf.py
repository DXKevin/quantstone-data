from datetime import date, timedelta

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from quantstone_data.collection_protocol import CollectionContext
from quantstone_data.collector_registry import get_operation
from quantstone_data.collectors.tushare_cn_etf import pcf
from quantstone_data.collectors.tushare_cn_stock.stock_basic import CollectionError
from quantstone_data.dataset_presets import DATASET_PRESETS
from quantstone_data.execution import reset_rate_limiters
from quantstone_data.field_types import arrow_type
from quantstone_data.models import DatasetField, DatasetSchemaVersion
from quantstone_data.reviewer_registry import review_dataset
from quantstone_data.reviewer_types import ReviewContext


def contract(api):
    return next(p.contract for p in DATASET_PRESETS if p.contract.dataset_name == api)


def schema_for(api):
    c = contract(api)
    schema = DatasetSchemaVersion(
        version=1, primary_key=",".join(c.primary_key), time_field="trade_date"
    )
    schema.fields = [DatasetField(**f.model_dump(), position=i) for i, f in enumerate(c.fields)]
    return schema


def row_for(api, n=0):
    row = {f.name: None for f in contract(api).fields}
    row.update(
        trade_date="20261211",
        ts_code=f"{510000 + n:06d}.SH" if "sh" in api else f"{159000 + n:06d}.SZ",
    )
    if api.endswith("_cons"):
        row.update(
            con_code="ZTS",
            con_name="境外成分",
            qty="0.0",
            sub_flag="必须",
            cpr="-",
            rdr=-1.0,
            exchange="NYSE",
        )
    else:
        row.update(
            ann_date="20261214",
            pre_cash_component="-123.45",
            creation_limit="不限额",
            creation_redemption_unit="1000000.0",
            estimated_cash_component=-10.0,
        )
        if "etf_class" in row:
            row["etf_class"] = "01"
    return row


@pytest.fixture(autouse=True)
def clear_limiters():
    reset_rate_limiters()
    yield
    reset_rate_limiters()


@pytest.mark.parametrize("api", pcf.API_NAMES)
def test_all_pages_normalize_and_review(api, tmp_path, monkeypatch):
    offsets = []

    def call(name, token, day, offset, fields, ts_code=None):
        assert name == api and day == "20261211"
        offsets.append(offset)
        return (
            [
                {
                    **row_for(api, offset),
                    **({"ts_code": ts_code, "con_code": f"ZTS{offset}"} if ts_code else {}),
                }
            ]
            if offset < 2
            else []
        )

    monkeypatch.setattr(
        pcf,
        "_basket_codes",
        lambda token, suffix: ["510000.SH" if suffix == ".SH" else "159000.SZ"],
    )
    monkeypatch.setattr(pcf, "_call_page", call)
    c = contract(api)
    result = pcf.collect(
        api,
        CollectionContext("run", tmp_path, "token"),
        {"trade_date": "2026-12-11"},
        [f.model_dump() for f in c.fields],
    )
    assert offsets == [0, 1, 2]  # 短页继续直到空页，避免代理缩小上限导致漏采。
    artifact = result.outputs[c.id][0]
    table = pq.ParquetFile(artifact.path).read()
    assert table.num_rows == 2
    assert table["trade_date"].to_pylist() == [date(2026, 12, 11)] * 2
    if api.endswith("_cons"):
        assert table["qty"].to_pylist() == [0, 0]
        assert table["cpr"].null_count == 2
        assert table["rdr"].to_pylist() == [-1.0, -1.0]
    else:
        assert table["pre_cash_component"].to_pylist() == ["-123.45"] * 2
        assert table["ann_date"].to_pylist() == [date(2026, 12, 14)] * 2
    report = review_dataset(c.id, ReviewContext(artifact.path, schema_for(api), date(2026, 12, 11)))
    assert report.passed, report.errors
    for purpose in ("initial", "incremental", "repair"):
        operation = get_operation("tushare_cn_etf", f"{api}_{purpose}")
        assert operation.datasets == (c.id,)


def test_repeated_page_fails_instead_of_publishing(tmp_path, monkeypatch):
    api = "etf_sh_cons"
    monkeypatch.setattr(pcf, "_basket_codes", lambda *args: ["510000.SH"])
    monkeypatch.setattr(pcf, "_call_page", lambda *args: [row_for(api)])
    with pytest.raises(CollectionError, match="分页未推进"):
        pcf.collect(
            api,
            CollectionContext("run", tmp_path, "token"),
            {"trade_date": "2026-12-11"},
            [f.model_dump() for f in contract(api).fields],
        )
    assert not list(tmp_path.rglob("*.parquet"))


@pytest.mark.parametrize(
    "body",
    [
        {"code": -2001, "msg": "Invalid token"},
        {"code": 0, "data": None},
        {"code": 0, "data": {"fields": ["ts_code"], "items": [["510300.SH"]]}},
        {"code": 0, "data": {"fields": ["ts_code", "trade_date"], "items": [["510300.SH"]]}},
    ],
)
def test_bad_response_is_not_silently_empty(body, monkeypatch):
    monkeypatch.setattr(pcf, "post_json", lambda *args, **kwargs: body)
    with pytest.raises(CollectionError):
        pcf._call_page("etf_sh_cons", "token", "20261211", 0, ["ts_code", "trade_date"])


def test_request_uses_configured_url_and_date(monkeypatch):
    monkeypatch.setenv("TUSHARE_API_URL", "https://api.tushare.pro")

    def post(provider, url, payload, *, timeout):
        assert timeout == 15
        assert provider == "tushare" and url == "https://api.tushare.pro"
        assert payload["api_name"] == "etf_sz_cons"
        assert payload["params"] == {"trade_date": "20261211", "offset": 3000, "limit": 3000}
        return {"code": 0, "data": {"fields": [], "items": []}}

    monkeypatch.setattr(pcf, "post_json", post)
    assert pcf._call_page("etf_sz_cons", "token", "20261211", 3000, ["ts_code"]) == []


@pytest.mark.parametrize(
    "problem", ["duplicate", "wrong_date", "wrong_market", "negative_qty", "empty"]
)
def test_reviewer_rejects_bad_partition(problem, tmp_path):
    api = "etf_sh_cons"
    c = contract(api)
    row = {f.name: pcf._normalize(row_for(api)[f.name], f.data_type) for f in c.fields}
    if problem == "wrong_date":
        row["trade_date"] = date(2026, 12, 10)
    if problem == "wrong_market":
        row["ts_code"] = "159000.SZ"
    if problem == "negative_qty":
        row["qty"] = -1
    rows = [] if problem == "empty" else [row, row] if problem == "duplicate" else [row]
    schema = pa.schema([pa.field(f.name, arrow_type(f.data_type), f.nullable) for f in c.fields])
    path = tmp_path / "bad.parquet"
    pq.write_table(pa.Table.from_pylist(rows, schema=schema), path)
    report = review_dataset(c.id, ReviewContext(path, schema_for(api), date(2026, 12, 11)))
    assert not report.passed


def test_integer_quantity_is_not_truncated():
    with pytest.raises(ValueError, match="不能截断"):
        pcf._normalize("1.5", "int64")


@pytest.mark.parametrize("api", pcf.API_NAMES)
def test_api_initial_incremental_repair_and_read(api, tmp_path, monkeypatch):
    import time

    from fastapi.testclient import TestClient

    from quantstone_data.main import create_app
    from quantstone_data.models import CatalogPartition

    app = create_app(f"sqlite:///{tmp_path / 'test.db'}", data_root=tmp_path / "data")
    monkeypatch.setenv("TUSHARE_TOKEN", "test")
    calls = []

    def page(name, token, day, offset, fields, ts_code=None):
        calls.append((day, offset))
        trade = (day if api.endswith("_cons") else
                 (date.fromisoformat(day) - timedelta(days=1)).strftime("%Y%m%d"))
        return [{**row_for(api), "trade_date": trade, "ann_date": day}] if offset == 0 else []

    monkeypatch.setattr(
        pcf,
        "_basket_codes",
        lambda token, suffix: ["510000.SH" if suffix == ".SH" else "159000.SZ"],
    )
    monkeypatch.setattr(pcf, "_call_page", page)
    monkeypatch.setattr(
        pcf, "_request",
        lambda name, token, params, fields: page(
            name, token, params["end_date"], params["offset"], fields, params.get("ts_code")
        ),
    )
    with TestClient(app) as client:
        cal = contract("trade_cal")
        assert client.post("/api/v1/datasets", json=cal.model_dump(mode="json")).status_code == 201
        assert client.post(f"/api/v1/datasets/{cal.id}/activate").status_code == 200
        path = app.state.data_root / "calendar.parquet"
        path.parent.mkdir(exist_ok=True)
        pq.write_table(
            pa.table({"cal_date": [date(2026, 12, 11), date(2026, 12, 14)], "is_open": [1, 1]}),
            path,
        )
        with app.state.session_factory() as session:
            session.add(
                CatalogPartition(
                    dataset_id=cal.id,
                    partition_key="snapshot",
                    file_path="calendar.parquet",
                    row_count=2,
                    size_bytes=path.stat().st_size,
                    sha256="test",
                    collection_run_id="calendar",
                )
            )
            session.commit()
        c = contract(api)
        assert client.post("/api/v1/datasets", json=c.model_dump(mode="json")).status_code == 201
        assert client.post(f"/api/v1/datasets/{c.id}/activate").status_code == 200
        for purpose in ("initial", "incremental", "repair"):
            payload = {"dataset_id": c.id, "operation": purpose, "input_method": "collector"}
            if purpose == "incremental":
                payload["parameters"] = {"end_date": "2026-12-14"}
            else:
                payload.update(start_date="2026-12-11", end_date="2026-12-11")
            created = client.post("/api/v1/collection-jobs", json=payload)
            assert created.status_code == 201, created.text
            job_id = created.json()["id"]
            assert client.post(f"/api/v1/collection-jobs/{job_id}/execute").status_code == 202
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                job = client.get(f"/api/v1/collection-jobs/{job_id}").json()
                if job["status"] in {"succeeded", "failed", "review_failed"}:
                    break
                time.sleep(0.01)
            assert job["status"] == "succeeded", job
        days = (["20261211", "20261214", "20261211"] if api.endswith("_cons")
                else ["20261211", "20261212", "20261214", "20261211"])
        assert calls == [(day, offset) for day in days for offset in (0, 1)]
        response = client.get(f"/api/v1/datasets/{c.id}/rows?start=2026-12-11&end=2026-12-14")
        assert response.status_code == 200, response.text
        assert len(response.json()["rows"]) == 2
        if not api.endswith("_cons"):
            assert {row["ann_date"] for row in response.json()["rows"]} == {
                "2026-12-11", "2026-12-14"}
            assert {row["trade_date"] for row in response.json()["rows"]} == {
                "2026-12-10", "2026-12-13"}
        download = client.get(f"/api/v1/datasets/{c.id}/download?start=2026-12-11&end=2026-12-14")
        assert download.status_code == 200
        assert pq.read_table(pa.BufferReader(download.content)).num_rows == 2


def test_basket_universe_includes_all_statuses_and_filters_only_market(monkeypatch):
    requested = []

    def request(api, token, params, fields):
        requested.append((params["list_status"], params["offset"]))
        if params["offset"]:
            return []
        return [
            {
                "ts_code": {"L": "510300.SH", "D": "510301.SH", "P": "510302.SH"}[
                    params["list_status"]
                ]
            },
            {"ts_code": "159000.SZ"},
        ]

    monkeypatch.setattr(pcf, "_request", request)
    assert pcf._basket_codes("token", ".SH") == ["510300.SH", "510301.SH", "510302.SH"]
    assert requested == [(status, offset) for status in ("L", "D", "P") for offset in (0, 2)]


def test_basket_rejects_ignored_etf_filter(monkeypatch):
    monkeypatch.setattr(pcf, "_call_page", lambda *args: [row_for("etf_sh_cons")])
    with pytest.raises(CollectionError, match="未按 ETF 代码过滤"):
        pcf._fetch_pages("etf_sh_cons", "token", "2026-12-11", ["ts_code"], "510999.SH")


def test_range_cancel_retry_reuses_cache_and_publishes_daily(tmp_path, monkeypatch):
    import time

    from fastapi.testclient import TestClient

    from quantstone_data.collection import _CANCEL_REQUESTS
    from quantstone_data.collectors.tushare_cn_etf import pcf_range
    from quantstone_data.main import create_app
    from quantstone_data.models import CatalogPartition

    api = "etf_sh_cons"
    app = create_app(f"sqlite:///{tmp_path / 'test.db'}", data_root=tmp_path / "data")
    monkeypatch.setenv("TUSHARE_TOKEN", "test")
    monkeypatch.setattr(pcf, "_basket_codes", lambda *a: ["510000.SH", "510001.SH"])
    calls = []
    cancel_once = True

    def fetch(name, context, code, start, end, fields):
        nonlocal cancel_once
        assert start == date(2026, 12, 11) and end == date(2026, 12, 14)
        calls.append(code)
        if code == "510001.SH" and cancel_once:
            cancel_once = False
            _CANCEL_REQUESTS.add(context.job_id)
            pcf_range.check_cancel(context)
        return [{**row_for(api), "ts_code": code, "trade_date": day}
                for day in ["20261211", "20261214"]]

    monkeypatch.setattr(pcf_range, "fetch_range", fetch)

    def wait(client, job_id):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            job = client.get(f"/api/v1/collection-jobs/{job_id}").json()
            if job["status"] not in {"running", "queued"}:
                return job
            time.sleep(.01)
        pytest.fail("job did not finish")

    with TestClient(app) as client:
        cal = contract("trade_cal")
        assert client.post("/api/v1/datasets", json=cal.model_dump(mode="json")).status_code == 201
        assert client.post(f"/api/v1/datasets/{cal.id}/activate").status_code == 200
        path = app.state.data_root / "calendar.parquet"
        path.parent.mkdir(exist_ok=True)
        pq.write_table(pa.table({"cal_date": [date(2026, 12, 11), date(2026, 12, 14)],
                                "is_open": [1, 1]}), path)
        with app.state.session_factory() as session:
            session.add(CatalogPartition(dataset_id=cal.id, partition_key="snapshot",
                        file_path="calendar.parquet", row_count=2, size_bytes=path.stat().st_size,
                        sha256="test", collection_run_id="calendar"))
            session.commit()
        c = contract(api)
        assert client.post("/api/v1/datasets", json=c.model_dump(mode="json")).status_code == 201
        assert client.post(f"/api/v1/datasets/{c.id}/activate").status_code == 200
        job = client.post("/api/v1/collection-jobs", json={
            "dataset_id": c.id, "operation": "initial", "input_method": "collector",
            "start_date": "2026-12-11", "end_date": "2026-12-14",
        }).json()
        assert client.post(f"/api/v1/collection-jobs/{job['id']}/execute").status_code == 202
        assert wait(client, job["id"])["status"] == "cancelled"
        original_cache = app.state.data_root / "staging" / job["id"] / "_range_cache"
        assert original_cache.is_dir()
        retry = client.post(f"/api/v1/collection-jobs/{job['id']}/retry")
        assert retry.status_code == 201
        retry_id = retry.json()["id"]
        assert client.post(f"/api/v1/collection-jobs/{retry_id}/execute").status_code == 202
        assert wait(client, retry_id)["status"] == "succeeded"
        assert calls == ["510000.SH", "510001.SH", "510001.SH"]
        assert not original_cache.exists()
        assert not (app.state.data_root / "staging" / retry_id / "_range_cache").exists()
        rows = client.get(f"/api/v1/datasets/{c.id}/rows").json()["rows"]
        assert len(rows) == 4
        assert {r["trade_date"] for r in rows} == {"2026-12-11", "2026-12-14"}


@pytest.mark.parametrize("api", ["etf_sh_cons", "etf_sz_cons"])
def test_explicit_last_page_skips_empty_probe(api, monkeypatch):
    offsets = []

    def page(name, token, day, offset, fields, ts_code):
        offsets.append(offset)
        return pcf.PageRows([{**row_for(api), "ts_code": ts_code, "con_code": str(offset)}],
                            has_more=offset == 0)

    monkeypatch.setattr(pcf, "_call_page", page)
    rows, pages = pcf._fetch_pages(api, "token", "2026-12-11", [], "510000.SH")
    assert offsets == [0, 1]
    assert len(rows) == pages == 2


@pytest.mark.parametrize("flag", [None, "false", 0])
def test_missing_or_invalid_page_flag_still_probes_empty_page(flag, monkeypatch):
    offsets = []

    def page(name, token, day, offset, fields, ts_code):
        offsets.append(offset)
        return pcf.PageRows([row_for("etf_sh_cons")] if offset == 0 else [], flag)

    monkeypatch.setattr(pcf, "_call_page", page)
    rows, _ = pcf._fetch_pages("etf_sh_cons", "token", "2026-12-11", [], "510000.SH")
    assert len(rows) == 1
    assert offsets == [0, 1]


def test_empty_page_with_more_flag_is_rejected(monkeypatch):
    monkeypatch.setattr(pcf, "post_json", lambda *args, **kwargs: {
        "code": 0, "data": {"fields": [], "items": [], "has_more": True},
    })
    with pytest.raises(CollectionError, match="空页"):
        pcf._request("etf_sh_cons", "token", {"trade_date": "20261211"}, [])


def test_request_keeps_pagination_flag_and_history_timeout(monkeypatch):
    def post(*args, timeout):
        assert timeout == 60
        return {"code": 0, "data": {
            "fields": ["ts_code"], "items": [["510000.SH"]], "has_more": False,
        }}

    monkeypatch.setattr(pcf, "post_json", post)
    rows = pcf._request("etf_sh_cons", "token", {"start_date": "20260101"}, ["ts_code"])
    assert rows == [{"ts_code": "510000.SH"}]
    assert rows.has_more is False
