from quantstone_data.converters.zhongtai_l2_sh import _source_names, instrument_kind
from quantstone_data.dataset_presets import _zhongtai_snapshot_fields


def test_zhongtai_sh_code_classification() -> None:
    assert instrument_kind("600000") == "stock"
    assert instrument_kind("688001") == "stock"
    for code in ("510300", "520900", "530000", "551000", "551900"):
        assert instrument_kind(code) == "etf"
    assert instrument_kind("113001") is None
    assert instrument_kind("519888") is None
    assert instrument_kind("501001") is None


def test_snapshot_source_is_maximal_v2_and_contract_has_metadata() -> None:
    assert len(_source_names()) == 201
    fields = _zhongtai_snapshot_fields()
    assert len(fields) == 209
    assert [item["name"] for item in fields[-7:]] == [
        "source_kind",
        "source_version",
        "auction_price",
        "auction_virtual_qty",
        "auction_leave_qty",
        "auction_side",
        "source_row_no",
    ]
