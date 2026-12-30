"""Publish ccache entries from operator-controlled compilation only."""

import fcntl
import io
import os
import re
import tempfile
from contextlib import ExitStack
from pathlib import Path
from zipfile import ZIP_STORED, ZipFile

MAX_BYTES = 96 * 1024**2
MAX_ARCHIVE = MAX_BYTES + 4 * 1024**2
ENTRY = r"(?:[0-9a-z]/){2,4}[0-9a-z]{24,40}[MR]"


# Runs as the unprivileged build user. Keep config, statistics, raw files and
# symlinks out of the archive. Results are already compressed by ccache.
def export(seed_path, *, root="/out/ccache", published="/kl-ccache/entries.zip"):
    return f"""
import filecmp, pathlib, re, sys, zipfile, zlib
root = pathlib.Path({root!r})
seed = pathlib.Path({seed_path!r}) if {seed_path is not None} else None
published = pathlib.Path({published!r})
prior = {{}}
if published.is_file():
    with zipfile.ZipFile(published) as previous:
        prior = {{item.filename: item.CRC for item in previous.infolist()}}
used = 0
with zipfile.ZipFile(sys.stdout.buffer, 'w') as archive:
    for path in root.rglob('*'):
        key = path.relative_to(root).as_posix()
        if not re.fullmatch({ENTRY!r}, key) or not path.is_file() or path.resolve() != path:
            continue
        if seed and (seed/key).is_file() and filecmp.cmp(seed/key, path, shallow=False):
            continue
        if key in prior and prior[key] == zlib.crc32(path.read_bytes()):
            continue
        used += path.stat().st_size
        if used > {MAX_BYTES}:
            break
        archive.write(path, key)
"""


def publish(directory: Path, payload: bytes):
    """Validate then replace atomically. Concurrent baseline runs may add different keys."""
    if len(payload) > MAX_ARCHIVE:
        raise ValueError("编译缓存超限")
    target = directory / "entries.zip"
    with ExitStack() as stack:
        lock = stack.enter_context((directory / ".lock").open("a"))
        fcntl.flock(lock, fcntl.LOCK_EX)
        incoming = stack.enter_context(ZipFile(io.BytesIO(payload)))
        if not incoming.infolist():
            return 0
        if sum(entry.file_size for entry in incoming.infolist()) > MAX_BYTES:
            raise ValueError("编译缓存条目超限")
        archives = [incoming]
        if target.exists():
            archives.append(stack.enter_context(ZipFile(target)))
        tmp = stack.enter_context(tempfile.NamedTemporaryFile(dir=directory, delete_on_close=False))
        used = 0
        seen = set()
        with ZipFile(tmp, "w") as output:
            for archive in archives:
                for entry in archive.infolist():
                    if not re.fullmatch(ENTRY, entry.filename) or entry.compress_type != ZIP_STORED:
                        raise ValueError("无效的编译缓存条目")
                    if entry.filename in seen or used + entry.file_size > MAX_BYTES:
                        continue
                    data = archive.read(entry)
                    if not data.startswith(b"\xcc\xac"):
                        raise ValueError("无效的 ccache 文件头")
                    output.writestr(entry.filename, data)
                    used += len(data)
                    seen.add(entry.filename)
        tmp.close()
        os.replace(tmp.name, target)
        return len(incoming.infolist())
