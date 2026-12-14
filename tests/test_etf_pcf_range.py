from datetime import date

import pytest

from quantstone_data.collection_protocol import CollectionCancelled, CollectionContext
from quantstone_data.collectors.tushare_cn_etf import pcf, pcf_range
from quantstone_data.collectors.tushare_cn_stock.stock_basic import CollectionError
from quantstone_data.execution import reset_rate_limiters

FIELDS = ["trade_date", "ts_code", "con_code"]
START, END = date(2015, 1, 5), date(2015, 1, 6)


@pytest.fixture(autouse=True)
def reset_limits():
    reset_rate_limiters()
    yield
    reset_rate_limiters()


def row(day, code="510300.SH"):
    return dict(zip(FIELDS, [day, code, "000001.SZ"], strict=True))


def test_duplicate_range_splits_without_dropping_rows(tmp_path, monkeypatch):
    calls = []

    def request(api, token, params, fields):
        calls.append(params.copy())
        if params["start_date"] != params["end_date"]:
            return [row("20150105")]  # 重复页必须触发缩小范围，不能简单去重。
        return [row(params["start_date"])] if params["offset"] == 0 else []

    monkeypatch.setattr(pcf, "_request", request)
    rows = pcf_range.fetch_range(
        "etf_sh_cons", CollectionContext("r", tmp_path, "t"), "510300.SH", START, END, FIELDS
    )
    assert rows == [row("20150105"), row("20150106")]
    assert all("trade_date" not in p for p in calls)
    assert {p["start_date"] for p in calls} == {"20150105", "20150106"}


def test_single_day_duplicate_and_ignored_filter_fail(tmp_path, monkeypatch):
    ctx = CollectionContext("r", tmp_path, "t")
    monkeypatch.setattr(pcf, "_request", lambda *a: [row("20150105")])
    with pytest.raises(CollectionError, match="单日分页重复"):
        pcf_range.fetch_range("etf_sh_cons", ctx, "510300.SH", START, START, FIELDS)
    monkeypatch.setattr(pcf, "_request", lambda *a: [row("20150107")])
    with pytest.raises(CollectionError, match="未按代码或日期范围过滤"):
        pcf_range.fetch_range("etf_sh_cons", ctx, "510300.SH", START, END, FIELDS)


def test_cache_resumes_codes_and_serves_days_without_refetch(tmp_path, monkeypatch):
    ctx = CollectionContext("r", tmp_path / "job" / "r", "t", range_start=START, range_end=END)
    calls = []
    fail = True
    monkeypatch.setattr(pcf, "_basket_codes", lambda *a: ["510300.SH", "510500.SH"])

    def fetch(api, context, code, start, end, fields):
        calls.append(code)
        if code == "510500.SH" and fail:
            raise CollectionError("network failure")
        return [row("20150105", code), row("20150106", code)]

    monkeypatch.setattr(pcf_range, "fetch_range", fetch)
    with pytest.raises(CollectionError, match="network failure"):
        pcf_range.cached_day("etf_sh_cons", ctx, "2015-01-05", FIELDS)
    fail = False
    for day in ("2015-01-05", "2015-01-06"):
        rows, count = pcf_range.cached_day("etf_sh_cons", ctx, day, FIELDS)
        assert count == 2 and len(rows) == 2
        assert all(r["trade_date"] == day.replace("-", "") for r in rows)
    assert calls == ["510300.SH", "510500.SH", "510500.SH"]


def test_cancel_before_http(tmp_path, monkeypatch):
    ctx = CollectionContext("r", tmp_path, "t", cancel_requested=lambda: True)
    monkeypatch.setattr(pcf, "_request", lambda *a: pytest.fail("cancelled request sent"))
    with pytest.raises(CollectionCancelled):
        pcf_range.fetch_range("etf_sh_cons", ctx, "510300.SH", START, END, FIELDS)


def test_offset_cap_splits_dates_before_requesting_invalid_offset(tmp_path, monkeypatch):
    monkeypatch.setattr(pcf_range, "MAX_OFFSET", 1)
    seen = []

    def request(api, token, params, fields):
        assert params["offset"] <= 1
        seen.append(params)
        if params["offset"]:
            return []
        if params["start_date"] != params["end_date"]:
            return [row("20150105"), row("20150106")]
        return [row(params["start_date"])]

    monkeypatch.setattr(pcf, "_request", request)
    result = pcf_range.fetch_range(
        "etf_sh_cons", CollectionContext("r", tmp_path, "t"), "510300.SH", START, END, FIELDS
    )
    assert len(result) == 2
    assert len(seen) == 5
