from datetime import date

import pytest

from quantstone_data.collectors.wind_l2_sz import archive, baidu

DAY = date(2026, 3, 25)


@pytest.fixture
def files(tmp_path, monkeypatch):
    source = tmp_path / 'download.7z'
    source.write_bytes(b'original archive')
    root = tmp_path / 'retained'
    root.mkdir()
    monkeypatch.setenv('WIND_L2_ARCHIVE_ROOT', str(root))
    return source, root


def test_copy_verify_and_resume(files):
    source, root = files
    target = archive.preserve_archive(DAY, source)
    assert target == root / '202603/20260325.7z'
    assert target.read_bytes() == source.read_bytes()
    assert target.stat().st_ino != source.stat().st_ino
    modified = target.stat().st_mtime_ns
    assert archive.preserve_archive(DAY, source) == target
    assert target.stat().st_mtime_ns == modified
    source.unlink()
    assert target.read_bytes() == b'original archive'


def test_same_size_conflict_keeps_both(files):
    source, _ = files
    target = archive.preserve_archive(DAY, source)
    source.write_bytes(b'changed! archive')
    assert source.stat().st_size == target.stat().st_size
    with pytest.raises(RuntimeError, match='冲突'):
        archive.preserve_archive(DAY, source)
    assert target.read_bytes() == b'original archive'
    assert source.read_bytes() == b'changed! archive'


def test_copy_verification_failure_keeps_source(files, monkeypatch):
    source, root = files
    monkeypatch.setattr(archive, '_digest', lambda _: 'wrong')
    with pytest.raises(RuntimeError, match='校验失败'):
        archive.preserve_archive(DAY, source)
    assert source.exists()
    assert not list(root.rglob('*.7z'))
    assert not list(root.rglob('*.copying'))


def test_unconfigured_and_missing_root(files, monkeypatch):
    source, root = files
    monkeypatch.delenv('WIND_L2_ARCHIVE_ROOT')
    assert archive.preserve_archive(DAY, source) is None
    monkeypatch.setenv('WIND_L2_ARCHIVE_ROOT', str(root / 'missing'))
    with pytest.raises(RuntimeError, match='已存在'):
        archive.preserve_archive(DAY, source)
    assert not (root / 'missing').exists()


def test_download_cannot_return_when_archiving_fails(files, monkeypatch):
    source, _ = files
    monkeypatch.setattr(baidu, '_download_archive', lambda *_: source)
    def fail(*_):
        raise OSError('disk full')
    monkeypatch.setattr(baidu, 'preserve_archive', fail)
    with pytest.raises(OSError, match='disk full'):
        baidu.ensure_archive(DAY, source)
    assert source.exists()


def test_archive_must_not_share_download_path(files):
    source, _ = files
    target = archive.preserve_archive(DAY, source)
    with pytest.raises(RuntimeError, match='重合'):
        archive.preserve_archive(DAY, target)
