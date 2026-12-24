import io
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from zipfile import ZipFile

import pytest

from kernel_lab import ccache


def blob(name, data=b"\xcc\xacresult"):
    buffer = io.BytesIO()
    with ZipFile(buffer, "w") as archive:
        archive.writestr(name, data)
    return buffer.getvalue()


KEY = "a/b/" + "c" * 31


def test_only_new_ccache_entries_are_exported(tmp_path):
    root, seed, shared = (tmp_path / n for n in ("private", "seed", "share"))
    for dest in [root, seed]:
        (dest / "a/b").mkdir(parents=True)
        (dest / (KEY + "R")).write_bytes(b"\xcc\xacseed")
    shared.mkdir()
    (root / "ccache.conf").write_text("not an entry")
    (root / "stats").touch()
    (root / (KEY + "M")).write_bytes(b"\xcc\xacmanifest")
    (root / ("a/b/" + "b" * 31 + "R")).symlink_to(root / (KEY + "R"))
    code = (
        ccache.EXPORT.replace("/out/ccache", str(root))
        .replace("/refs/cache", str(seed))
        .replace("/kl-ccache", str(shared))
    )

    def send():
        data = subprocess.check_output([sys.executable, "-I", "-c", code])
        return ccache.publish(shared, data)

    assert send() == 1
    assert send() == 0
    with ZipFile(shared / "entries.zip") as z:
        assert z.namelist() == [KEY + "M"]
    (root / (KEY + "M")).write_bytes(b"\xcc\xacnew")
    assert send() == 1
    with ZipFile(shared / "entries.zip") as z:
        assert z.read(KEY + "M") == b"\xcc\xacnew"


def test_concurrent_publication_and_failed_updates(tmp_path):
    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(lambda s: ccache.publish(tmp_path, blob(KEY + s)), ["M", "R"])) == [1, 1]
    target = tmp_path / "entries.zip"
    with ZipFile(target) as z:
        assert sorted(z.namelist()) == [KEY + "M", KEY + "R"]
    before = target.read_bytes()
    for invalid in [blob("../escape"), blob("ccache.conf"), blob(KEY + "R", b"text")]:
        with pytest.raises(ValueError):
            ccache.publish(tmp_path, invalid)
        assert target.read_bytes() == before
