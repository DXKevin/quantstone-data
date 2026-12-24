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
