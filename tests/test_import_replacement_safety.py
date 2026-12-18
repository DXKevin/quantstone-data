from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from quantstone_data.publishing import service


@pytest.mark.parametrize('changed', [False, True])
def test_replacement_restores_old_file_on_failure_and_rejects_stale_scan(tmp_path, monkeypatch,
                                                                      changed):
    old = tmp_path / 'datasets/test/2026-03-23/old.parquet'
    old.parent.mkdir(parents=True)
    old.write_bytes(b'old data')
    staged = tmp_path / 'staged.parquet'
    staged.write_bytes(b'new data')
    relative = old.relative_to(tmp_path).as_posix()
    session = Mock()
    session.scalar.return_value = SimpleNamespace(file_path='changed' if changed else relative)
    run = SimpleNamespace(id='repair-run')
    target = old.with_name('repair-run.parquet')

    def failed_publish(*args, **kwargs):
        staged.rename(target)
        old.unlink()
        raise RuntimeError('simulated publish failure')

    publish = Mock(side_effect=failed_publish)
    monkeypatch.setattr(service, 'publish_partition', publish)
    with pytest.raises(ValueError if changed else RuntimeError):
        service.publish_partition_transaction(
            session, data_root=tmp_path, dataset_id='test', storage_policy={'layout': 'daily'},
            partition_key='2026-03-23', artifact_path=staged, row_count=1, run=run,
            expected_previous_path=relative,
        )
    assert old.read_bytes() == b'old data'
    assert staged.read_bytes() == b'new data'
    assert not target.exists()
    if changed:
        publish.assert_not_called()
    else:
        session.rollback.assert_called_once()
        backup = tmp_path / 'revisions/import_replacements/repair-run/old.parquet'
        assert backup.read_bytes() == b'old data'
