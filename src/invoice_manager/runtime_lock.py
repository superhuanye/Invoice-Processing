"""Hold one local application process per ledger during recovery and monitoring."""

from collections.abc import Iterator
from contextlib import contextmanager
import errno
import os
from pathlib import Path
import stat

from .config import AppConfig
from .paths import absolute_path, directory_chain, is_reparse_point


class LedgerInUseError(RuntimeError):
    """Another application instance already holds the ledger lock."""


def _check_lock_file(path: Path, entry: os.stat_result) -> None:
    if is_reparse_point(entry) or entry.st_nlink != 1 or not stat.S_ISREG(entry.st_mode):
        raise ValueError(f'Unsafe ledger lock file: {path}')


def _lock(fd: int) -> None:
    if os.name == 'nt':
        import msvcrt

        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


@contextmanager
def ledger_lock(config: AppConfig, *, create_parent: bool = False) -> Iterator[None]:
    """Keep the lock open until the application stops using this ledger."""
    path = absolute_path(config.data_dir / 'app.lock')
    directory_chain(path.parent)
    if create_parent:
        path.parent.mkdir(parents=True, exist_ok=True)
        directory_chain(path.parent)
    try:
        _check_lock_file(path, path.lstat())
    except FileNotFoundError:
        pass
    flags = os.O_CREAT | os.O_RDWR | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0)
    fd = os.open(path, flags, 0o600)
    try:
        opened = os.fstat(fd)
        current = path.lstat()
        _check_lock_file(path, opened)
        _check_lock_file(path, current)
        if not os.path.samestat(opened, current):
            raise ValueError(f'Unsafe ledger lock file: {path}')
        try:
            _lock(fd)
        except OSError as error:
            if error.errno not in (errno.EACCES, errno.EAGAIN):
                raise
            raise LedgerInUseError('This invoice directory is already open in another instance.') from error
        yield
    finally:
        os.close(fd)
