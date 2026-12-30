"""Isolated helper for ccache's flat file backend. No source or agent code runs here."""

import fcntl
import os
import re
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

LIMIT_MIB = 256


def copy_entries(source, dest):
    count = size = 0
    if not source.is_dir():
        return count, size
    dest.mkdir(parents=True, exist_ok=True)
    for item in source.iterdir():
        # Only opaque flat ccache entries, never config files, links, raw paths or stats.
        if not re.fullmatch("[0-9a-z]{32,40}", item.name):
            continue
        target = dest / item.name
        try:
            fd = os.open(item, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            continue
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or not 2 < st.st_size <= LIMIT_MIB * 1024**2 - size:
                continue
            if target.exists() and st.st_mtime_ns <= target.stat().st_mtime_ns:
                continue
            if os.pread(fd, 2, 0) != b"\xcc\xac":
                continue
            tmp = tempfile.NamedTemporaryFile(dir=dest, delete=False)
            try:
                with tmp:
                    left = st.st_size
                    while left and (block := os.read(fd, min(left, 1024 * 1024))):
                        tmp.write(block)
                        left -= len(block)
                    if left:
                        continue
                stamp = min(os.stat(tmp.name).st_mtime_ns, st.st_mtime_ns)
                os.utime(tmp.name, ns=(stamp, stamp))
                os.replace(tmp.name, target)
            finally:
                Path(tmp.name).unlink(missing_ok=True)
            count += 1
            size += st.st_size
        finally:
            os.close(fd)
    return count, size


def sync(action, key):
    if not re.fullmatch(r"dev|[a-f0-9]{40,64}", key):
        raise ValueError("Invalid cache partition")
    root = Path("/cache")
    private = Path("/exchange")
    lock = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX if action == "save" else fcntl.LOCK_SH)
        if action == "load":
            return copy_entries(root / key, private)
        result = copy_entries(private, root / key)
        subprocess.run(
            [
                "ccache",
                "--trim-dir",
                root,
                "--trim-max-size",
                f"{LIMIT_MIB}MiB",
                "--trim-method",
                "mtime",
            ],
            check=True,
        )
        return result
    finally:
        os.close(lock)


if __name__ == "__main__":
    result = sync(*sys.argv[1:])
    Path("/dev/termination-log").write_text("{} {}".format(*result))
