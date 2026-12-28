import hashlib
import json
import stat
import subprocess
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from kernel_lab import samples, verification


def invoke(tmp_path, command, *, readonly=True):
    return subprocess.run(
        [
            "bwrap",
            "--ro-bind",
            "/usr",
            "/usr",
            "--symlink",
            "usr/lib",
            "/lib",
            "--symlink",
            "usr/lib64",
            "/lib64",
            "--dev",
            "/dev",
            "--setenv",
            "PATH",
            "/usr/bin",
            "--chdir",
            "/out",
            "--bind",
            str(tmp_path / "out"),
            "/out",
            "--ro-bind",
            str(tmp_path / "tests"),
            "/tests",
            "--ro-bind" if readonly else "--bind",
            str(tmp_path / "shared"),
            "/inputs/real",
            "bash",
            "-ec",
            command,
        ],
        capture_output=True,
        timeout=10,
    )


@pytest.fixture
def data(tmp_path):
    for folder in ("tests", "out", "shared"):
        (tmp_path / folder).mkdir()
    shared = tmp_path / "shared"
    (shared / "model").write_bytes(b"sample")
    (shared / "pointer").symlink_to("model")
    with zipfile.ZipFile(shared / "models.zip", "w") as archive:
        archive.writestr("part/模型", b"zipped")
        archive.writestr("part/another", b"second")
        bad = zipfile.ZipInfo("link")
        bad.external_attr = stat.S_IFLNK << 16
        archive.writestr(bad, "model")
    return {"my_data": {"target": "/inputs/real", "subpath": "parts"}, "other": {"target": "/unused"}}


def test_share_regular_and_zip_samples_through_readonly_materials(data, tmp_path):
    selected = [
        dict(path="model", purpose="control"),
        dict(path="models.zip", member="part/模型", purpose="边界", options={"load": True}),
        dict(path="models.zip", member="part/another", purpose="second"),
        dict(path="models.zip", member="part/模型", purpose="边界", options={"load": False}),
    ]
    (tmp_path / "out/samples.json").write_text(json.dumps(selected))
    command = samples.command(data)
    assert invoke(tmp_path, command, readonly=False).returncode
    result = invoke(tmp_path, command)
    assert result.returncode == 0, result.stderr
    manifest = json.loads(result.stdout)
    assert [s["sha256"] for s in manifest] == [
        hashlib.sha256(b).hexdigest() for b in (b"sample", b"zipped", b"second", b"zipped")
    ]
    assert manifest[1]["resource"] == "my_data" and manifest[1]["options"] == {"load": True}
    root = tmp_path / "tests"
    hashes = verification.materials(
        root, SimpleNamespace(mount_manifest=lambda: data), None, None, {}, b"", None, None, manifest
    )
    assert hashes["/tests/samples.json"] == hashlib.sha256(result.stdout).hexdigest()
    assert invoke(tmp_path, samples.command()).returncode == 0
    assert samples.combine(manifest, manifest) == manifest
    assert samples.combine(manifest, [dict(manifest[1], options={"load": False})]) == manifest
    (tmp_path / "shared/model").write_bytes(b"drift")
    assert invoke(tmp_path, samples.command()).returncode
    with pytest.raises(ValueError, match="摘要"):
        samples.combine(manifest, json.loads(invoke(tmp_path, command).stdout))


def test_untrusted_references_cannot_change_the_mount_or_escape(data, tmp_path):
    command = samples.command(data)
    assert invoke(tmp_path, command).stdout == b"[]"
    path = tmp_path / "out/samples.json"
    for bad in (
        dict(path="pointer"),
        dict(path="../secret"),
        dict(path="/etc/passwd"),
        dict(path="model", resource="other-root"),
        dict(path="models.zip", member="../bad"),
        dict(path="models.zip", member="link"),
        dict(path="model", sha256="0" * 64),
        dict(path="model", verdict="pass"),
    ):
        path.write_text(json.dumps([dict(purpose="test", **bad)]))
        assert invoke(tmp_path, command).returncode, bad
    path.unlink()
    path.symlink_to(Path("/inputs/real/model"))
    assert invoke(tmp_path, command).returncode
