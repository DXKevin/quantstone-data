import io
import json
import os
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from sqlalchemy import select
from test_storage import DATASET_ID, create_client, create_dataset, write_partition

from quantstone_data.local_read import cleanup_expired
from quantstone_data.models import CatalogPartition


def plan(client, **params):
    response = client.post(f'/api/v1/datasets/{DATASET_ID}/local-read',
                           params={'start': '2024-01-02', **params})
    assert response.status_code == 200, response.text
    return response.json()


def test_manifest_pins_old_files_across_replace_and_restart(tmp_path):
    with create_client(tmp_path) as client:
        create_dataset(client)
        write_partition(client, '2024-01-02', ['A', 'B'])
        with client.app.state.session_factory() as session:
            relative = session.scalar(select(CatalogPartition)).file_path
            original = client.app.state.data_root / relative
        pinned = plan(client, symbol=['A', 'C'], columns=['close'])
        linked = client.app.state.data_root / pinned['files'][0]['path']
        assert linked.stat().st_ino == original.stat().st_ino
        assert linked.stat().st_nlink == 2
        assert pinned['files'][0]['row_groups'] == [0]
        replacement = original.with_suffix('.new')
        pq.write_table(pa.table({'trade_date': ['bad'], 'symbol': ['new'], 'close': [99.0]}),
                       replacement)
        os.replace(replacement, original)
        assert pq.read_table(linked)['symbol'].to_pylist() == ['A', 'B']
        review = client.post('/api/v1/datasets/deletion-review', json={'dataset_ids': [DATASET_ID]})
        assert any('本地读取' in b for b in review.json()['blockers'])
    # 新应用启动不清除仍有效的持久化租约。
    with create_client(tmp_path) as client:
        assert linked.exists()
        base = f"/api/v1/datasets/local-reads/{pinned['lease_id']}"
        assert client.post(base + '/renew').status_code == 200
        assert client.delete(base).status_code == 200
        assert client.delete(base).status_code == 200
        assert not linked.exists()
        assert client.post(base + '/renew').status_code == 410
        assert original.exists()


def test_expired_and_failed_plans_leave_no_pins(tmp_path):
    with create_client(tmp_path) as client:
        create_dataset(client)
        write_partition(client, '2024-01-02', ['A'])
        root = client.app.state.data_root
        pinned = plan(client)
        metadata = root / '.local_reads' / pinned['lease_id'] / 'lease.json'
        data = json.loads(metadata.read_text())
        data['expires_at'] = time.time() - 1
        metadata.write_text(json.dumps(data))
        cleanup_expired(root)
        assert not metadata.parent.exists()
        # 非法过滤在创建链接之后才发现，也必须清理。
        response = client.post(f'/api/v1/datasets/{DATASET_ID}/local-read',
                               params={'trade_date': 'not-a-date'})
        assert response.status_code == 422
        assert list((root / '.local_reads').iterdir()) == []
        response = client.post('/api/v1/datasets/local-reads/invalid/renew')
        assert response.status_code == 422


def test_local_sdk_matches_http_annual_partition_projection(tmp_path, monkeypatch):
    from quantstone_sdk import QuantStoneClient, QuantStoneError

    with create_client(tmp_path) as client:
        create_dataset(client)
        write_partition(client, '2024-01-02', ['A', 'B', 'C'])
        write_partition(client, '2024-01-03', ['A', 'B', 'C'])
        from test_storage import wait_maintenance_job
        submitted = client.post(f'/api/v1/datasets/{DATASET_ID}/compact?year=2024')
        assert wait_maintenance_job(client, submitted.json()['id']).json()['status'] == 'succeeded'
        calls = []

        def bridge(request, timeout):
            path = urlsplit(request.full_url)
            calls.append((request.get_method(), path.path))
            result = client.request(request.get_method(), path.path + '?' + path.query)
            if result.status_code >= 400:
                raise HTTPError(request.full_url, result.status_code, '', {},
                                io.BytesIO(result.content))
            return io.BytesIO(result.content)

        monkeypatch.setattr('quantstone_sdk.client.urlopen', bridge)
        sdk = QuantStoneClient('http://local/api/v1', mode='local',
                               local_data_root=client.app.state.data_root)
        params = dict(start='2024-01-03', end='2024-01-03', symbol=['A', 'C'], columns=['close'])
        actual = sdk.read(DATASET_ID, **params)
        assert actual.to_pylist() == [{'close': 10.0}, {'close': 12.0}]
        assert all(not path.endswith('/download') for _, path in calls)
        assert calls[-1][0] == 'DELETE'
        http = QuantStoneClient('http://local/api/v1')
        assert actual.equals(http.read(DATASET_ID, **params))
        assert sdk.read(DATASET_ID, **{**params, 'symbol': 'A*'}).to_pylist() == [{'close': 10.0}]
        assert sdk.read(DATASET_ID, **{**params, 'symbol': ['X', 'Y']}).schema == actual.schema
        destination = tmp_path / 'out.parquet'
        sdk.download(DATASET_ID, destination, **params)
        assert pq.read_table(destination).equals(actual)
        assert not list((client.app.state.data_root / '.local_reads').iterdir())
        missing = QuantStoneClient('http://local/api/v1', mode='local',
                                   local_data_root=tmp_path/'wrong')
        with pytest.raises(QuantStoneError, match='本地读取失败'):
            missing.read(DATASET_ID, **params)
        assert not list((client.app.state.data_root / '.local_reads').iterdir())


def test_local_timestamp_hidden_filter_and_snapshot(tmp_path, monkeypatch):
    from datetime import datetime

    from quantstone_sdk import QuantStoneClient

    from quantstone_data.models import Dataset, DatasetField

    with create_client(tmp_path) as client:
        create_dataset(client)
        write_partition(client, '2024-01-02', ['A', 'A', 'A'])
        with client.app.state.session_factory() as session:
            dataset = session.get(Dataset, DATASET_ID)
            dataset.schemas[0].fields.append(DatasetField(
                name='generated_time', data_type='timestamp', nullable=True,
                position=3, description='时间'))
            path = client.app.state.data_root / session.scalar(select(CatalogPartition)).file_path
            session.commit()
        source = pq.read_table(path).append_column('generated_time', pa.array([
            datetime(2024, 1, 2, 9, 30), datetime(2024, 1, 2, 9, 31), None],
            type=pa.timestamp('us')))
        pq.write_table(source, path, row_group_size=1)

        def bridge(request, timeout):
            parsed = urlsplit(request.full_url)
            result = client.request(request.get_method(), parsed.path + '?' + parsed.query)
            assert result.status_code == 200, result.text
            return io.BytesIO(result.content)

        monkeypatch.setattr('quantstone_sdk.client.urlopen', bridge)
        local = QuantStoneClient('http://local/api/v1', mode='local',
                                 local_data_root=client.app.state.data_root)
        http = QuantStoneClient('http://local/api/v1')
        options = dict(start='2024-01-02', columns=['close'], time_field='generated_time',
                       time_start='2024-01-02T09:30:00', time_end='2024-01-02T09:31:00')
        assert local.read(DATASET_ID, **options).equals(http.read(DATASET_ID, **options))
        assert local.read(DATASET_ID, **options).to_pylist() == [{'close': 10.0}]
        # Snapshot without any predicates is also valid.
        with client.app.state.session_factory() as session:
            session.get(Dataset, DATASET_ID).storage_policy = None
            session.commit()
        assert local.read(DATASET_ID).equals(source)
