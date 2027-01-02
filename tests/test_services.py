"""Controlled tests and independent review use verified sandboxes, never the host."""

import asyncio
import hashlib
import json
import os
from contextlib import AsyncExitStack, asynccontextmanager, closing
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from kernel_lab import pods, repo, sandbox, timings, transfer, verification
from kernel_lab.config import PodCheck, Settings
from kernel_lab.inputs import Projection
from kernel_lab.sessions import payload_files


@pytest.fixture
def inputs(tmp_path):
    source = tmp_path / "project"
    source.mkdir()
    repo.git(source, "init", "-qb", "main")
    (source / "file").write_text("base")
    repo.git(source, "add", ".")
    repo.git(source, "commit", "-qm", "init")
    options = dict(image="test", kubectl="/bin/kubectl", kubeconfig="/config")
    s = Settings(
        executor=options,
        pool=dict(domain="127.0.0.1:1", key_file=tmp_path / "key", image="test"),
        projects={
            "x": dict(
                name="project",
                repo=source,
                brief="check",
                pod_development=True,
                inputs=dict(staging=tmp_path / "pvc", claim="claim"),
            )
        },
    )
    (tmp_path / "pvc").mkdir()
    with closing(Projection(s.projects["x"], tmp_path, source, {})) as pr:
        yield s, pr, pr.verification(source, "base")


@pytest.mark.parametrize("code", [0, 1, 124])
def test_release_and_cache_ownership(inputs, tmp_path, monkeypatch, code):
    settings, pr, volumes = inputs
    check = PodCheck(image="review", command="test", cpu=3, memory_mb=2048)
    log = []

    @asynccontextmanager
    async def allocate(s, seconds, mounts, *, role):
        assert role == "review" and s.pod_cpu == 3 and s.pod_memory_mb == 2048
        assert s.executor.image == "review" and s is not settings
        assert {v["mountPath"] for v in mounts} == {"/tests", "/work", "/base"}
        assert all(v["readOnly"] for v in mounts)
        try:
            log.append("start")
            yield SimpleNamespace(info=dict(pod="pod", uid="uid"))
        finally:
            log.append("release")

    async def execute(executor, pod, command, *args, **kw):
        if "os.ST_RDONLY" in command:
            log.append("guard")
            return {"exit": 0, "output": ""}
        log.append("test")
        assert "LAB_CANDIDATE=" in command
        if code == 124:
            raise TimeoutError
        return dict(exit=code, output="test output", timeout=False)

    monkeypatch.setattr(pods, "allocate", allocate)
    monkeypatch.setattr(verification, "execute", execute)

    async def run():
        result = await verification.run(settings, check, pr, volumes)
        assert result["executor"]["input_sha256"].keys() == {
            "/tests/mounts.json",
            "/tests/changes.json",
            "/tests/change.patch",
        }
        assert result["exit"] == code and result["timeout"] == (code == 124)
        assert "ccache_error" not in result
        assert log == ["start", "guard", "test", "release"]
        log.clear()
        async with AsyncExitStack() as stack:
            result = await verification.run(settings, check, pr, volumes, "d2", live=stack)
            assert result["exit"] == code
            assert ("release" in log) == bool(code)
            assert "export" not in log
        assert log[-1] == "release"

    asyncio.run(run())


def test_parallel_results_change_test_order_only_next_round(inputs, tmp_path):
    _, pr, volumes = inputs
    check = PodCheck(image="review", command="test", test_timings=True)
    project = pr.project.model_copy(update={"pod_check": check})
    folder = timings.scope(pr, check)

    def publish(seconds):
        timings.publish(folder, "suite", [dict(name="slow", seconds=seconds, status="passed")])

    def material(projection):
        path, _, hashes = verification.stage(projection, volumes, check, {}, b"patch", None, None)
        return hashes, list(json.loads((path / "costs.json").read_bytes()).values())

    publish(30)
    with closing(Projection(project, tmp_path / "one", pr.base, {})) as first:
        publish(40)
        initial, costs = material(first)
        assert costs == [30]
        publish(50)
        assert material(first) == (initial, costs)
    with closing(Projection(project, tmp_path / "two", pr.base, {})) as second:
        updated, costs = material(second)
        assert costs == [50] and updated["/tests/costs.json"] != initial["/tests/costs.json"]


def test_operator_verifier_receives_only_the_intended_diff_and_pins(inputs, tmp_path):
    _, pr, volumes = inputs
    verifier = tmp_path / "verify.py"
    verifier.write_text("print('project test')")
    check = PodCheck(image="test", command="python3 -I /tests/verify.py", verifier=verifier)
    pr.ref_hashes["guide"] = "a" * 64
    for changes in [None, {"test/with spaces.cpp": [[2, 4]]}]:
        tests, mounts, hashes = verification.stage(pr, volumes, check, changes, b"patch", None, None)
        assert json.loads((tests / "changes.json").read_bytes()) == (changes or {})
        assert (tests / "verify.py").read_bytes() == verifier.read_bytes()
        assert (tests / "change.patch").read_bytes() == b"patch"
        assert {
            "/refs/guide",
            "/tests/mounts.json",
            "/tests/verify.py",
            "/tests/changes.json",
            "/tests/change.patch",
        } == hashes.keys()
        guard = verification.validate({"pod": "p"}, mounts, check, hashes)
        assert "os.ST_RDONLY" in guard and "os.getuid() != 1000" in guard
        assert "/refs/guide" in guard and "with spaces" not in guard


def test_native_exit_and_transport_error(monkeypatch):
    def args(executor, pod, cmd):
        return ["bash", "-c", cmd]

    monkeypatch.setattr(verification, "exec_args", args)

    async def run():
        result = await verification.execute(
            None, "p", "echo 'command terminated with exit code 7' >&2; exit 7"
        )
        assert result["exit"] == 7
        with pytest.raises(RuntimeError, match="中断"):
            await verification.execute(None, "p", "echo 'disconnected' >&2; exit 1")

    asyncio.run(run())


def test_collect_only_text_counterexamples(tmp_path, monkeypatch):
    async def listing(*args):
        return "probe.cpp\nprobe.o\nprobe.c\nsecret.txt\n../probe.sh\n"

    async def read(executor, pod, path, limit):
        return {"/out/probe.cpp": b"int main(){}", "/out/probe.c": b"\0binary"}[path]

    monkeypatch.setattr(verification, "checked", listing)
    monkeypatch.setattr(verification, "read", read)
    asyncio.run(verification.collect(None, "pod", tmp_path))
    assert [p.name for p in tmp_path.iterdir()] == ["probe.cpp"]


def test_multiple_repros_survive_both_transfers(tmp_path, monkeypatch):
    from kernel_lab import feedback

    async def listing(*args):
        return "\n".join([f"probe{i}.py" for i in range(40)] + ["repro.sh", "repro-stl.sh", "repro.cpp"])

    async def read(executor, pod, path, limit):
        return path.encode()

    monkeypatch.setattr(verification, "checked", listing)
    monkeypatch.setattr(verification, "read", read)
    (tmp_path / "r1").mkdir()
    asyncio.run(verification.collect(None, "pod", tmp_path / "r1/out"))
    item, files = feedback.evidence(tmp_path, dict(id="r1", sha="candidate", commands=[]))
    assert len(files) == feedback.MAX_PROBES
    assert {"repro.sh", "repro-stl.sh", "repro.cpp", "probe0.py"} <= files.keys()
    assert feedback.attachments([(item, files)])["review1-repro.sh"] == b"/out/repro.sh"


@pytest.mark.parametrize("limit,capacity", [(5, 4096), (32, 85)])
def test_collect_keeps_cited_repro_with_source(tmp_path, monkeypatch, limit, capacity):
    from kernel_lab import feedback

    async def listing(*args):
        return "\n".join(
            [
                f"{kind}_{id_}.{ext}"
                for id_ in "abcz"
                for kind, ext in [("probe", "cpp"), ("repro", "sh")]
            ]
            + ["probe_a_base.txt", "../repro_outside.sh", "probe_a_base.txt"]
        )

    async def read(executor, pod, path, size):
        assert path.startswith("/out/") and ".." not in path
        return path.encode()

    monkeypatch.setattr(verification, "checked", listing)
    monkeypatch.setattr(verification, "read", read)
    monkeypatch.setattr(feedback, "MAX_PROBES", limit)
    monkeypatch.setattr(feedback, "PROBE_BYTES", capacity)
    folder = tmp_path / "r1/out"
    folder.parent.mkdir()
    asyncio.run(verification.collect(None, "pod", folder, "bash /out/repro_z.sh, ../repro_outside.sh"))
    item, files = feedback.evidence(tmp_path, dict(id="r1", sha="candidate", commands=[]))
    assert set(files) == {"repro_z.sh", "probe_z.cpp", "repro_a.sh", "probe_a.cpp", "probe_a_base.txt"}
    assert "review1-probe_z.cpp" in feedback.attachments([(item, files)])


@pytest.mark.skipif(not os.getenv("KERNEL_LAB_INTEGRATION"), reason="Needs OpenSandbox")
def test_live_checks(tmp_path):
    settings = Settings.load(Path(os.environ["KERNEL_LAB_INTEGRATION"]))
    project = settings.projects["vector"]
    files = payload_files(project.repo, ["length.hpp"])

    async def main():
        ids = []
        builds = await asyncio.gather(
            *(
                sandbox.remote(
                    settings.pool,
                    f"g++ -std=c++17 -x c++ -O{level} -c length.hpp -o h.o",
                    40,
                    ids.append,
                    files,
                )
                for level in [0, 2]
            )
        )
        assert len(set(ids)) == 2
        assert all(b["exit"] == 0 for b in builds)
        base = tmp_path / "source"
        mounts = repo.prepare(project.repo, base, repo.revision(project.repo))
        with closing(Projection(project, tmp_path / uuid4().hex, base, mounts)) as pr:
            volumes = pr.verification(base, "base")
            data = await verification.run(settings, project.pod_check, pr, volumes)
            assert data["exit"] == 1 and "inf" in data["output"] and data["executor"]["readonly"], data
            check = project.pod_check.model_copy(
                update={
                    "command": "cmp /out/d2.patch /tests/prior/d2.patch && cat /out/d2.patch > /out/probe.txt"
                }
            )
            async with AsyncExitStack() as stack:
                data = await verification.run(
                    settings, check, pr, volumes, live=stack, attachments={"d2.patch": b"receipt\n"}
                )
                assert data["exit"] == 0
                pod = data["executor"]["pod"]
                async with verification.reviewer(settings.executor, pod):
                    await verification.collect(settings.executor, pod, tmp_path)
                assert (tmp_path / "probe.txt").read_text() == "receipt\n"

    asyncio.run(main())


@pytest.mark.parametrize("candidate", [False, True])
def test_corrupt_library_is_never_shared(inputs, monkeypatch, candidate):
    s, pr, volumes = inputs
    check = PodCheck(image="test", command="build", baseline_library="lib.so")

    async def read(*args, **kwargs):
        return b"partial"

    @asynccontextmanager
    async def allocate(*args, **kwargs):
        yield SimpleNamespace(info=dict(pod="pod"), files=SimpleNamespace(read_bytes=read))

    async def execute(*args, **kwargs):
        return dict(exit=0, output="a" * 64)

    monkeypatch.setattr(pods, "allocate", allocate)
    monkeypatch.setattr(verification, "execute", execute)

    async def verify():
        async with AsyncExitStack() as stack:
            options = (
                dict(live=stack, team=verification.ReviewTeam(), revision="f" * 40) if candidate else {}
            )
            await verification.run(s, check, pr, volumes, **options)

    with pytest.raises(RuntimeError, match="传输校验"):
        asyncio.run(verify())
    assert not list(pr.root.glob("tests-*"))
    assert not list(pr.root.glob("lib-*"))


def test_interrupted_job_keeps_partial_progress_without_changing_verdict(inputs, tmp_path, monkeypatch):
    import hashlib

    settings, pr, volumes = inputs
    check = PodCheck(image="review", command="test", test_timings=True)
    destination = tmp_path / "cmd-1-tests"
    started = asyncio.Event()
    log = b"""    Start 12: long task
  1/3 Test #12: long task ....................   Passed    5.13 sec
    Start 13: unfinished
"""
    doc = b'<testsuite><testcase name="earlier" time="2" status="run"/></testsuite>'
    reports = {"/out/ctest-previous.xml": doc, "/out/ctest-running.log": log}
    reports["/out/ctest-previous.log"] = log

    async def read_bytes(path, **kw):
        return reports[path]

    @asynccontextmanager
    async def allocate(*args, **kwargs):
        yield SimpleNamespace(info=dict(pod="pod"), files=SimpleNamespace(read_bytes=read_bytes))
        assert destination.is_dir()

    async def execute(executor, pod, cmd, *args):
        if cmd.startswith("find /out"):
            manifest = "\n".join(hashlib.sha256(v).hexdigest() + "  " + k for k, v in reports.items())
            return dict(exit=0, output=manifest)
        if "os.ST_RDONLY" in cmd:
            return dict(exit=0, output="")
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(pods, "allocate", allocate)
    monkeypatch.setattr(verification, "execute", execute)

    async def run():
        task = asyncio.create_task(
            verification.run(settings, check, pr, volumes, report_dir=destination)
        )
        await asyncio.wait_for(started.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    progress = json.loads((destination / "partial.json").read_bytes())
    assert "exit" not in progress and "中断" in progress["timing_error"]
    assert [r["seconds"] for r in progress["test_timings"]] == [2, 5.13]
    assert progress["test_timings"][-1]["status"] == "partial"
    assert not (pr.inputs.staging / "timings").exists()
    assert (destination / "ctest-running.log").read_bytes() == log


def test_private_review_inputs_are_verified_after_copying(tmp_path):
    import hashlib
    import socket
    import subprocess

    (tmp_path / "out").mkdir()
    paths = {
        "/tests/base/lib.so": "base/lib.so",
        "/tests/artifacts/build/lib.so": "build/lib.so",
        "/tests/prior/review1-p2-probe.cpp": "review1-p2-probe.cpp",
        "/tests/results.json": None,
    }
    hashes = {}
    for path in paths:
        source = tmp_path / path.lstrip("/")
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(path)
        hashes[path] = hashlib.sha256(path.encode()).hexdigest()
    cmd = verification.validate(
        {"pod": socket.gethostname()}, [], SimpleNamespace(run_uid=os.getuid()), hashes
    )
    cmd = cmd.replace("/out", str(tmp_path / "out")).replace("/tests", str(tmp_path / "tests"))

    # Exercise the actual guard with isolated temporary paths in place of Pod mounts.
    def run():
        return subprocess.run(
            ["bash", "-ec", cmd],
            env={"HOME": str(tmp_path), "PATH": os.environ["PATH"]},
            capture_output=True,
        )

    result = run()
    assert result.returncode == 0, result.stderr
    for source, dest in paths.items():
        if dest:
            assert (tmp_path / "out" / dest).read_text() == source
    assert not (tmp_path / "out/results.json").exists()
    (tmp_path / "tests/artifacts/build/lib.so").write_text("corrupted")
    failed = run()
    assert failed.returncode != 0 and b"Input mismatch" in failed.stderr


def test_guard_timeout_preserves_failure_context(monkeypatch):
    async def timeout(executor, pod, command, seconds):
        assert seconds == 120
        raise TimeoutError

    info = {"pod": "review"}
    monkeypatch.setattr(verification, "execute", timeout)
    with pytest.raises(RuntimeError, match="校验只读输入超时"):
        asyncio.run(verification.prepare_inputs(None, info, [], SimpleNamespace(run_uid=1000), {}))
    assert not info.get("readonly")


def test_transfer_many_prior_attachments_in_one_read(inputs, tmp_path):
    import socket
    import subprocess
    import zipfile

    _, pr, volumes = inputs
    check = PodCheck(image="test", command="build", run_uid=os.getuid())
    files = {f"probe {i}.cpp": i.to_bytes(4) * 128 for i in range(1200)}
    folder, _, hashes = verification.stage(pr, volumes, check, {}, b"change", None, files)
    reverse = dict(reversed(files.items()))
    _, _, again = verification.stage(pr, volumes, check, {}, b"change", None, reverse)
    assert again == hashes
    with zipfile.ZipFile(folder / "prior.zip") as bundle:
        assert {x.date_time for x in bundle.infolist()} == {(1980, 1, 1, 0, 0, 0)}
    saved = hashes.copy()
    (tmp_path / "out").mkdir()
    # Emulate a Pod which can only open the one archive for the bulk transfer.
    (folder / "prior").rename(folder / "originals")
    assert (folder / "originals" / "probe 3.cpp").read_bytes() == files["probe 3.cpp"]

    def guard():
        cmd = verification.validate({"pod": socket.gethostname()}, [], check, hashes)
        assert len(cmd) < 5000
        cmd = cmd.replace("/out", str(tmp_path / "out")).replace("/tests", str(folder))
        return subprocess.run(
            ["bash", "-ec", cmd],
            env={"HOME": str(tmp_path), "PATH": os.environ["PATH"]},
            capture_output=True,
        )

    result = guard()
    assert result.returncode == 0, result.stderr
    assert hashes == saved
    assert {p.name: p.read_bytes() for p in (tmp_path / "out").iterdir()} == files
    hashes["/tests/prior/probe 0.cpp"] = "0" * 64
    assert b"Attachment mismatch" in guard().stderr
    hashes = saved
    (folder / "prior.zip").write_bytes(b"tampered")
    assert b"Input mismatch" in guard().stderr


@pytest.mark.parametrize("end", ["exit 0", "exec true"])
def test_each_required_check_has_a_real_exit_even_if_a_suite_exits(monkeypatch, end):
    import subprocess

    check = PodCheck(
        image="test",
        command="echo build; " + end,
        suites={"numbered": 'echo "lane=$LAB_CANDIDATE"; ' + end},
        lane_suites=["numbered"],
    )
    p = SimpleNamespace(pod_check=check, checks={"required": "echo regression; exit 17"})
    steps = verification.check_steps(p, "numbered")

    async def shell(executor, pod, cmd, seconds):
        result = await asyncio.to_thread(
            subprocess.run, ["bash", "-ec", cmd], capture_output=True, text=True, timeout=seconds
        )
        return dict(exit=result.returncode, output=result.stdout)

    monkeypatch.setattr(verification, "execute", shell)
    result = asyncio.run(
        verification.run_checks(None, None, check, steps, "d1", ["d1", "d4"], "full", None)
    )
    assert result["exit"] == 17 and "regression" in result["output"]
    assert [(s["name"], s["lane"], s["exit"]) for s in result["stages"]] == [
        ("main", "d1", 0),
        ("suite/numbered", "d1", 0),
        ("suite/numbered", "d4", 0),
        ("check/required", "d1", 17),
    ]
    assert result["output"].count("build") == 1
    assert "lane=d1" in result["output"] and "lane=d4" in result["output"]


@pytest.mark.parametrize(
    "fault",
    [
        "partial",
        "transport",
        "corrupt",
        "cancel",
        "SandboxConnectionException",
        "SandboxTimeoutException",
    ],
)
def test_candidate_export_retries_only_the_original_read(tmp_path, monkeypatch, fault):
    data = b"controlled library"
    digest = hashlib.sha256(data).hexdigest()
    reads, manifests = [], []

    async def checked(*args, **kwargs):
        manifests.append(args)
        return digest + "  -"

    async def read(path, **kw):
        reads.append(path)
        if fault == "corrupt":
            return b"replaced library"
        if fault == "cancel":
            raise asyncio.CancelledError
        if len(reads) == 1:
            if fault.startswith("Sandbox"):
                raise getattr(pytest.importorskip("opensandbox.exceptions.sandbox"), fault)("closed")
            if fault == "transport":
                raise transfer.Interrupted("remote stream closed")
            return data[:3]
        return data

    monkeypatch.setattr(verification, "checked", checked)
    box = SimpleNamespace(info=dict(pod="task"), files=SimpleNamespace(read_bytes=read))
    target = tmp_path / "artifact"
    pending = verification.export_library(box, None, "lib.so", target)
    if fault == "cancel":
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(pending)
        assert len(reads) == 1 and not target.exists()
    elif fault == "corrupt":
        with pytest.raises(RuntimeError, match="传输校验"):
            asyncio.run(pending)
        assert len(reads) == 3 and not target.exists()
    else:
        receipt = asyncio.run(pending)
        assert target.read_bytes() == data
        assert receipt == dict(sha256=digest, size=len(data))
        assert reads == ["/out/lib.so"] * 2
        assert box.info["transfer_retries"] == {"/out/lib.so": 1}
    assert len(manifests) == 1
