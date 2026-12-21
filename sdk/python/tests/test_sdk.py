import io
import json
from datetime import date

import pyarrow as pa
import pyarrow.parquet as pq
from quantstone_sdk import QuantStoneClient


class Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()


def test_sdk_discovers_active_datasets_and_reads_typed_parquet(monkeypatch) -> None:
    table = pa.table(
        {
            "trade_date": pa.array([date(2026, 11, 24)], type=pa.date32()),
            "ts_code": ["000001.SZ"],
        }
    )
    sink = pa.BufferOutputStream()
    pq.write_table(table, sink)
    parquet = sink.getvalue().to_pybytes()
    requested: list[str] = []

    def fake_urlopen(request, timeout):
        requested.append(request.full_url)
        if request.full_url.endswith("/datasets"):
            return Response(
                json.dumps(
                    [
                        {"id": "active", "status": "active"},
                        {"id": "draft", "status": "draft"},
                    ]
                ).encode()
            )
        if request.full_url.endswith("/datasets/contracts?active_only=true"):
            return Response(
                json.dumps(
                    [
                        {
                            "id": "active",
                            "status": "active",
                            "schema": {"primary_key": ["ts_code"]},
                        }
                    ]
                ).encode()
            )
        return Response(parquet)

    monkeypatch.setattr("quantstone_sdk.client.urlopen", fake_urlopen)
    client = QuantStoneClient("http://quantstone.local/api/v1")

    assert [item["id"] for item in client.datasets()] == ["active"]
    contracts = client.contracts()
    assert [item["id"] for item in contracts] == ["active"]
    assert contracts[0]["schema"]["primary_key"] == ["ts_code"]
    assert requested[-1].endswith("/datasets/contracts?active_only=true")
    result = client.read(
        "tushare.cn.stock.daily",
        start="2026-11-24",
        end="2026-11-24",
        ts_code="000001.SZ",
    )

    assert result.equals(table)
    assert "start=2026-11-24" in requested[-1]
    assert "end=2026-11-24" in requested[-1]
    assert "ts_code=000001.SZ" in requested[-1]


def test_sdk_time_range_read_and_download(monkeypatch, tmp_path):
    from datetime import datetime
    from urllib.parse import parse_qs, urlsplit

    table = pa.table({'event_time': [93000000]})
    sink = pa.BufferOutputStream()
    pq.write_table(table, sink)
    requests = []

    def open_request(request, timeout):
        requests.append(parse_qs(urlsplit(request.full_url).query))
        return Response(sink.getvalue().to_pybytes())

    monkeypatch.setattr('quantstone_sdk.client.urlopen', open_request)
    client = QuantStoneClient('http://example/api/v1')
    result = client.read('test', start='2026-03-23', end='2026-03-23', symbol='302132',
                         time_field='generated_time', time_start=datetime(2026, 3, 23, 9, 30),
                         time_end='2026-03-23T09:31:00')
    assert result.equals(table)
    assert requests[-1]['time_start'] == ['2026-03-23T09:30:00']
    assert requests[-1]['symbol'] == ['302132']
    client.download('test', tmp_path/'out.parquet', start='2026-03-23',
                    time_field='event_time', time_start=93000000, time_end=93100000)
    assert requests[-1]['time_end'] == ['93100000']
    assert requests[-1]['time_field'] == ['event_time']


def test_sdk_multi_filters_and_projection(monkeypatch, tmp_path):
    from urllib.parse import parse_qs, urlsplit

    import pytest

    table = pa.table({'close': [10.0, 12.0]})
    sink = pa.BufferOutputStream()
    pq.write_table(table, sink)
    requests = []

    def open_request(request, timeout):
        requests.append(parse_qs(urlsplit(request.full_url).query))
        return Response(sink.getvalue().to_pybytes())

    monkeypatch.setattr('quantstone_sdk.client.urlopen', open_request)
    client = QuantStoneClient('http://example/api/v1')
    result = client.read('test', start='2024-01-02', filters={'symbol': ['A', 'C']},
                         columns=['close'], time_field='event_time', time_start=93000000)
    assert result.equals(table)
    assert requests[-1]['symbol'] == ['A', 'C']
    assert requests[-1]['columns'] == ['close']
    assert requests[-1]['time_start'] == ['93000000']
    client.download('test', tmp_path / 'out.parquet', symbol=('A', 'C'),
                    columns=['close', 'symbol'])
    assert requests[-1]['columns'] == ['close', 'symbol']
    assert requests[-1]['symbol'] == ['A', 'C']
    for invalid in ({'symbol': []}, {'columns': []}, {'columns': 'close'},
                    {'filters': {'symbol': 'A'}, 'symbol': 'C'},
                    {'filters': {'format': 'csv'}}, {'symbol': ['A', None]}):
        with pytest.raises(ValueError):
            client.read('test', **invalid)
