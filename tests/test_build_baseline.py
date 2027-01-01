"""A producer watches Git heads; the consumer trusts only matching OCI inputs."""

import asyncio
import gzip
import hashlib
import importlib.util
import io
import json
import subprocess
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
    root, first, _ = source
    data = hashlib.sha256(b"header").hexdigest()
    (root / "symlink").symlink_to("file.h")
    (root / "bin").write_bytes(b"header")
    (root / "bin").chmod(0o755)
    now = (root / "file.cpp").stat().st_mtime_ns
    files = {name: [data, 0o644, 10203] for name in ("file.cpp", "file.h", "bin", "symlink", "missing")}
    assert git_checkout.source_times(root, files, first) == 1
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


def test_clean_build_can_still_inherit_oci_payloads(config, source, monkeypatch):
    root, first, second = source
    service = publisher.Publisher(config)
    key, files = publisher.profile(config)
    built_from, uploaded = [], []

    def build(folder, src, parent):
        built_from.append(parent)
        with tarfile.open(folder / "build.tar", "w") as stream:
            publisher.add(stream, "unchanged.o", b"x" * 8192, 0)
        return dict(job_seconds=0)

    def upload(path, tag, base=None):
        uploaded.append((tag, base))
        return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()

    monkeypatch.setattr(service, "build", build)
    monkeypatch.setattr(service, "upload", upload)
    service.publish(root, first, files, key, "first", None)
    parent = json.loads((service.state / "first.json").read_bytes())
    assert parent["output_sha256"] == {"unchanged.o": publisher.sha(b"x" * 8192)}
    info = service.publish(root, second, files, key, "second", parent)
    assert built_from == [None, None] and info["previous"] is None
    assert uploaded[-1] == ("second", parent["digest"])
    assert info["storage_parent"] == parent["digest"]
    assert info["reused_bytes"] == info["raw_bytes"] == 8192 and info["depth"] == 2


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
        if not tag.endswith("-" + first):
            return None
        if tag == "push:baseline-v2-" + "b" * 64 + "-" + first:
            return None  # Old artifacts remain readable.
        assert tag == "push:baseline-v1-" + "b" * 64 + "-" + first
        return DEPS

    monkeypatch.setattr(oci, "crane", hit)
    value = asyncio.run(baseline.resolve(pr, "c"))
    assert asyncio.run(baseline.resolve(pr, "baseline", checkout=(root, second))) == value
    (root / "added.h").write_text("shadow")
    shadow = commit(root)
    assert asyncio.run(baseline.resolve(pr, "baseline", checkout=(root, shadow))) is None
    requests = []

    async def exact(channel, verb, tag, missing):
        requests.append(tag)
        assert tag.endswith("-" + shadow)
        return DEPS if ":baseline-v1-" in tag else None

    # A newly shadowing header rules out an incremental restore, but not a
    # complete trusted build of this exact tree.
    monkeypatch.setattr(oci, "crane", exact)
    pr.revisions["c"] = shadow
    artifact = asyncio.run(baseline.resolve(pr, "c"))
    assert artifact.revision == shadow and artifact.profile == pr.build_profile
    assert asyncio.run(baseline.resolve(pr, "baseline", checkout=(root, shadow))) == artifact
    assert [t.split("-")[1] for t in requests] == ["v2", "v1", "v2"]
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
        assert output.read_bytes() == data
        assert gzip.decompress(output.read_bytes()) == b"build data"
        assert not (tmp_path / "build.tgz").exists()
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


@pytest.mark.parametrize("compressed", [False, True])
def test_published_tar_roundtrip_keeps_ninja_timestamps(tmp_path, compressed):
    payload = tmp_path / "build.tar"
    data = b"object" * 8000
    with tarfile.open(payload, "w:gz" if compressed else "w", format=tarfile.PAX_FORMAT) as tar:
        info = tarfile.TarInfo("main.o")
        info.pax_headers["mtime"] = "1730000000.123456789"
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    assert publisher.validate(payload) == hashlib.sha256(payload.read_bytes()).hexdigest()
    subprocess.run(["tar", "--no-same-owner", "-xf", payload, "-C", tmp_path], check=True)
    restored = tmp_path / "main.o"
    assert restored.read_bytes() == data
    assert restored.stat().st_mtime_ns == 1730000000123456789
    if compressed:
        assert payload.stat().st_size < len(data)
        payload.write_bytes(payload.read_bytes()[:-3])
        with pytest.raises((EOFError, gzip.BadGzipFile)):
            publisher.validate(payload)


def test_layer_inherits_payloads_but_not_paths_modes_or_stale_files(tmp_path, config):
    volume = tmp_path / "volume"
    volume.mkdir()
    parent = None
    for index in (1, 2):
        path = tmp_path / "input"
        with tarfile.open(path, "w:gz") as source:
            entry = tarfile.TarInfo("old" if index == 1 else "new")
            entry.size = 4
            entry.mode = 0o640 if index == 1 else 0o755
            entry.pax_headers = {"mtime": f"1000000000.00000000{index}"}
            source.addfile(entry, io.BytesIO(b"data"))
            publisher.add(source, "other", bytes([index]), 1)
        bundle = tmp_path / f"{index}.tar.gz"
        meta = dict(revision=str(index), profile="same", files={})
        info = publisher.pack(path, bundle, meta, parent)
        assert info["output_sha256"] == {
            entry.name: publisher.sha(b"data"),
            "other": publisher.sha(bytes([index])),
        }
        with tarfile.open(bundle) as layer:
            if index == 2:
                assert info["base"] == DEPS and info["reused_bytes"] == 4
                assert "objects/" + publisher.sha(b"data") not in layer.getnames()
            for member in layer:
                if not member.name.startswith("objects/"):
                    (volume / member.name).unlink(missing_ok=True)
                layer.extract(member, volume, filter="data")
        parent = dict(info, digest=DEPS, **meta)
        dest = tmp_path / f"out{index}"
        manifest = json.loads((volume / "baseline.json").read_bytes())
        git_checkout.extract(volume, manifest, dest)
        output = dest / entry.name
        assert output.read_bytes() == b"data" and output.stat().st_mode & 0o777 == entry.mode
        assert output.stat().st_mtime_ns == 1000000000000000000 + index
        assert (dest / "other").read_bytes() == bytes([index])
    assert not (dest / "old").exists()
    job = publisher.job(config, "test", "example", parent)
    command = job["spec"]["template"]["spec"]["containers"][0]["command"][2]
    restore = (
        command.split("cd /work")[0]
        .replace("/previous", str(volume))
        .replace("/out/build", str(tmp_path / "builder"))
    )
    subprocess.run(["bash", "-ec", restore], check=True)
    assert (tmp_path / "builder/new").read_bytes() == b"data"
    assert publisher.pack(path, bundle, meta, dict(parent, depth=8))["base"] is None
    assert publisher.pack(path, bundle, meta, dict(parent, profile="changed"))["base"] is None
    (volume / "objects" / publisher.sha(b"data")).unlink()
    with pytest.raises(subprocess.CalledProcessError):
        git_checkout.extract(volume, manifest, tmp_path / "bad")
    assert not (tmp_path / "bad").exists()
    (volume / "build.parts").unlink()
    (volume / "build.parts").write_bytes(b"oops\n")
    with pytest.raises(RuntimeError, match="checksum"):
        git_checkout.extract(volume, manifest, tmp_path / "bad")


def test_publisher_limits_files_to_build_recipe_and_keeps_required_inputs(config, tmp_path, monkeypatch):

    recipe = BuildBaseline(script="build", targets=["all"], files=[])
    config["plan"]["files"] = recipe.inputs(["guidance", "build"])
    config["files"]["guidance"] = str(tmp_path / "removed.md")
    key, files = publisher.profile(config)
    assert files == {"build": b"script"}
    monkeypatch.setattr(baseline, "plan", lambda p: config["plan"])
    projection = SimpleNamespace(ref_hashes={"build": publisher.sha(b"script"), "guidance": "ignored"})
    assert baseline.profile(projection) == key
    config["plan"]["aliases"]["guidance"] = "guide.md"
    with pytest.raises(ValueError, match="Missing required"):
        publisher.profile(config)
    recipe.files = ["guidance"]
    with pytest.raises(ValueError, match="移除"):
        recipe.inputs(["build"])
    config["plan"]["files"] = recipe.inputs(config["files"])
    with pytest.raises(FileNotFoundError):
        publisher.profile(config)
    config["plan"].pop("files")
    with pytest.raises(FileNotFoundError):
        publisher.profile(config)


def test_private_checkout_retains_executable_timestamp_under_strict_umask(source):
    root, _, _ = source
    tool = root / "build"
    tool.write_text("build")
    tool.chmod(0o755)
    revision = commit(root)
    files = {"build": [publisher.sha(b"build"), 0o755, 202]}
    tool.chmod(0o700)
    assert git_checkout.source_times(root, files, revision) == 1
    assert tool.stat().st_mtime == 202
    assert tool.stat().st_mode & 0o777 == 0o700
    tool.chmod(0o600)
    assert git_checkout.source_times(root, files, revision) == 0
