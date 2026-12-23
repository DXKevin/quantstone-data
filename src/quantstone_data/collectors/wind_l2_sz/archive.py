"""下载完成的 Wind 原始日包独立归档；不参与正式数据 Catalog。"""

import hashlib
import os
from datetime import date
from pathlib import Path


def _digest(path: Path) -> str:
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def preserve_archive(run_date: date, source: Path) -> Path | None:
    """配置后必须复制、校验成功才能返回；调用者失败时保留下载缓存。"""
    configured = os.environ.get('WIND_L2_ARCHIVE_ROOT', '').strip()
    if not configured:
        return None
    # 根目录由运维预建；挂载或权限异常不自动退回其他位置。
    root = Path(configured)
    if not root.is_absolute() or not root.is_dir():
        raise RuntimeError('WIND_L2_ARCHIVE_ROOT 必须是已存在的绝对目录')
    target = root / f'{run_date:%Y%m}' / f'{run_date:%Y%m%d}.7z'
    if source.resolve() == target.resolve():
        raise RuntimeError('Wind 原包归档目录不能与下载缓存重合')
    target.parent.mkdir(exist_ok=True)
    import fcntl

    with target.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if target.exists():
            if target.stat().st_size != source.stat().st_size or _digest(target) != _digest(source):
                raise RuntimeError(f'Wind 原包归档内容冲突：{target.name}，保留双方文件待核对')
            return target
        partial = target.with_suffix('.7z.copying')
        try:
            checksum = hashlib.sha256()
            with source.open('rb') as incoming, partial.open('wb') as outgoing:
                while block := incoming.read(8 * 1024 * 1024):
                    outgoing.write(block)
                    checksum.update(block)
                outgoing.flush()
                os.fsync(outgoing.fileno())
            if (
                partial.stat().st_size != source.stat().st_size
                or _digest(partial) != checksum.hexdigest()
            ):
                raise RuntimeError('Wind 原包归档复制校验失败，保留下载缓存')
            os.replace(partial, target)
            directory = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            partial.unlink(missing_ok=True)
    return target
