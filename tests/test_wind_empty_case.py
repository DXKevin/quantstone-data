import json
import subprocess
from datetime import date
from types import SimpleNamespace

import pyarrow.parquet as pq
import pytest
from test_wind_depth import write_csv

from quantstone_data.collectors.wind_depth import pipeline
from quantstone_data.collectors.wind_depth.schema import fields_for
from quantstone_data.reviewer_types import ReviewContext
from quantstone_data.reviewers.wind.depth import review_depth

DAY = date(2026, 3, 24)


def test_lowercase_etf_directory_and_original_code_are_preserved(tmp_path):
    source = tmp_path / '20260324'
    write_csv(source, '510010.sz')
    archive = tmp_path / 'source.7z'
    subprocess.run(['7z', 'a', str(archive), source.name], cwd=tmp_path,
                   check=True, capture_output=True)
    assert pipeline._quote_manifest(archive, DAY) == ['20260324/510010.sz/行情.csv']
    target = tmp_path / 'etf.parquet'
    pipeline.convert_day(source, {'etf_sh': target}, DAY)
    table = pq.read_table(target)
    assert table['symbol'].to_pylist() == ['510010.SH']
    assert table['source_symbol'].to_pylist() == ['510010.sz']
    context = ReviewContext(target, SimpleNamespace(
        fields=[SimpleNamespace(**f) for f in fields_for('etf_sh')]), DAY)
    assert review_depth(context, 'etf_sh').passed


@pytest.mark.parametrize('tick_mode', ['empty', 'populated', 'missing'])
def test_skip_only_verified_three_header_only_files(tmp_path, tick_mode):
    source = tmp_path / '20260324'
    write_csv(source, '510010.SZ')
    quote = write_csv(source, '520890.SZ')
    quote.write_bytes(quote.read_bytes().splitlines(keepends=True)[0])
    headers = {
        '逐笔委托.csv': ('万得代码,交易所代码,自然日,时间,委托编号,交易所委托号,'
                     '委托类型,委托代码,委托价格,委托数量,\n'),
        '逐笔成交.csv': ('万得代码,交易所代码,自然日,时间,成交编号,成交代码,委托代码,'
                     'BS标志,成交价格,成交数量,叫卖序号,叫买序号,\n'),
    }
    for name, header in headers.items():
        if tick_mode == 'missing':
            continue
        text = header + ('1,2,3\n' if tick_mode == 'populated' else '')
        (quote.parent / name).write_bytes(text.encode('gbk'))
    archive = tmp_path / 'source.7z'
    subprocess.run(['7z', 'a', str(archive), source.name], cwd=tmp_path,
                   check=True, capture_output=True)
    target = tmp_path / 'etf.parquet'
    if tick_mode != 'empty':
        with pytest.raises(ValueError, match='不能跳过'):
            pipeline.convert_day(source, {'etf_sh': target}, DAY, source_archive=archive)
        assert not target.exists()
        return
    counts = pipeline.convert_day(source, {'etf_sh': target}, DAY, source_archive=archive)
    assert counts['etf_sh'] == {'rows': 1, 'symbols': 1}
    record = json.loads((tmp_path / 'anomalies.jsonl').read_text())
    assert record['symbol'] == '520890.SH'
    assert record['reason'] == 'all_three_files_header_only'
    assert len(record['tick_evidence']) == 2
    assert pq.read_table(target)['symbol'].to_pylist() == ['510010.SH']


@pytest.mark.parametrize('changes', [
    {'万得代码': '563010.SZ', '交易所代码': '563010'},
    {'交易所代码': '563010'},
])
def test_identity_skip_requires_opt_in_and_skips_whole_file(tmp_path, changes):
    import hashlib

    source = tmp_path / 'source'
    write_csv(source, '510010.SZ')
    quote = write_csv(source, '563000.sz', rows=[{}, changes])
    target = tmp_path / 'etf.parquet'
    with pytest.raises(pipeline.QuoteIdentityError):
        pipeline.convert_day(source, {'etf_sh': target}, DAY)
    assert not target.exists()
    counts = pipeline.convert_day(source, {'etf_sh': target}, DAY,
                                  skip_etf_identity_mismatch=True)
    assert counts['etf_sh'] == {'rows': 1, 'symbols': 1}
    assert pq.read_table(target)['symbol'].to_pylist() == ['510010.SH']
    record = json.loads((tmp_path / 'anomalies.jsonl').read_text())
    assert record['reason'] == 'quote_identity_mismatch'
    assert record['action'] == 'skip_invalid_security'
    assert record['source_symbol'] == '563000.sz'
    assert record['rows'] == 2
    assert record['csv_exchange_codes'] == ['563000', '563010']
    assert record['quote_sha256'] == hashlib.sha256(quote.read_bytes()).hexdigest()


@pytest.mark.parametrize('case', ['stock', 'date', 'all_invalid'])
def test_identity_skip_does_not_swallow_other_errors(tmp_path, case):
    source = tmp_path / 'source'
    group = 'sz' if case == 'stock' else 'etf_sh'
    code = '000001.SZ' if case == 'stock' else '563000.sz'
    changes = {'自然日': '20260325'} if case == 'date' else {'万得代码': '563010.SZ'}
    write_csv(source, code, rows=[changes])
    target = tmp_path / 'out.parquet'
    with pytest.raises(ValueError):
        pipeline.convert_day(source, {group: target}, DAY, skip_etf_identity_mismatch=True)
    assert not target.exists()


@pytest.mark.parametrize('directory,code', [('510010.SZ', '510010.SH'), ('510010.sh', '510010.sz')])
def test_sh_etf_suffix_alias_keeps_csv_identity(tmp_path, directory, code):
    source = tmp_path / 'source'
    write_csv(source, directory, rows=[{'万得代码': code}, {}])
    target = tmp_path / 'etf.parquet'
    pipeline.convert_day(source, {'etf_sh': target}, DAY)
    result = pq.read_table(target)
    assert result['symbol'].to_pylist() == ['510010.SH'] * 2
    assert result['source_symbol'].to_pylist() == [code, directory]
    context = ReviewContext(target, SimpleNamespace(
        fields=[SimpleNamespace(**f) for f in fields_for('etf_sh')]), DAY)
    assert review_depth(context, 'etf_sh').passed


@pytest.mark.parametrize('directory,code,exchange', [
    ('510010.SZ', '510010.BJ', '510010'),
    ('510010.SZ', '510010.SH', '510020'),
    ('510010.SZ', '510020.SH', '510020'),
    ('159919.SZ', '159919.SH', '159919'),
    ('600000.SH', '600000.SZ', '600000'),
])
def test_suffix_exception_stays_limited(tmp_path, directory, code, exchange):
    quote = write_csv(tmp_path, directory, rows=[{}, {'万得代码': code, '交易所代码': exchange}])
    with pytest.raises(pipeline.QuoteIdentityError):
        pipeline._read_stock(quote, DAY, directory)
