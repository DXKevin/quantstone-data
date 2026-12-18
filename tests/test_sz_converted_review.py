import json
from datetime import date
from types import SimpleNamespace

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from quantstone_data.reviewer_types import ReviewContext
from quantstone_data.reviewers.zhongtai_sz_converted import review_converted


def fixture(tmp_path):
    root = tmp_path / 'imports/batch'
    source = root / '202111/stock/20211116/l2_depth_stock.parquet'
    source.parent.mkdir(parents=True)
    schema = pa.schema([pa.field('trade_date', pa.date32(), False),
                        pa.field('symbol', pa.string(), False),
                        pa.field('source_format', pa.string(), False),
                        pa.field('price', pa.float64(), True)])
    rows = [{'trade_date': date(2021, 11, 16), 'symbol': '000001',
             'source_format': 'sz_v5', 'price': 1.0}] * 100
    pq.write_table(pa.Table.from_pylist(rows, schema=schema), source, row_group_size=10)
    fields = [SimpleNamespace(name=f.name, data_type=t, nullable=f.nullable)
              for f, t in zip(schema, ['date', 'string', 'string', 'float64'], strict=True)]
    for name in ['reports', 'transfers']:
        (root / name).mkdir()
    (root / 'reports/20211116.json').write_text(json.dumps({
        'trade_date': '20211116', 'schema_version': 3,
        'kinds': ['stock', 'etf'], 'output_rows': [100, 1]}))
    receipt(root, source)
    return root, source, ReviewContext(source, SimpleNamespace(fields=fields), date(2021, 11, 16))


def receipt(root, source):
    (root / 'transfers/20211116.json').write_text(json.dumps({
        'date': '20211116', 'files': {source.name: {'size': source.stat().st_size}}}))


@pytest.mark.parametrize('problem', [None, 'missing', 'size', 'rows', 'schema', 'source',
                                     'date', 'symbol', 'nan', 'outside', 'dataset'])
def test_converted_evidence_and_samples(tmp_path, problem):
    root, source, context = fixture(tmp_path)
    dataset = 'zhongtai.cn.stock.l2_depth.sz'
    if problem == 'missing':
        (root / 'reports/20211116.json').unlink()
    elif problem == 'size':
        source.write_bytes(source.read_bytes() + b'x')
    elif problem == 'rows':
        p = root / 'reports/20211116.json'
        obj = json.loads(p.read_text())
        obj['output_rows'] = [99, 1]
        p.write_text(json.dumps(obj))
    elif problem in ('date', 'symbol', 'nan', 'schema'):
        table = pq.read_table(source)
        rows = table.to_pylist()
        if problem == 'date':
            rows[25]['trade_date'] = date(2021, 11, 17)  # 未抽取的行组也检查日期统计
        elif problem == 'symbol':
            rows[0]['symbol'] = '159001'
        elif problem == 'nan':
            rows[0]['price'] = float('nan')
        table = pa.Table.from_pylist(rows, schema=table.schema)
        if problem == 'schema':
            table = table.drop(['price'])
        pq.write_table(table, source, row_group_size=10)
        receipt(root, source)
    elif problem == 'source':
        source = source.with_name('different.parquet')
    elif problem == 'outside':
        root = tmp_path
    elif problem == 'dataset':
        dataset = 'zhongtai.cn.stock.l2_depth.sh'
    result = review_converted(context, dataset, source, root, tmp_path)
    assert result.passed == (problem is None), result
    if problem is None:
        assert result.row_count == 100
        assert result.warnings[0]['sample_row_groups'] == [0, 5, 9]
        assert result.warnings[0]['sample_rows'] == 9


def test_import_defaults_to_full_review_and_converted_is_explicit(tmp_path, monkeypatch):
    from quantstone_data import directory_import as imports
    root, source, context = fixture(tmp_path)
    calls = []
    monkeypatch.setattr(imports, 'review_dataset', lambda *args: calls.append('full'))
    imports._review_import(SimpleNamespace(parameters={}),
                           'zhongtai.cn.stock.l2_depth.sz', context, source, tmp_path)
    assert calls == ['full']
    report = imports._review_import(
        SimpleNamespace(parameters={'conversion_report_root': str(root)}),
        'zhongtai.cn.stock.l2_depth.sz', context, source, tmp_path)
    assert report.passed
    assert calls == ['full']


def test_conversion_channel_warning_is_visible(tmp_path):
    root, source, context = fixture(tmp_path)
    p = root / 'reports/20211116.json'
    report = json.loads(p.read_text())
    report['channel_mismatch_rows'] = [12, 0]
    p.write_text(json.dumps(report))
    result = review_converted(context, 'zhongtai.cn.stock.l2_depth.sz', source, root, tmp_path)
    assert result.passed
    assert result.warnings[-1]['rule'] == 'channel_mismatch'
    assert result.warnings[-1]['count'] == 12


def test_quantity_truncation_warning_is_visible(tmp_path):
    root, source, context = fixture(tmp_path)
    p = root / 'reports/20211116.json'
    report = json.loads(p.read_text())
    report['quantity_truncation'] = {
        'fields': ['total_offer_qty', 'total_bid_qty'], 'counts': [[12, 5], [0, 0]]}
    p.write_text(json.dumps(report))
    result = review_converted(context, 'zhongtai.cn.stock.l2_depth.sz', source, root, tmp_path)
    assert result.passed
    assert result.warnings[-1]['rule'] == 'quantity_truncation'
    assert result.warnings[-1]['counts'] == [12, 5]


def test_302_stock_passes_converted_review(tmp_path):
    root, source, context = fixture(tmp_path)
    table = pq.read_table(source)
    table = table.set_column(1, table.schema.field('symbol'), pa.array(['302132'] * 100))
    pq.write_table(table, source, row_group_size=10)
    receipt(root, source)
    assert review_converted(context, 'zhongtai.cn.stock.l2_depth.sz', source, root, tmp_path).passed
