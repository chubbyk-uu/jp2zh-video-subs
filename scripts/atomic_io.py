from __future__ import annotations

from contextlib import contextmanager
import errno
import os
from pathlib import Path
import shutil
import tempfile
import time
from typing import Callable, Iterator, TextIO

from path_locks import path_locks


def retry_busy(action: Callable[[], object], *, target: Path | None = None) -> None:
    """Bound retries to file sharing errors and likely locks on writable Windows files."""
    for delay in (0.1, 0.3, 0.6, None):
        try:
            action()
            return
        except OSError as exc:
            code = getattr(exc, "winerror", None)
            # Windows may report Access Denied on rename/delete of a file open without FILE_SHARE_DELETE.
            busy = exc.errno == errno.EBUSY or code in (32, 33)
            if code == 5 and os.name == "nt" and target is not None:
                busy = target.is_file() and os.access(target, os.W_OK)
            if delay is None or not busy:
                raise
            time.sleep(delay)


@contextmanager
def atomic_text_writer(path: Path, encoding: str = "utf-8") -> Iterator[TextIO]:
    """Reserve the destination and atomically promote a writer-owned temporary file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path_locks([path], namespace="writer"):
        output = tempfile.NamedTemporaryFile(mode="w", encoding=encoding, dir=path.parent,
                                             prefix=path.name + ".", suffix=".part", delete=False)
        partial = Path(output.name)
        try:
            with output:
                yield output
            retry_busy(lambda: partial.replace(path), target=path)
        finally:
            partial.unlink(missing_ok=True)


def atomic_write_text(path: Path, content: str, encoding: str = "utf-8") -> None:
    with atomic_text_writer(path, encoding) as output:
        output.write(content)


def atomic_copy_file(source: Path, destination: Path) -> None:
    with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=destination.name + ".",
                                     suffix=".part", delete=False) as handle:
        temporary = Path(handle.name)
    try:
        retry_busy(lambda: shutil.copy2(source, temporary))
        retry_busy(lambda: temporary.replace(destination), target=destination)
    finally:
        temporary.unlink(missing_ok=True)
