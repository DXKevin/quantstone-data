from datetime import date
from io import BytesIO

import pyarrow.parquet as pq
import pytest
from test_collection import create_client, wait_for_job

from quantstone_data.collection_protocol import CollectionContext
from quantstone_data.collectors.tushare_cn_stock import index_basic
from quantstone_data.collectors.tushare_cn_stock import index_weight as w
from quantstone_data.dataset_presets import DATASET_PRESETS


def row(code, day="20240929"):
    return dict(index_code=code, con_code="X", trade_date=day, weight=0.0)


def test_index_weight_chain(tmp_path, monkeypatch):
    monkeypatch.setenv("TUSHARE_TOKEN", "test")

    def basic(token, market, fields, **kwargs):
        return [
            {
                **dict.fromkeys(fields),
                "ts_code": market + ".TI",
                "name": market,
                "market": market,
                "publisher": "test",
                "category": "行业指数",
            }
        ]

    calls = []

    def page(ctx, api, params, fields):
        code = params["index_code"]
        assert params["end_date"] == "20240930"
        calls.append((code, params["offset"]))
        if code == "SW.TI":
            return [], False
        if params["offset"] == 0:
            return [row(code)], True
        return [row(code, "20240901")], False

    monkeypatch.setattr(index_basic, "call_api", basic)
    monkeypatch.setattr(w, "request_page", page)
    with create_client(tmp_path) as client:
        for dataset in [w.BASIC_ID, w.DATASET_ID]:
            contract = next(p.contract for p in DATASET_PRESETS if p.contract.id == dataset)
            r = client.post("/api/v1/datasets", json=contract.model_dump(mode="json"))
            assert r.status_code == 201, r.text
            base = "/api/v1/datasets/" + dataset
            assert client.post(base + "/activate").status_code == 200
            job = client.post(
                "/api/v1/collection-jobs",
                json=dict(
                    dataset_id=dataset,
                    operation="initial",
                    input_method="collector",
                    parameters={"end_date": "2024-09-30"} if dataset == w.DATASET_ID else {},
                ),
            ).json()
            assert client.post(f"/api/v1/collection-jobs/{job['id']}/execute").status_code == 202
            done = wait_for_job(client, job["id"]).json()
            assert done["status"] == "succeeded", done.get("error")
        assert len(calls) == 7
        data = client.get(base + "/download", params={"index_code": "CSI.TI"})
        table = pq.read_table(BytesIO(data.content))
        assert table["trade_date"].to_pylist() == [date(2024, 9, 1), date(2024, 9, 29)]


def test_split_resume_and_repeat(tmp_path, monkeypatch):
    ctx = CollectionContext("r", tmp_path, "test")

    def page(ctx, api, p, fields):
        if p["start_date"] != p["end_date"]:
            return [row("A", p["end_date"]), row("A", p["start_date"])], True
        return [row("A", p["start_date"])], False

    monkeypatch.setattr(w, "request_page", page)
    monkeypatch.setattr(w, "MAX_OFFSET", 0)
    end = date(1990, 1, 2)
    out = w._fetch(ctx, tmp_path, "A", end)
    assert pq.read_table(out).num_rows == 2
    monkeypatch.setattr(w, "MAX_OFFSET", 100000)
    assert w._fetch(ctx, tmp_path, "A", end) == out
    with pytest.raises(w.CollectionError, match="重复"):
        w._history(ctx, "A", date(1990, 1, 1), end)
    with pytest.raises(w.CollectionError, match="错码"):
        w._history(ctx, "B", date(1990, 1, 1), end)


@pytest.mark.parametrize("weight", [float("nan"), float("-inf"), float("inf"), 101])
def test_invalid_weight(tmp_path, weight):
    import pyarrow as pa

    from quantstone_data.reviewer_types import ReviewContext
    from quantstone_data.reviewers.tushare.cn.index.index_weight import review

    contract = next(p.contract for p in DATASET_PRESETS if p.contract.id == w.DATASET_ID)
    path = tmp_path / "bad.parquet"
    record = {**row("A"), "trade_date": date(2024, 9, 1), "weight": weight}
    pq.write_table(pa.Table.from_pylist([record], schema=w.SCHEMA), path)
    assert not review(ReviewContext(path, contract)).passed


def test_cursor_replays_only_partial_day_after_interrupt(tmp_path, monkeypatch):
    ctx = CollectionContext("r", tmp_path, "test")
    requests = []

    def page(ctx, api, p, fields):
        requests.append(p["end_date"])
        if len(requests) == 1:
            return [row("A", "20240930"), row("A", "20240828")], True
        if len(requests) == 2:
            raise RuntimeError("interrupted")
        return [row("A", "20240828"), {**row("A", "20240828"), "con_code": "Y"}], False

    monkeypatch.setattr(w, "request_page", page)
    monkeypatch.setattr(w, "MAX_OFFSET", 0)
    end = date(2024, 10, 1)
    with pytest.raises(RuntimeError, match="interrupted"):
        w._fetch(ctx, tmp_path, "A", end)
    table = pq.read_table(w._fetch(ctx, tmp_path, "A", end))
    assert requests == ["20241001", "20240828", "20240828"]
    assert table["con_code"].to_pylist() == ["X", "X", "Y"]


@pytest.mark.parametrize("days", [["20240101", "20240102"], ["20240101"]])
def test_unsafe_cursor_rejected(tmp_path, monkeypatch, days):
    ctx = CollectionContext("r", tmp_path, "test")
    monkeypatch.setattr(w, "request_page", lambda *args: ([row("A", d) for d in days], True))
    monkeypatch.setattr(w, "MAX_OFFSET", 0)
    with pytest.raises(w.CollectionError):
        w._fetch(ctx, tmp_path, "A", date(2024, 1, 3))
    assert not list(tmp_path.rglob("*.parquet"))


def test_missing_cursor_date_blocks_publish(tmp_path, monkeypatch):
    ctx = CollectionContext("r", tmp_path, "test")
    responses = iter([([row("A", "20240930"), row("A", "20240828")], True), ([], False)])
    monkeypatch.setattr(w, "request_page", lambda *args: next(responses))
    monkeypatch.setattr(w, "MAX_OFFSET", 0)
    with pytest.raises(w.CollectionError, match="边界日"):
        w._fetch(ctx, tmp_path, "A", date(2024, 10, 1))
    assert not list(tmp_path.glob("*.parquet"))


def test_only_stock_indexes_even_when_bonds_already_cached(tmp_path, monkeypatch):
    import pyarrow as pa

    basic = tmp_path / "basic.parquet"
    categories = [
        "规模指数",
        "综合指数",
        "行业指数",
        "主题指数",
        "策略指数",
        "风格指数",
        "债券指数",
        "基金指数",
        "期货指数",
        "多资产指数",
        "其他指数",
        "新类别",
        "其他指数",
    ]
    codes = [f"T{i}" for i in range(12)] + ["806001.SI"]
    pq.write_table(pa.table({"ts_code": codes, "category": categories}), basic)
    ctx = CollectionContext("r", tmp_path, "test")
    calls = []

    def page(ctx, api, p, fields):
        calls.append(p["index_code"])
        return [row(p["index_code"])], False

    monkeypatch.setattr(w, "request_page", page)
    end = date(2024, 10, 1)
    w._fetch(ctx, tmp_path, "T6", end)
    calls.clear()
    paths = w.prepare(ctx, basic, end, tmp_path)
    assert set(calls) == set(paths) == set(codes[:6] + ["806001.SI"])


def test_negative_weights_warn_and_preserve_values(tmp_path):
    import json

    import pyarrow as pa

    from quantstone_data.reviewer_types import ReviewContext
    from quantstone_data.reviewers.tushare.cn.index.index_weight import review

    contract = next(p.contract for p in DATASET_PRESETS if p.contract.id == w.DATASET_ID)
    path = tmp_path / "signed.parquet"
    records = [
        {**row("A"), "trade_date": date(2024, 9, i), "weight": weight}
        for i, weight in enumerate([-3.839, 0, -0.064, 100], 1)
    ]
    pq.write_table(pa.Table.from_pylist(records, schema=w.SCHEMA), path)
    report = json.loads(json.dumps(review(ReviewContext(path, contract)).as_dict()))
    assert report["passed"] and not report["errors"]
    (warning,) = report["warnings"]
    assert warning["index_code"] == "A" and warning["count"] == 2
    assert warning["details"] == [
        {"trade_date": "2024-09-01", "con_code": "X", "weight": -3.839},
        {"trade_date": "2024-09-03", "con_code": "X", "weight": -0.064},
    ]
    assert pq.read_table(path).to_pylist() == records
