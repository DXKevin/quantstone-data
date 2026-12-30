from io import BytesIO

import pyarrow.parquet as pq
import pytest
from test_collection import create_client, wait_for_job

from quantstone_data.collection_protocol import CollectionContext
from quantstone_data.collectors.tushare_cn_stock import daily_basic as db
from quantstone_data.dataset_presets import DATASET_PRESETS

PRESET = next(p.contract for p in DATASET_PRESETS if p.contract.id == db.DATASET_ID)
FIELDS = [f.model_dump() for f in PRESET.fields]


def row(code="000001.SZ", day="20260105", **other):
    return {
        **dict.fromkeys(f["name"] for f in FIELDS),
        "ts_code": code,
        "trade_date": day,
        "close": 10,
        "total_share": 123,
        "total_mv": 1230,
        "turnover_rate_f": 1.2,
        "free_share": 100,
        "circ_mv": 1200,
        "volume_ratio": 2,
        "dv_ttm": 0.0,
        "limit_status": 2,
        **other,
    }


def test_daily_basic_lifecycle(monkeypatch, tmp_path):
    monkeypatch.setenv("TUSHARE_TOKEN", "test")
    monkeypatch.setattr(
        "quantstone_data.collectors.tushare_cn_stock.trade_cal._call_trade_cal",
        lambda *args: [
            dict(exchange="SSE", cal_date=f"2026010{d}", is_open=int(d >= 5), pretrade_date=None)
            for d in (4, 5, 6)
        ],
    )
    calls = []

    def page(context, api, params, fields):
        calls.append(params["trade_date"])
        assert api == "daily_basic" and len(fields) == 19
        return [
            row(day=params["trade_date"]),
            row("000002.SZ", params["trade_date"], dv_ratio=1.2),
        ], False

    monkeypatch.setattr(db, "request_page", page)
    with create_client(tmp_path) as client:

        def submit(dataset, operation, **options):
            r = client.post(
                "/api/v1/collection-jobs",
                json=dict(
                    dataset_id=dataset, operation=operation, input_method="collector", **options
                ),
            )
            assert r.status_code == 201, r.text
            job = r.json()["id"]
            assert client.post(f"/api/v1/collection-jobs/{job}/execute").status_code == 202
            return wait_for_job(client, job).json()["status"]

        for dataset in ("tushare.cn.stock.trade_cal", db.DATASET_ID):
            preset = next(p.contract for p in DATASET_PRESETS if p.contract.id == dataset)
            assert (
                client.post("/api/v1/datasets", json=preset.model_dump(mode="json")).status_code
                == 201
            )
            base = "/api/v1/datasets/" + dataset
            assert client.post(base + "/activate").status_code == 200
            assert (
                submit(
                    dataset,
                    "initial",
                    start_date="2026-01-04",
                    end_date="2026-01-05" if dataset == db.DATASET_ID else "2026-01-06",
                )
                == "succeeded"
            )
        assert submit(dataset, "incremental", parameters={"end_date": "2026-01-06"}) == "succeeded"
        bounds = dict(start_date="2026-01-05", end_date="2026-01-05")
        assert submit(dataset, "repair", **bounds) == "succeeded"
        assert calls == ["20260105", "20260106", "20260105"]
        monkeypatch.setattr(
            db, "request_page", lambda *args: ([row(limit_status=7, dv_ratio=1.0)], False)
        )
        assert submit(dataset, "repair", **bounds) == "review_failed"
        monkeypatch.setattr(db, "request_page", lambda *args: ([row()], False))
        assert submit(dataset, "repair", **bounds) == "review_failed"
        r = client.get(base + "/download", params={"ts_code": "000001.SZ"})
        assert r.status_code == 200
        table = pq.ParquetFile(BytesIO(r.content)).read()
        assert table.num_rows == 2 and table.num_columns == 19
        assert table["dv_ratio"].null_count == 2
        assert table["dv_ttm"].to_pylist() == [0.0, 0.0]
        assert table["limit_status"].to_pylist() == [2, 2]


def test_paging(monkeypatch, tmp_path):
    offsets = []

    def page(ctx, api, params, fields):
        offsets.append(params["offset"])
        return [row(str(len(offsets)))], len(offsets) == 1

    monkeypatch.setattr(db, "request_page", page)
    result = db.collect(
        CollectionContext("r", tmp_path, "test"), {"trade_date": "2026-01-05"}, FIELDS
    )
    assert offsets == [0, 1]
    assert result.outputs[db.DATASET_ID][0].row_count == 2


@pytest.mark.parametrize(
    "pages",
    [
        [([], False)],
        [([row()], True), ([], False)],
        [([row()], True), ([row()], False)],
        [([row(day="20260106")], False)],
    ],
)
def test_incomplete(monkeypatch, tmp_path, pages):
    monkeypatch.setattr(db, "request_page", lambda *args: pages.pop(0))
    with pytest.raises(db.CollectionError):
        db.collect(CollectionContext("r", tmp_path, "test"), {"trade_date": "2026-01-05"}, FIELDS)
