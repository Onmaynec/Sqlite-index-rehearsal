"""Private workspace, resource checks and snapshot preparation accounting."""
import contextvars
import os
import shutil
import time
from pathlib import Path

from .config import RehearsalError

CURRENT = contextvars.ContextVar("rehearsal_resources", default=None)
MIB = 1024 * 1024


def directory_bytes(root):
    total = 0
    for folder, _, files in os.walk(root):
        for name in files:
            try:
                total += (Path(folder) / name).stat().st_size
            except FileNotFoundError:
                pass
    return total


def check_disk(root, *, max_temp_mib=None, min_free_mib=0, additional=0):
    free = shutil.disk_usage(root).free
    if free < additional + min_free_mib * MIB:
        raise RehearsalError("insufficient free disk space for rehearsal", code="resource_limit")
    if max_temp_mib is not None and directory_bytes(root) + additional > max_temp_mib * MIB:
        raise RehearsalError("temporary disk budget exceeded", code="resource_limit")


def preparation(source, dest, timeout_ms, *, backup, live=False):
    """Clone only closed, private snapshots; never file-copy a live source."""
    context = CURRENT.get()
    size = source.stat().st_size
    if context is not None:
        check_disk(context["root"], max_temp_mib=context["max_temp_mib"],
                   min_free_mib=context["min_free_mib"], additional=size)
    start = time.monotonic()
    method = "sqlite_backup"
    if live or any(Path(str(source) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
        backup(source, dest, timeout_ms)
    else:
        try:
            import fcntl
            with source.open("rb") as src, dest.open("xb") as dst:
                fcntl.ioctl(dst.fileno(), 0x40049409, src.fileno())  # Linux FICLONE
            method = "reflink"
        except (ImportError, OSError):
            dest.unlink(missing_ok=True)
            method = "buffered_copy"
            with source.open("rb") as src, dest.open("xb") as dst:
                for block in iter(lambda: src.read(MIB), b""):
                    if time.monotonic() - start >= timeout_ms / 1000:
                        raise RehearsalError("snapshot copy timed out", code="timeout")
                    dst.write(block)
        if time.monotonic() - start >= timeout_ms / 1000:
            raise RehearsalError("snapshot copy timed out", code="timeout")
    if context is not None:
        context["copy_ms"] += (time.monotonic() - start) * 1000
        context["logical_copy_bytes"] += dest.stat().st_size
        context["methods"][method] = context["methods"].get(method, 0) + 1
        check_disk(context["root"], max_temp_mib=context["max_temp_mib"],
                   min_free_mib=context["min_free_mib"])
