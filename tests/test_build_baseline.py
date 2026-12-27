"""A producer watches Git heads; the consumer trusts only matching OCI inputs."""

import asyncio
import gzip
import hashlib
import importlib.util
import io
import json
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from kernel_lab import baseline, git_checkout, oci, repo
from kernel_lab.config import BuildBaseline

entry = Path(__file__).resolve().parents[1] / "baseline/publish.py"
spec = importlib.util.spec_from_file_location("publisher", entry)
publisher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(publisher)
IMAGE = "example/build@sha256:" + "1" * 64
DEPS = "sha256:" + "a" * 64


def commit(root):
    repo.git(root, "add", "-A")
    repo.git(root, "commit", "-qm", "change")
    return repo.revision(root)


@pytest.fixture
def source(tmp_path):
    root = tmp_path / "source"
    root.mkdir()
    repo.git(root, "init", "-q", "-b", "main")
    (root / "file.cpp").write_bytes(b"original")
    (root / "file.h").write_bytes(b"header")
    first = commit(root)
    (root / "file.cpp").write_bytes(b"modified")
    (root / "other.cpp").write_bytes(b"added")
    second = commit(root)
    repo.git(root, "update-ref", "refs/heads/delivery", first)
    (root / "file.cpp").write_bytes(b"dirty")
    (root / "untracked").write_bytes(b"unused")
    return root, first, second


@pytest.fixture
def config(tmp_path):
    script = tmp_path / "build.sh"
    script.write_bytes(b"script")
    return dict(
        plan=dict(
            roots={},
            mounts=[],
            aliases={},
            script="build",
            targets=["all"],
            manifest={},
            dependencies=DEPS,
            image=IMAGE,
            uid=1000,
            cpu=4,
        ),
        files=dict(build=str(script)),
        memory_mb=4096,
        pull_secret="pull",
        reader="registry/reader",
        publisher="registry/push",
        timeout=300,
        state=str(tmp_path / "state"),
    )


def test_checkout_tracks_git_instead_of_user_working_tree(config, source, tmp_path):
    root, first, second = source
    _, files = publisher.profile(config)
    target = tmp_path / "checkout.tar.gz"
    records = publisher.checkout(root, first, config["plan"], files, target, None)
    for record in records.values():
        record[-1] = 100
    new = publisher.checkout(root, second, config["plan"], files, target, dict(files=records))
    assert new["file.h"] == records["file.h"]
    assert new["file.cpp"][-1] > 100
    assert not publisher.incremental(new, records, [])
    assert publisher.incremental(new, records, [".cpp"])
    assert not publisher.incremental(records, new, [".cpp"])
    with tarfile.open(target) as layer:
        assert layer.extractfile("checkout/file.cpp").read() == b"modified"
        assert not any("untracked" in p or ".git" in p for p in layer.getnames())
        assert layer.getmember("checkout/file.h").mtime == 100
    assert (root / "file.cpp").read_bytes() == b"dirty"
    with pytest.raises(ValueError, match="Dependency"):
        publisher.checkout(
            root, first, dict(config["plan"], roots={"a": "different"}), files, target, None
        )


def test_sources_retain_timestamps_only_when_unchanged(source):
    root, _, _ = source
    data = hashlib.sha256(b"header").hexdigest()
    (root / "symlink").symlink_to("file.h")
    (root / "bin").write_bytes(b"header")
    (root / "bin").chmod(0o755)
    now = (root / "file.cpp").stat().st_mtime_ns
    files = {name: [data, 0o644, 10203] for name in ("file.cpp", "file.h", "bin", "symlink", "missing")}
    assert git_checkout.source_times(root, files) == 1
    assert (root / "file.h").stat().st_mtime == 10203
    assert (root / "file.cpp").stat().st_mtime_ns == now
    assert (root / "bin").stat().st_mtime != 10203


def test_both_trusted_heads_deduplicate_and_failed_build_never_publishes(config, source, monkeypatch):
    root, first, second = source
    config["refs"] = [
        dict(repo=str(root), ref="refs/heads/" + name) for name in ("main", "delivery", "main")
    ]
    repo.git(root, "update-ref", "refs/heads/not-approved", second)
    service = publisher.Publisher(config)
    registry = {}
    calls = []

    def crane(verb, uri):
        if verb == "ls":
            return "\n".join(registry)
        assert verb == "digest"
        return registry[uri.split(":")[-1]]

    def upload(layer, tag, base=None):
        digest = "sha256:" + hashlib.sha256(layer.read_bytes()).hexdigest()
        registry[tag] = digest
        return digest

    def build(folder, source, parent):
        calls.append(source)
        if len(calls) == 1:
            raise RuntimeError("compile failed")
        with tarfile.open(folder / "build.tar", "w") as output:
            publisher.add(output, "ok", b"binary", 1)
        return dict(job_seconds=0)

    monkeypatch.setattr(service, "crane", crane)
    monkeypatch.setattr(service, "upload", upload)
    monkeypatch.setattr(service, "build", build)
    config["refs"] = config["refs"][:2]
    with pytest.raises(RuntimeError, match="Unpublished"):
        service.update()
    assert [tag[-40:] for tag in registry if tag.startswith("baseline-")] == [first]
    config["refs"].append(config["refs"][0])
    service.update()
    assert len(calls) == 2  # No retry while the identical revision is cooling down.
    now = publisher.time.time()
    monkeypatch.setattr(publisher.time, "time", lambda: now + 61)
    service.update()
    service.update()
    assert len(calls) == 3
    assert {tag[-40:] for tag in registry if tag.startswith("baseline-")} == {first, second}
    (root / "small.cpp").write_bytes(b"new")
    repo.git(root, "add", "small.cpp")
    repo.git(root, "commit", "-qm", "additional source")
    new = repo.revision(root)
    repo.git(root, "update-ref", "refs/heads/delivery", new)
    config["new_sources"] = [".cpp"]
    service.update()
    assert len(calls) == 4
    meta = next(service.state.glob("baseline-*-" + new + ".json"))
    assert json.loads(meta.read_text())["previous"] == second


def test_job_has_only_readonly_inputs_and_private_output(config):
    parent = dict(digest="sha256:" + "d" * 64)
    job = publisher.job(config, "demo", "registry@" + DEPS, parent)
    pod = job["spec"]["template"]["spec"]
    assert job["spec"]["backoffLimit"] == 0
    assert not pod["automountServiceAccountToken"]
    assert pod["securityContext"]["runAsNonRoot"]
    assert not any("secret" in v or "hostPath" in v for v in pod["volumes"])
    mounts = pod["containers"][0]["volumeMounts"]
    assert {m["mountPath"] for m in mounts if not m.get("readOnly")} == {"/tmp", "/out"}
    assert "registry/push" not in json.dumps(job)
    assert publisher.owner("demo", "uid")["ownerReferences"][0]["uid"] == "uid"


def test_build_key_follows_compiler_inputs(config, monkeypatch):
    key, files = publisher.profile(config)
    projection = SimpleNamespace(ref_hashes={k: hashlib.sha256(v).hexdigest() for k, v in files.items()})
    monkeypatch.setattr(baseline, "plan", lambda p: config["plan"])
    assert baseline.profile(projection) == key
    for field, value in {
        "dependencies": "sha256:" + "b" * 64,
        "image": "other@" + DEPS,
        "targets": ["another"],
        "mounts": [{"mountPath": "/vendor"}],
        "cpu": 2,
    }.items():
        updated = dict(config, plan=config["plan"] | {field: value})
        assert baseline.profile(projection) != publisher.profile(updated)[0]
    Path(config["files"]["build"]).write_bytes(b"other")
    assert publisher.profile(config)[0] != key


def test_reuse_only_compatible_changes(source):
    root, first, second = source
    assert baseline.incremental(root, first, second, [".cpp"])
    assert not baseline.incremental(root, first, second, [])
    assert not baseline.incremental(root, second, first, [".cpp"])
    (root / "added.h").write_text("header")
    assert not baseline.incremental(root, second, commit(root), [".cpp"])


def test_exact_digest_missing_and_readonly_identity(source, monkeypatch):
    root, first, second = source
    inputs = SimpleNamespace(
        image_inputs=SimpleNamespace(reader="reg", publisher="push"),
        baseline=BuildBaseline(script="build", targets=["all"], new_sources=[".cpp"]),
    )
    pr = SimpleNamespace(
        inputs=inputs,
        build_profile="b" * 64,
        git_images={},
        sources={"c": root},
        revisions={"baseline": first, "c": second},
    )

    async def miss(*args, **kwargs):
        return None

    monkeypatch.setattr(oci, "crane", miss)
    assert asyncio.run(baseline.resolve(pr, "baseline")) is None

    async def hit(channel, verb, tag, missing):
        assert tag == "push:baseline-v1-" + "b" * 64 + "-" + first
        return DEPS

    monkeypatch.setattr(oci, "crane", hit)
    value = asyncio.run(baseline.resolve(pr, "c"))
    assert asyncio.run(baseline.resolve(pr, "baseline", checkout=(root, second))) == value
    (root / "added.h").write_text("shadow")
    shadow = commit(root)
    assert asyncio.run(baseline.resolve(pr, "baseline", checkout=(root, shadow))) is None
    assert value.revision == first
    assert value.reference == "reg@" + DEPS
    assert "kl-build-a" in oci.ImageInputs([], [], "key", IMAGE, build=value).labels()
    plain = oci.ImageInputs([], [], "key", IMAGE)
    pod = dict(
        volumes=[publisher.image(oci.VOLUME, IMAGE)], containers=[dict(name="sandbox", volumeMounts=[])]
    )
    plain.verify(pod)
    pod["containers"][0]["volumeMounts"].append(oci.BUILD_MOUNT)
    with pytest.raises(RuntimeError, match="挂载"):
        plain.verify(pod)
    with pytest.raises(RuntimeError, match="基线与源码"):
        oci.ImageInputs([], [], "key", IMAGE, revision=second, build=value).verify(pod)


def test_artifact_cannot_reach_outside_build_root(tmp_path):
    target = tmp_path / "bad.tar"
    with tarfile.open(target, "w") as tar:
        item = tarfile.TarInfo("../other")
        tar.addfile(item, io.BytesIO(b""))
    with pytest.raises(tarfile.FilterError):
        publisher.validate(target)


@pytest.mark.parametrize("recover", [True, False])
def test_export_checks_for_silent_truncation(config, tmp_path, monkeypatch, recover):
    service = publisher.Publisher(config)
    data = gzip.compress(b"build data")
    copies = []

    def transfer(verb, *args, **kwargs):
        if verb == "exec":
            return hashlib.sha256(data).hexdigest().encode() + b"  /tmp/build.tgz"
        assert verb == "cp" and "--retries=3" in args
        copies.append(args[-1])
        Path(args[-1]).write_bytes(data if recover and len(copies) == 2 else data[:-4])

    monkeypatch.setattr(service, "kube", transfer)
    output = tmp_path / "build.tar"
    if recover:
        service.export("reader", tmp_path)
        assert output.read_bytes() == b"build data"
    else:
        with pytest.raises(ValueError, match="Incomplete"):
            service.export("reader", tmp_path)
        assert not output.exists()
    assert len(copies) == 2


def test_failed_tip_backs_off_across_scans_but_not_new_commits(config, source, monkeypatch):
    root, first, second = source
    repo.git(root, "update-ref", "refs/heads/delivery", second)
    config["refs"] = [dict(repo=str(root), ref="refs/heads/" + name) for name in ("main", "delivery")]
    calls = []

    def fail(self, repo, revision, *args):
        calls.append(revision)
        raise RuntimeError("compile failure")

    monkeypatch.setattr(publisher.Publisher, "publish", fail)
    monkeypatch.setattr(publisher.Publisher, "crane", lambda *args: "")
    clock = [1000]
    monkeypatch.setattr(publisher.time, "time", lambda: clock[0])
    for delay in (60, 120, 240, 480, 960, 1800, 1800):
        before = len(calls)
        with pytest.raises(RuntimeError, match="Unpublished"):
            publisher.Publisher(config).update()
        clock[0] += delay - 1
        publisher.Publisher(config).update()
        assert calls[before:] == [second]
        clock[0] += 1
    clock[0] -= 1
    repo.git(root, "update-ref", "refs/heads/delivery", first)
    with pytest.raises(RuntimeError, match="Unpublished"):
        publisher.Publisher(config).update()
    assert calls[-1] == first
