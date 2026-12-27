"""Local PVC materialization must preserve Git inputs and fail closed."""

import asyncio
import hashlib
import json
import os
import secrets
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from kernel_lab import local_inputs, pods, repo
from kernel_lab.config import POD_START_SECONDS, CacheRelease, PodInputs, Project, Settings
from kernel_lab.inputs import Projection
from kernel_lab.projects import Projects
from kernel_lab.runtime import Lab

DIGEST = "a" * 64
CACHE = "kl-cache-" + "b" * 32


def test_extraction_checks_digest_and_preserves_nested_mounts(tmp_path):
    root = tmp_path / "tree"
    (root / "sub").mkdir(parents=True)
    (root / "sub/file").write_bytes(b"separate volume")
    (root / "model").write_bytes(b"LFS")
    (root / "file").write_bytes(b"text")
    (root / "exec").write_bytes(b"binary")
    (root / "exec").chmod(0o755)
    (root / "link").symlink_to("file")
    target = tmp_path / "local"
    bundle = tmp_path / "payload.tar.gz"
    sha = local_inputs.archive(bundle, [("source", root)], {"source/sub", "source/model"})
    assert sha == hashlib.sha256(bundle.read_bytes()).hexdigest()
    script = local_inputs.EXTRACT.replace("'/target'", repr(str(target))).replace(
        "'/bundle'", repr(str(bundle))
    )

    def extract(expected):
        target.mkdir()
        return subprocess.run([sys.executable, "-I", "-c", script, expected], capture_output=True)

    assert extract(DIGEST).returncode
    assert not (target / DIGEST).exists()
    shutil.rmtree(target)
    run = extract(sha)
    assert not run.returncode, run.stderr
    extracted = target / sha / "source"
    assert (extracted / "link").is_symlink() and (extracted / "link").read_bytes() == b"text"
    assert (extracted / "exec").stat().st_mode & 0o111
    assert not (extracted / "file").stat().st_mode & 0o111
    assert (extracted / "model").read_bytes() == b""
    assert not list((extracted / "sub").iterdir())


def test_cache_is_scoped_to_inputs_and_candidate(tmp_path):
    root = tmp_path / "fixture"
    root.mkdir()
    repo.git(root, "init", "-q")
    (root / "file").write_text("base")
    (root / "assets").mkdir()
    (root / "assets/a").write_text("pointer")
    repo.git(root, "add", ".")
    repo.git(root, "commit", "-qm", "base")
    obj = tmp_path / DIGEST
    obj.write_bytes(b"immutable")
    config = tmp_path / "release.json"
    staging = tmp_path / "staging"
    staging.mkdir()
    project = Project(
        name="sample",
        repo=root,
        brief="sample",
        pod_development=True,
        resources={"models": tmp_path, "tool": tmp_path},
        inputs=PodInputs(claim="share", image="trusted", staging=staging),
    )

    def open_projection():
        return Projection(project, tmp_path / "run", root, {"assets/a": str(obj)})

    with closing(open_projection()) as proj:
        key = proj.dependency_key()
    release = CacheRelease(sha256=DIGEST, dependencies=key, resources=["tool"], claims={"worker": CACHE})
    config.write_text(release.model_dump_json())
    project.inputs.node_cache = config
    with closing(open_projection()) as proj:
        base = proj.verification(root, "baseline")
        snapshot_key = proj.source_key("baseline")
        assert proj.source_key(None) != snapshot_key
        mounts = local_inputs.mounts(proj, base, proj.roots, "src", "abc", "worker")
        assert {v["mountPath"]: v["pvc"]["claimName"] for v in mounts} == {
            "/work": "src",
            "/work/assets": CACHE,
            "/refs/models": "share",
            "/refs/tool": CACHE,
        }
        assert all(v["readOnly"] and not v["pvc"]["createIfNotExists"] for v in mounts)
        candidate = tmp_path / "candidate"
        repo.branch(root, candidate)
        (candidate / "assets/new").write_bytes(b"tracked")
        repo.git(candidate, "add", ".")
        repo.git(candidate, "commit", "-qm", "regression")
        current = proj.verification(candidate, "r1")
        assert proj.source_key("r1") != snapshot_key
        roots = proj.snapshot_roots["r1"]
        assert roots == [Path("assets/a")]
        updated = local_inputs.mounts(proj, current, roots, "candidate", "def", "worker")
        assert updated[-1]["mountPath"] == "/work/assets/a"
        dest = tmp_path / "candidate.tar.gz"
        local_inputs.archive(dest, [("source", proj.root / "r1")], {"source/assets/a"})
        with tarfile.open(dest) as tar:
            assert tar.extractfile("source/assets/new").read() == b"tracked"
            assert tar.getmember("source/assets/a").size == 0
    (root / "file").touch()
    with closing(open_projection()) as proj:
        assert proj.source_key("baseline") == snapshot_key
        proj.cache.sha256 = "b" * 64
        assert proj.source_key("baseline") != snapshot_key
        proj.cache.sha256 = DIGEST
        proj.inputs.aliases["tool"] = "/work/tool"
        assert proj.source_key("baseline") != snapshot_key
    for bad in (dict(dependencies="0" * 64), dict(resources=["other"])):
        config.write_text(json.dumps(release.model_dump() | bad))
        with pytest.raises(ValueError):
            open_projection()


def test_reference_archive_excludes_host_git_but_keeps_private_submodule_git(tmp_path):
    (tmp_path / "tree/.git").mkdir(parents=True)
    (tmp_path / "tree/.git/config").touch()
    (tmp_path / "tree/file").touch()
    bundle = tmp_path / "resources.tar.gz"
    local_inputs.archive(bundle, [(p, tmp_path / "tree") for p in ("refs/sdk", "deps/lib")])
    with tarfile.open(bundle) as tar:
        assert "refs/sdk/file" in tar.getnames()
        assert "refs/sdk/.git/config" not in tar.getnames()
        assert "deps/lib/.git/config" in tar.getnames()


def published(key, node="worker", name="kl-source-" + "9" * 32):
    tags = {local_inputs.SNAPSHOT: key, local_inputs.SHA: DIGEST}
    owner = dict(kind="Job", name=name, uid="job-uid")
    job = dict(
        kind="Job",
        metadata=dict(name=name, uid=owner["uid"], annotations=tags),
        spec=dict(ttlSecondsAfterFinished=86400),
        status=dict(succeeded=1, completionTime=datetime.now(UTC).isoformat()),
    )
    pvc = dict(
        kind="PersistentVolumeClaim",
        metadata=dict(
            name=name, annotations=tags | {local_inputs.PLACED: node}, ownerReferences=[owner]
        ),
        status=dict(phase="Bound"),
        spec=dict(storageClassName="local-path"),
    )
    return job, pvc


def test_source_publication_requires_live_successful_owner_and_matching_volume():
    now = time.time()
    key = "f" * 64
    job, pvc = published(key)
    assert local_inputs.replicas([pvc, job], key, now) == {"worker": (pvc["metadata"]["name"], DIGEST)}
    assert not local_inputs.replicas([pvc], key, now)
    cutoff = (
        datetime.fromisoformat(job["status"]["completionTime"]).timestamp() + 86400 - POD_START_SECONDS
    )
    assert local_inputs.replicas([job, pvc], key, cutoff - 1)
    assert not local_inputs.replicas([job, pvc], key, cutoff)
    for bad in ({}, {"failed": 1}, job["status"] | {"failed": 1}):
        assert not local_inputs.replicas([job | {"status": bad}, pvc], key, now)
    for item in (job, pvc):
        item["metadata"]["deletionTimestamp"] = "deleting"
        assert not local_inputs.replicas([job, pvc], key, now)
        del item["metadata"]["deletionTimestamp"]
    for invalid in (
        dict(ownerReferences=[]),
        dict(annotations=pvc["metadata"]["annotations"] | {local_inputs.SHA: "b" * 64}),
        dict(annotations=pvc["metadata"]["annotations"] | {local_inputs.SNAPSHOT: "c" * 64}),
    ):
        with pytest.raises(RuntimeError, match="源码缓存"):
            local_inputs.replicas([job, pvc | {"metadata": pvc["metadata"] | invalid}], key, now)


def test_warm_snapshot_skips_archive_and_never_binds_to_offline_worker(tmp_path, monkeypatch):
    root = tmp_path / "source"
    root.mkdir()
    repo.git(root, "init", "-q")
    repo.git(root, "commit", "--allow-empty", "-qm", "base")
    cache = tmp_path / "release"
    inputs = PodInputs(image="trusted", staging=tmp_path, claim="share")
    project = Project(name="x", brief="x", repo=root, pod_development=True, inputs=inputs)
    with closing(Projection(project, tmp_path / "first", root, {})) as projection:
        release = CacheRelease(
            sha256=DIGEST,
            dependencies=projection.dependency_key(),
            resources=[],
            claims={"offline": CACHE, "worker": "kl-cache-" + "c" * 32},
        )
    cache.write_text(release.model_dump_json())
    inputs.node_cache = cache

    def unexpected_pack(*args):
        pytest.fail("cache hit called archive")

    monkeypatch.setattr(local_inputs, "archive", unexpected_pack)
    with closing(Projection(project, tmp_path / "next", root, {})) as projection:
        volumes = projection.verification(root, "baseline")
        key = projection.source_key("baseline")

        async def api(executor, verb, resource, *args):
            assert verb == "get"
            if resource == "jobs,pvc":
                assert local_inputs.SNAPSHOT + "=" + key[:40] in args
                return {"items": [*published(key), *published(key, "offline", "kl-source-" + "2" * 32)]}
            if resource == "nodes":
                return {
                    "items": [
                        dict(
                            metadata=dict(name=node),
                            spec={},
                            status=dict(conditions=[dict(type="Ready", status=str(node == "worker"))]),
                        )
                        for node in release.claims
                    ]
                }
            assert resource == "pvc" and args[0] == release.claims["worker"]
            return published(key)[1]

        monkeypatch.setattr(local_inputs, "kubectl", api)

        async def use():
            receipt = {}
            async with local_inputs.localize(None, projection, volumes, receipt=receipt) as result:
                info = receipt["local_inputs"]
                assert info["cache_hit"] and info["bytes"] == 0 and info["node"] == "worker"
                assert result[0]["pvc"]["claimName"] == info["source_claim"]
                assert result[0]["readOnly"] and result[0]["subPath"] == DIGEST + "/source"
            assert not projection.active_nodes.total()
            with pytest.raises(RuntimeError, match="就绪"):
                async with local_inputs.localize(None, projection, volumes, node="offline"):
                    pytest.fail("offline worker accepted")

        asyncio.run(use())


def test_concurrent_reader_reuses_first_publication_instead_of_repeating_upload():
    nodes = ["worker", "worker-b", "worker-c"]
    jobs = []
    for i, node in enumerate(nodes):
        job, claim = published(DIGEST, node, "kl-source-" + str(i) * 32)
        if i:
            job["status"] = {"active": 1}
        jobs.extend((job, claim))
    ready = local_inputs.replicas(jobs, DIGEST, time.time())
    load = dict.fromkeys(nodes, 0)
    load["worker"] = 1
    assert local_inputs.reuse_candidates(nodes, jobs, ready, load) == ["worker"]
    assert local_inputs.reuse_candidates(nodes, jobs[:-2], ready, load) == ["worker-c"]


def test_concurrent_checkout_uses_warm_copy_during_last_cold_upload():
    nodes = ["a", "b", "c"]
    load = {"a": 2, "b": 1, "c": 0}
    ready = {"a": ("a-pvc", DIGEST), "b": ("b-pvc", DIGEST)}
    assert local_inputs.reuse_candidates(nodes, [], ready, load) == ["c"]
    assert local_inputs.reuse_candidates(nodes, [], ready, load, uploading=1) == ["b"]
    del ready["b"]
    assert local_inputs.reuse_candidates(nodes, [], ready, load, uploading=1) == ["c"]


def test_local_job_has_no_host_or_credentials():
    claim, job = local_inputs.manifests(
        "unit",
        "trusted",
        "share",
        "inputs/run/archive",
        DIGEST,
        ["worker-a", "worker-b"],
        persistent=False,
    )
    spec = job["spec"]["template"]["spec"]
    assert claim["spec"]["storageClassName"] == "local-path"
    assert not spec["automountServiceAccountToken"] and "nodeName" not in spec
    assert spec["securityContext"]["runAsNonRoot"] and not job["spec"]["backoffLimit"]
    assert all("hostPath" not in volume for volume in spec["volumes"])
    assert spec["volumes"][0]["persistentVolumeClaim"]["readOnly"]
    container = spec["containers"][0]
    assert not container["securityContext"]["allowPrivilegeEscalation"]
    assert container["volumeMounts"][0]["subPath"] == "inputs/run/archive"
    assert container["command"][-1] == DIGEST


def test_temporary_review_volume_has_only_one_writer_and_no_source_share():
    claim, job = local_inputs.manifests("unit", "trusted", None, None, DIGEST, (), persistent=False)
    spec = job["spec"]["template"]["spec"]
    assert claim["spec"]["storageClassName"] == "local-path"
    assert spec["priorityClassName"] == "kernel-lab-review"
    assert "nodeAffinity" not in spec["affinity"] and "nodeName" not in spec
    assert not spec["automountServiceAccountToken"]
    assert spec["volumes"] == [dict(name="local", persistentVolumeClaim=dict(claimName="unit"))]
    (writer,) = spec["containers"]
    assert writer["stdin"] and writer["stdinOnce"] and writer["command"][-2:] == [DIGEST, "--stdin"]
    assert writer["volumeMounts"] == [dict(name="local", mountPath="/target")]


@pytest.mark.parametrize("failure", ["failed", "mismatch", "cancel", "normal"])
def test_stage_always_releases_temporary_claim(tmp_path, monkeypatch, failure):
    deleted = []

    async def api(executor, *args, body=None):
        if args[0] == "create":
            return {"metadata": {"uid": "123"}}
        if args[:2] == ("get", "job"):
            return {"status": {"failed" if failure == "failed" else "succeeded": 1}}
        if args[:2] == ("get", "pvc"):
            return {
                "status": {"phase": "Bound"},
                "metadata": {
                    "annotations": {
                        "volume.kubernetes.io/selected-node": "wrong"
                        if failure == "mismatch"
                        else "worker"
                    }
                },
            }
        if args[0] == "delete":
            deleted.append(args[1])

    monkeypatch.setattr(local_inputs, "kubectl", api)

    async def use():
        inputs = SimpleNamespace(image="trusted", staging=tmp_path, claim="share")
        async with local_inputs.stage(None, inputs, tmp_path / "run/archive", DIGEST, ["worker"]) as (
            _,
            node,
        ):
            assert node == "worker"
            if failure == "cancel":
                raise asyncio.CancelledError()

    if failure == "normal":
        asyncio.run(use())
    else:
        with pytest.raises(asyncio.CancelledError if failure == "cancel" else RuntimeError):
            asyncio.run(use())
    assert deleted == ["job", "pvc"]


@pytest.mark.skipif(not os.getenv("KERNEL_LAB_LOCAL_INPUTS"), reason="Needs provisioned K3s workers")
def test_concurrent_project_checkouts():
    settings = Settings.load(Path(os.environ["KERNEL_LAB_LOCAL_INPUTS"]))
    if history := os.getenv("KERNEL_LAB_RUNS"):
        # Use the same saved mount selection as the published admission policy.
        settings = Projects(settings, Path(history)).settings
    project = settings.source(os.environ["KERNEL_LAB_PROJECT"])
    settings = settings.development_settings(project)
    sha = repo.revision(project.repo)
    required = set(os.environ["KERNEL_LAB_REQUIRED_NODES"].split(","))
    count = int(os.getenv("KERNEL_LAB_CHECKOUTS", str(len(required))))
    assert 2 <= len(required) <= count <= min(settings.pool.capacity, settings.max_slots)
    with tempfile.TemporaryDirectory(dir=project.inputs.staging.parent) as temp:
        directory = Path(temp)
        base = directory / "base"
        mounts = repo.prepare(project.repo, base, sha)
        repo.verify_inputs(base, mounts)
        pack = directory / "base.pack"
        with closing(Projection(project, directory, base, mounts)) as projection:
            assert projection.cache
            if not projection.git_cache:
                repo.export_pack(base, sha, pack)
            attachments = projection.development(pack)

            async def main():
                lab = Lab(settings, directory / "runs")
                barrier = asyncio.Barrier(count)

                async def inspect_checkout():
                    receipt = {}
                    async with (
                        lab.pool,
                        lab.slots,
                        local_inputs.localize(
                            settings.executor, projection, attachments, receipt=receipt
                        ) as volumes,
                        pods.allocate(settings, 300, volumes) as box,
                    ):
                        info = box.info
                        if projection.git_cache:
                            assert volumes.node is None and volumes.revision == sha
                            assert "kl-node" not in volumes.labels()
                        else:
                            assert info["node"] == receipt["local_inputs"]["node"]
                        await pods.prepare(
                            box, info, sha, pack, secrets.token_hex(32), projection, volumes
                        )
                        quota, period, memory = (
                            await pods.run(box, "cat /sys/fs/cgroup/cpu.max /sys/fs/cgroup/memory.max")
                        ).split()
                        assert int(quota) == settings.pod_cpu * int(period)
                        assert int(memory) == settings.pod_memory_mb * 1024**2
                        print(
                            "Checkout",
                            info["node"],
                            info["uid"],
                            info["inputs"],
                            receipt,
                            "cgroup",
                            quota,
                            period,
                            memory,
                            flush=True,
                        )
                        await asyncio.wait_for(barrier.wait(), 150)
                        if count == settings.pool.capacity:
                            assert lab.pool.locked()
                        assert await pods.run(box, "git status --porcelain") == ""
                        assert (await pods.collect(box, info, sha))[0] == b""
                        return info, receipt["local_inputs"]

                async with asyncio.TaskGroup() as tasks:
                    checks = [tasks.create_task(inspect_checkout()) for _ in range(count)]
                results, inputs = zip(*(test.result() for test in checks), strict=True)
                assert {record["node"] for record in results} == required
                assert len({record["uid"] for record in results}) == count
                assert all(record["inputs"]["readonly"] for record in results)
                assert len({r["source_key"] for r in inputs}) == 1
                if projection.git_cache:
                    assert len({r["image"] for r in inputs}) == 1
                    assert sum(not r["cache_hit"] for r in inputs) <= 1
                    assert {r["tree"] for r in results} == {repo.git(base, "rev-parse", "HEAD^{tree}")}
                else:
                    assert len({r["source_claim"] for r in inputs}) == len(required)
                    assert sum(not r["cache_hit"] for r in inputs) <= len(required)

            asyncio.run(main())


def test_stage_cancel_after_api_accepts_create_is_scoped(tmp_path, monkeypatch):
    created = asyncio.Event()
    actions = []

    async def api(executor, *args, body=None):
        if args[0] == "create":
            assert body["kind"] == "Job" and body["spec"]["suspend"]
            actions.append(body["metadata"]["labels"][local_inputs.STAGING])
            created.set()
            await asyncio.Event().wait()
        else:
            assert args[:1] == ("delete",) and args[2] == "-l"
            assert args[3] == f"{local_inputs.STAGING}={actions[0]}"
            assert "--ignore-not-found" in args
            actions.append(args[1])

    monkeypatch.setattr(local_inputs, "kubectl", api)

    async def use():
        inputs = SimpleNamespace(image="trusted", staging=tmp_path, claim="share")
        async with local_inputs.stage(None, inputs, tmp_path / "run/archive", DIGEST, ["worker"]):
            pytest.fail("cancelled during create")

    async def run():
        task = asyncio.create_task(use())
        async with asyncio.timeout(3):
            await created.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(run())
    assert actions[1:] == ["job", "pvc"]


def test_reap_only_expired_owned_suspended_jobs(monkeypatch):
    key = "a" * 32

    def job(owner=key, suspended=True, name=None, when="2000-01-01T00:00:00Z"):
        return dict(
            spec=dict(suspend=suspended),
            metadata=dict(
                name=name or "kl-source-" + owner,
                labels={local_inputs.STAGING: owner},
                creationTimestamp=when,
            ),
        )

    removed = []

    async def api(executor, *args):
        if args[0] == "get":
            assert local_inputs.STAGING in args
            return dict(
                items=[
                    job(),
                    job(suspended=False),
                    job(owner="bad"),
                    job(name="different"),
                    job(when="2099-01-01T00:00:00Z"),
                ]
            )
        removed.append(args[:4])

    monkeypatch.setattr(local_inputs, "kubectl", api)
    asyncio.run(local_inputs.reap_suspended(None))
    assert removed == [("delete", "job,pvc", "-l", local_inputs.STAGING + "=" + key)]
