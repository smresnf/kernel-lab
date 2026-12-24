"""Exercise the same Git and projection boundaries without a live cluster."""

import hashlib
import json
import os
import shutil
from uuid import uuid4

import pytest

from kernel_lab import pods, repo
from kernel_lab.config import Launch, PodCheck, PodInputs, Project, Settings
from kernel_lab.inputs import Projection


def _commit(path, name, contents):
    path.mkdir(exist_ok=True, parents=True)
    if not (path / ".git").exists():
        repo.git(path, "init", "-q")
    (path / name).write_bytes(contents)
    repo.git(path, "add", name)
    repo.git(path, "commit", "-qm", "fixture")
    return repo.revision(path)


def _child(path, name, child_sha):
    repo.git(path, "update-index", "--add", "--cacheinfo", "160000", child_sha, name)
    repo.git(path, "commit", "-qm", "pin module")
    return repo.revision(path)


@pytest.mark.skipif(not shutil.which("git-lfs"), reason="Needs local Git LFS")
def test_real_submodules_lfs_and_verification_snapshot(tmp_path):
    source = tmp_path / "source"
    _commit(source, ".gitattributes", b"*.step filter=lfs diff=lfs merge=lfs -text\n")
    _commit(source, "hello.cpp", b"int main(){}\n")
    _commit(source, "models.txt", b"tracked")
    sample = b"ISO-10303-21;\nEND-ISO-10303-21;\n"
    oid = hashlib.sha256(sample).hexdigest()
    obj = source / ".git/lfs/objects" / oid[:2] / oid[2:4] / oid
    obj.parent.mkdir(parents=True)
    obj.write_bytes(sample)
    pointer = (
        f"version https://git-lfs.github.com/spec/v1\noid sha256:{oid}\nsize {len(sample)}\n".encode()
    )
    (source / "models").mkdir()
    _commit(source, "models/a.step", pointer)
    _commit(source, "models/b.step", pointer)
    sub = source / "vendor"
    _commit(sub, "inc", b"v1")
    leaf = _commit(sub / "nested", "leaf", b"pinned")
    first = _child(sub, "nested", leaf)
    sha = _child(source, "vendor", first)
    (sub / "inc").write_text("not committed")
    (source / "untracked").write_text("private")
    (source / "hello.cpp").write_text("not in git")
    staging = tmp_path / "staging"
    staging.mkdir()
    run = tmp_path / uuid4().hex
    base = run / "base"
    mounts = repo.prepare(source, base, sha)
    assert len(mounts) == 4
    opts = PodInputs(claim="example-ro", staging=staging, aliases={"doc": "/work/.extra/doc"})
    project = Project(
        name="ex",
        repo=source,
        brief="test",
        pod_development=True,
        inputs=opts,
        resources={"doc": tmp_path / "models.txt"},
    )
    pack = run / "base.pack"
    repo.export_pack(base, sha, pack)
    proj = Projection(project, run, base, mounts)
    try:
        vols = proj.development(pack)
        assert all(v["readOnly"] and not v["pvc"]["createIfNotExists"] for v in vols)
        assert {v["mountPath"] for v in vols} == {
            "/refs/doc",
            "/work/.extra/doc",
            "/tmp/base.pack",
            "/work/vendor",
            "/work/models",
        }
        data = json.loads(proj.manifest(vols))
        assert data["modules"] == {"vendor": first, "vendor/nested": leaf}
        assert data["lfs"] == {"models/a.step": oid, "models/b.step": oid}
        assert (base / "models/a.step").read_bytes() == pointer
        snap = proj.root / "baseline"
        assert not (snap / ".git").exists() and not (snap / "untracked").exists()
        assert (snap / "hello.cpp").read_bytes() == b"int main(){}\n"
        assert (snap / "vendor/inc").read_bytes() == b"v1"
        assert (snap / "vendor/nested/leaf").read_bytes() == b"pinned"
        assert os.path.samefile(snap / "models/b.step", obj)
        work = run / "candidate"
        repo.branch(base, work)
        _commit(work, "hello.cpp", b"other")
        binding = proj.verification(work, "r1")[0]
        assert binding["mountPath"] == "/work" and binding["subPath"] == f"inputs/{run.name}/r1"
        assert (proj.root / "r1/hello.cpp").read_bytes() == b"other"
        assert (proj.root / "r1/models/a.step").read_bytes() == sample
        assert (proj.root / "r1/vendor/nested/leaf").read_bytes() == b"pinned"
        assert not (proj.root / "r1/.git").exists()
        assert (snap / "hello.cpp").read_bytes() == b"int main(){}\n"
    finally:
        proj.close()
    assert not proj.root.exists() and obj.read_bytes() == sample
    obj.write_bytes(b"tampered")
    with pytest.raises(RuntimeError, match="LFS"):
        repo.verify_inputs(base, mounts)


def test_commit_preserves_object_and_checks_parent_and_inputs(tmp_path):
    base = tmp_path / "base"
    sha = _commit(base, "a", b"a\n")
    pod = tmp_path / "pod"
    repo.branch(base, pod)
    new = _commit(pod, "a", b"b\n")
    repo.git(pod, "diff", "--check", sha, new)
    tree = repo.git(pod, "write-tree")
    raw = repo.git(pod, "cat-file", "commit", new, binary=True).decode()
    patch = repo.git(pod, "diff", "--binary", sha, new, binary=True)

    def receive(ident, body, protected=()):
        return repo.import_patch(
            base, sha, tmp_path / uuid4().hex, patch, tree, "unused", (ident, body), protected
        )

    assert receive(new, raw)["sha"] == new
    with pytest.raises(ValueError, match="父版本"):
        receive(new, raw.replace(sha, "0" * 40))
    with pytest.raises(ValueError, match="父版本"):
        receive(new, raw.replace("author ", f"parent {sha}\nauthor "))
    with pytest.raises(ValueError, match="摘要"):
        receive(new, raw + "altered")
    with pytest.raises(ValueError, match="只读依赖"):
        receive(new, raw, {"a"})


def test_pvc_identity_readonly_and_scope():
    claim = {"claimName": "inputs", "readOnly": True}
    expected = [dict(pvc=claim, subPath="refs/docs", mountPath="/refs/docs", readOnly=True)]
    item = {"name": "shared", "persistentVolumeClaim": claim}
    mount = dict(name="shared", subPath="refs/docs", mountPath="/refs/docs", readOnly=True)

    def validate(volume=item, actual=mount, worker="sandbox"):
        pods.verify_volumes(
            {"containers": [{"name": worker, "volumeMounts": [actual]}], "volumes": [volume]}, expected
        )

    validate()
    for path in (
        dict(subPath=""),
        dict(subPath="refs/other"),
        dict(mountPath="/work"),
        dict(readOnly=False),
    ):
        with pytest.raises(RuntimeError):
            validate(actual=mount | path)
    for patch in (dict(readOnly=False), dict(claimName="other")):
        with pytest.raises(RuntimeError):
            validate(volume=item | {"persistentVolumeClaim": claim | patch})
    with pytest.raises(RuntimeError):
        validate(worker="sidecar")
    with pytest.raises(RuntimeError):
        validate(volume={"hostPath": {"path": "/"}})


def test_named_check_suite_and_operator_boundaries(tmp_path):
    check = dict(image="fixed", command="true")
    with pytest.raises(ValueError):
        PodCheck(**check, files=["foo"])
    info = dict(claim="example-ro", staging=tmp_path)
    for dest in ("/", "/work/.git/config", "/work/../refs", "/usr/bin/bash"):
        with pytest.raises(ValueError):
            Project(
                name="ex",
                repo=tmp_path,
                brief="read",
                pod_development=True,
                resources={"x": tmp_path},
                inputs=info | dict(aliases={"x": dest}),
            )
    with pytest.raises(ValueError):
        Project(name="ex", repo=tmp_path, brief="test", pod_check=check)
    server = dict(domain="127.0.0.1:1", key_file=tmp_path / "key")
    lab = Settings(
        projects={
            "x": dict(
                name="ex",
                repo=tmp_path,
                brief="test",
                pod_development=True,
                inputs=info,
                pod_check=check | dict(suites={"fixture": "false"}),
            )
        },
        pool=server | dict(image="dev"),
        executor=dict(image="dev", kubectl="/bin/kubectl", kubeconfig="/config"),
    )
    spec = Launch(project="x", request_id=uuid4(), goal="goal", check_suite="fixture")
    spec.validate_limits(lab)
    with pytest.raises(ValueError):
        spec.model_copy(update={"check_suite": "other"}).validate_limits(lab)
    for path in ("/root/.ssh/key", "out/../../config", "foo/../bar", ""):
        with pytest.raises(ValueError):
            PodCheck(**check, baseline_library=path)
    with pytest.raises(ValueError):
        PodCheck(**check, run_uid=0)
