import pyarrow.parquet as pq
import pytest

from quantstone_data.collection_protocol import CollectionContext
from quantstone_data.collectors.tushare_cn_etf import etf_basic
from quantstone_data.collectors.tushare_cn_stock import namechange
from quantstone_data.dataset_presets import DATASET_PRESETS
from quantstone_data.models import DatasetField, DatasetSchemaVersion
from quantstone_data.reviewer_types import ReviewContext
from quantstone_data.reviewers.tushare.cn.etf.etf_basic.reviewer import review as etf_review
from quantstone_data.reviewers.tushare.cn.stock.namechange.reviewer import review as name_review


def fields(dataset):
    return [
        f.model_dump()
        for p in DATASET_PRESETS
        if p.contract.id == dataset
        for f in p.contract.fields
    ]


def test_namechange_paginates_short_pages_and_preserves_null(monkeypatch, tmp_path):
    contract = fields(namechange.DATASET_ID)
    names = [f["name"] for f in contract]
    offsets = []

    def post(_provider, _url, payload):
        offset = payload["params"]["offset"]
        offsets.append(offset)
        items = [[f"{offset:06}.SZ", "测试", "20200101", None, None, "其他"]] if offset < 2 else []
        return {"code": 0, "data": {"fields": names, "items": items}}

    monkeypatch.setattr(namechange, "post_json", post)
    result = namechange.collect(CollectionContext("run", tmp_path, "token"), contract)
    artifact = result.outputs[namechange.DATASET_ID][0]
    assert offsets == [0, 1, 2]
    assert artifact.row_count == 2
    assert pq.read_table(artifact.path)["ann_date"].null_count == 2
    schema = DatasetSchemaVersion(primary_key="ts_code,start_date,name")
    schema.fields = [DatasetField(**f, position=i) for i, f in enumerate(contract)]
    assert name_review(ReviewContext(artifact.path, schema, None)).passed


@pytest.mark.parametrize("failure", ["repeat", "missing", "width", "api_error"])
def test_bad_page_cannot_produce_snapshot(monkeypatch, tmp_path, failure):
    contract = fields(namechange.DATASET_ID)
    names = [f["name"] for f in contract]

    def post(_provider, _url, payload):
        offset = payload["params"]["offset"]
        if offset and failure == "api_error":
            return {"code": -1, "msg": "test error"}
        columns = names[:-1] if offset and failure == "missing" else names
        row = ["000001.SZ", "测试", "20200101", None, None, "其他"]
        if offset and failure == "width":
            row = row[:-1]
        return {"code": 0, "data": {"fields": columns, "items": [row]}}

    monkeypatch.setattr(namechange, "post_json", post)
    with pytest.raises(namechange.CollectionError):
        namechange.collect(CollectionContext("run", tmp_path, "token"), contract)
    assert not list(tmp_path.rglob("*.parquet"))


@pytest.mark.parametrize("exchange, passed", [(None, True), ("INVALID", False)])
def test_pending_etf_null_exchange_is_allowed_but_invalid_is_not(
    monkeypatch, tmp_path, exchange, passed
):
    contract = fields(etf_basic.DATASET_ID)
    row = {"ts_code": "158079.OF", "list_status": "P", "exchange": exchange}
    monkeypatch.setattr(
        etf_basic, "_call", lambda token, status, fields: [row] if status == "P" else []
    )
    result = etf_basic.collect(CollectionContext("run", tmp_path, "token"), contract)
    artifact = result.outputs[etf_basic.DATASET_ID][0]
    schema = DatasetSchemaVersion(primary_key="ts_code")
    schema.fields = [DatasetField(**f, position=i) for i, f in enumerate(contract)]
    assert etf_review(ReviewContext(artifact.path, schema, None)).passed == passed


def test_nullable_migration_is_scoped_and_idempotent(tmp_path):
    from sqlalchemy import text

    from quantstone_data.database import Base, create_session_factory, upgrade_sqlite_schema
    from quantstone_data.models import Dataset

    factory = create_session_factory(f"sqlite:///{tmp_path / 'migration.db'}")
    engine = factory.kw["bind"]
    Base.metadata.create_all(engine)
    with factory() as session:
        for dataset_id in (namechange.DATASET_ID, etf_basic.DATASET_ID):
            preset = next(p.contract for p in DATASET_PRESETS if p.contract.id == dataset_id)
            dataset = Dataset(
                id=dataset_id,
                provider="tushare",
                region="cn",
                instrument=preset.instrument,
                dataset_name=preset.dataset_name,
                display_name=preset.display_name,
            )
            schema = DatasetSchemaVersion(version=1, primary_key=",".join(preset.primary_key))
            schema.fields = [
                DatasetField(**{**f, "nullable": False}, position=i)
                for i, f in enumerate(fields(dataset_id))
            ]
            dataset.schemas = [schema]
            session.add(dataset)
        session.commit()
    upgrade_sqlite_schema(engine)
    upgrade_sqlite_schema(engine)
    with engine.connect() as connection:
        relaxed = connection.execute(
            text(
                "select s.dataset_id, f.name from dataset_fields f "
                "join dataset_schema_versions s on s.id=f.schema_version_id where f.nullable=1"
            )
        ).all()
    assert set(relaxed) == {(namechange.DATASET_ID, "ann_date"), (etf_basic.DATASET_ID, "exchange")}
