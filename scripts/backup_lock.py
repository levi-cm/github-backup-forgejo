"""Shared nonblocking lock for backup and local rating writers."""
import fcntl
import os
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def backup_lock(base, dry_run=False):
    # Directory locking covers dry runs before .backup.lock exists without
    # creating files. Keep the established lock for existing callers, too.
    descriptors = []
    try:
        directory = os.open(base, os.O_RDONLY | os.O_DIRECTORY)
        descriptors.append(directory)
        fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        path = Path(base) / '.backup.lock'
        if not dry_run or path.exists():
            descriptor = os.open(path, os.O_RDONLY if dry_run else os.O_WRONLY | os.O_CREAT, 0o600)
            descriptors.append(descriptor)
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)

