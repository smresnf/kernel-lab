"""Independent compiler inputs, diagnostic controls and lead context."""

import asyncio
import hashlib
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from kernel_lab import (
    check_cache,
    failure_control,
    feedback,
    git_cache,
    local_inputs,
    oci,
    repo,
    review_compiler,
    task_pod,
    task_review,
    timings,
    verification,
    workspaces,
)
from kernel_lab.config import PodCheck

IMAGE = "tool@sha256:" + "1" * 64
BASE = "a" * 40
CASES = (("module", "nested [1]"),)


def config(tmp_path, **kwargs):
    verifier = tmp_path / "verify.py"
    verifier.write_text("# trusted")
    return PodCheck(
        command="python3 /tests/verify.py",
        image=IMAGE,
        verifier=verifier,
        test_timings=True,
        baseline_library="lib.so",
        phased_review=True,
        parallel_review=True,
        compiler_inputs=[r".+\.cpp"],
        compare_failures=True,
        **kwargs,
    )


def test_persistent_build_requires_matching_pinned_sources(tmp_path):
    check = config(tmp_path)
    volumes = SimpleNamespace(baseline=BASE, revision="candidate")
    projection = SimpleNamespace(revisions={"r1": "wrong", "baseline": BASE})
    assert review_compiler.eligible(projection, check, volumes, "r1") is None
    projection.revisions.update(r1="candidate", baseline="wrong")
    assert review_compiler.eligible(projection, check, volumes, "r1") is None


def test_failure_evidence_preserves_assertions_and_never_approves(tmp_path):
    xml = (
        b"""<testsuite><testcase name="nested [1]" status="fail" time="1"><failure/>
    <system-out>impl.cpp:14: FAILED:
    CHECK( actual == 21 )
    with expansion:
      23 == 21
    more text
    impl.cpp:22: FAILED:
    CHECK( count == 0 )
    with expansion:
      1 == 0
    """
        + b"log" * 20000
        + b"</system-out></testcase></testsuite>"
    )

    async def read(*args, **kwargs):
        return xml

    result = dict(exit=101, stages=[dict(name="main", exit=101)])
    manifest = hashlib.sha256(xml).hexdigest() + "  /out/ctest-module.xml"
    asyncio.run(timings.collect(SimpleNamespace(read_bytes=read), manifest, tmp_path, None, result))
    assert failure_control.selection(result) == CASES
    for invalid in (
        dict(exit=0),
        dict(timeout=True),
        dict(timing_error="bad"),
        dict(stages=[dict(name="suite/other")]),
    ):
        assert not failure_control.selection(result | invalid)
    result["failure_control"] = dict(
        cases=[dict(suite="module", name=CASES[0][1], status="failed", detail="old")]
    )
    summary = failure_control.summary(result)
    assert "23 == 21" in summary and "1 == 0" in summary and "基线同名用例也失败" in summary
    assert "old" in summary and result["exit"] == 101
    assert not list(tmp_path.glob("*.json"))


def receipt():
    return dict(
        exit=0,
        executor=dict(pod="control", readonly=True),
        output="KL_CONTROL_COMPLETE\n",
        test_timings=[dict(suite="module", name=CASES[0][1], status="passed")],
        report_sha256={"ctest-module.xml": hashlib.sha256(b"report").hexdigest()},
    )


@pytest.mark.parametrize(
    "error", ["wrong", "duplicate", "skip", "timeout", "exit", "partial", "write", "missing"]
)
def test_unconfirmed_diagnostic_cannot_be_used(error):
    result = receipt()
    row = result["test_timings"][0]
    if error == "wrong":
        row["name"] = "other"
    elif error == "duplicate":
        result["test_timings"].append(row)
    elif error == "skip":
        row["status"] = "skipped"
    elif error == "timeout":
        result["timeout"] = True
    elif error == "exit":
        result["exit"] = 2
    elif error == "partial":
        result["output"] = ""
    elif error == "write":
        result["executor"]["readonly"] = False
    elif error == "missing":
        result["report_sha256"] = {}
    with pytest.raises(ValueError):
        failure_control.statuses(result, CASES)


@pytest.mark.parametrize("reuse,pinned", [(False, True), (True, False), (True, True)])
def test_concurrent_controls_reuse_only_matching_verified_xml(tmp_path, reuse, pinned):
    projection = SimpleNamespace(revisions={"baseline": BASE}, results=check_cache.Results(tmp_path))
    volumes = oci.ImageInputs([], [], "layout", IMAGE if pinned else "latest", BASE)
    check = config(tmp_path, reuse_test_results=reuse)
    jobs = []

    async def run(name):
        directory = tmp_path / name
        result = {"exit": 101}

        async def execute():
            jobs.append(name)
            await asyncio.sleep(0)
            directory.mkdir()
            (directory / "ctest-module.xml").write_bytes(b"report")
            return receipt()

        await failure_control.compare(
            projection, check, volumes, result, CASES, dict(review=name), directory, execute
        )
        assert result["exit"] == 101
        return result["failure_control"]

    async def verify():
        first, second = await asyncio.gather(run("r1"), run("r2"))
        assert not first["reused"] and second["reused"] == (reuse and pinned)
        assert len(jobs) == (1 if reuse and pinned else 2)
        (tmp_path / "r1/ctest-module.xml").write_bytes(b"broken")
        assert not (await run("r3"))["reused"]
        assert not projection.results.entries

    asyncio.run(verify())


def test_lead_groups_only_explicit_redesigns_and_exact_baseline_controls():
    def pair(lane, base, source=None):
        dev = dict(
            id=lane,
            lane=lane,
            role="dev",
            state="completed",
            started=1,
            ended=6,
            candidate=dict(files=["a.cpp"]),
            usage=dict(input_tokens=10, cached_input_tokens=3),
        )
        if source:
            dev["redesigned_from"] = dict(task=source)
        control = dict(revision=base, cases=[dict(name="test", suite="suite", status="failed")])
        return [
            dev,
            dict(
                role="review",
                id="r" + lane[1:],
                state="completed",
                candidate_of=lane,
                lane=lane,
                started=7,
                ended=15,
                verdict="reject",
                commands=[dict(failure_control=control)],
            ),
        ]

    prior = dict(base="before", agents=pair("d1", "before") + pair("d2", "before"))
    current = dict(base="after", agents=pair("d3", "after", "d1") + pair("d4", "after", "d3"))
    history = feedback.repair_history([current, prior], "d4")
    assert history["attempts"] == 3 and history["noncached_tokens"] == 21
    assert [r["version"] for r in history["recent"]] == ["d1", "d3", "d4"]
    assert history["recent"][-1]["files"] == ["a.cpp"]
    info = feedback.decision_evidence([current, prior])
    assert [r["reviews"] for r in info["failed_cases"]] == [["r4", "r3"], ["r2", "r1"]]
    assert info["estimated_seconds"] == {}
    current["agents"].extend(
        [
            dict(role="integration", state="completed", started=1, ended=3),
            dict(role="review", integrated=True, state="completed", started=1, ended=11),
        ]
    )
    info = feedback.decision_evidence([current, prior])
    assert info["estimated_seconds"] == dict(verify=12, repair_to_verify=25)


def test_baseline_recheck_omits_candidate_inputs_and_preserves_rejection(tmp_path, monkeypatch):
    check = config(tmp_path)
    volume = oci.ImageInputs([], [], "layout", IMAGE, BASE)
    projection = SimpleNamespace(
        revisions={"baseline": BASE},
        base=tmp_path / "base",
        cache=None,
        results=check_cache.Results(tmp_path),
    )

    def verified(source, label):
        assert source == projection.base and label == "baseline"
        return volume

    projection.verification = verified
    seen = []

    async def replay(settings, check, projection, frozen, **kwargs):
        seen.append((frozen, kwargs))
        assert kwargs.keys() == {"revision", "ttl", "report_dir", "on_start", "control_cases"}
        raise TimeoutError("control failed")

    monkeypatch.setattr(verification, "run", replay)
    result = dict(exit=101, output="original")

    async def execute(stopped):
        await verification.compare_baseline(
            SimpleNamespace(executor=None),
            check,
            projection,
            result,
            CASES,
            tmp_path,
            dict(review="r1"),
            stopped=lambda: stopped,
        )

    asyncio.run(execute(False))
    assert (
        seen[0][0] is volume and seen[0][1]["revision"] == BASE and seen[0][1]["control_cases"] == CASES
    )
    assert result["failure_control"]["error"] == "control failed"
    assert result["exit"] == 101 and result["output"] == "original"
    asyncio.run(execute(True))
    assert len(seen) == 1 and "排空" in result["failure_control"]["error"]


@pytest.mark.parametrize("control_failed", [False, True])
def test_baseline_control_preserves_the_failed_candidate_before_idle_release(
    tmp_path, monkeypatch, control_failed
):
    owner = workspaces.Round(None, tmp_path)
    projection = SimpleNamespace(
        root=tmp_path,
        base=tmp_path,
        roots={},
        snapshot_roots={"baseline": {}},
        revisions={"baseline": BASE},
        sources={"baseline": tmp_path},
        verification=lambda *args: [],
        results=check_cache.Results(tmp_path),
    )
    sha = "b" * 40
    settings = SimpleNamespace(executor=None)
    task = task_pod.TaskPod(
        settings, projection, oci.ImageInputs([], [], "layout", IMAGE, BASE), owner.owner
    )
    task.root.mkdir()
    task.published.mkdir()
    task.identity = dict(pod="p", lifetime={})
    task.revision = sha
    task.dev_claim, task.build_claim = "private", "build"
    task.dev_prior = dict(pod="p", node="n", tree="candidate")
    task.build_prior = dict(pod="p", node="n", added=[], build=dict(claim="build", revision=sha))
    owner.tasks["d1"] = task
    result = dict(exit=101, executor=dict(revision=sha))
    task_review.publish(task, result)
    events = []

    @asynccontextmanager
    async def use(role):
        async def command(cmd, **kw):
            if role == "builder":
                assert task.revision == sha and kw["data"] == b"candidate index"
                events.append("save")
            elif "ls-files" in cmd:
                return b"candidate index"
            else:
                events.append("checkout")

        yield SimpleNamespace(command=command)

    async def replay(*args, **kwargs):
        assert task.revision == BASE and kwargs["revision"] == BASE
        events.append("control")
        if control_failed:
            raise TimeoutError("control failed")
        return receipt()

    monkeypatch.setattr(task, "use", use)
    monkeypatch.setattr(repo, "git", lambda *args: "c" * 40)
    monkeypatch.setattr(git_cache, "layout", lambda *args: ("layout", [], {}))
    monkeypatch.setattr(verification, "run", replay)
    monkeypatch.setattr(task_pod, "remove_group", AsyncMock())
    monkeypatch.setattr(local_inputs, "remove", AsyncMock())

    async def run():
        async with owner.review(None, dict(lane="d1", sha=sha, verdict="reject")):
            await verification.compare_baseline(
                settings, config(tmp_path), projection, result, CASES, tmp_path, {}, task=task
            )
        await owner.park("d1", sha)
        assert events == ["save", "checkout", "control"]
        assert result["exit"] == 101 and bool(result["failure_control"].get("error")) == control_failed
        assert owner.saved["build", "d1"][1]["build"]["revision"] == sha
        assert (tmp_path / "private-results/failure.json").is_file()
        assert not (tmp_path / "private-results/results.json").exists()
        assert not await task.preserve_build(BASE)

    asyncio.run(run())


def test_unseen_dependency_rechecks_includes_and_keeps_the_new_producer(tmp_path, monkeypatch):
    plan = review_compiler.Additions(("inc/new.h",), ("inc/new.h",))
    task = SimpleNamespace(
        identity={"pod": "same"}, build_claim="claim", build_prior=dict(added=[], pod="same")
    )
    seed = oci.BuildArtifact(IMAGE, BASE, "profile")
    volume = oci.ImageInputs([], [], "layout", IMAGE, "next", baseline=BASE, build=seed)
    check = config(tmp_path)
    commands = []

    @asynccontextmanager
    async def box(settings, ttl, volumes, task, role, workspace):
        assert volumes.build is None
        yield SimpleNamespace(info=dict(pod="same", workspace=dict(resumed=bool(workspace.prior))))

    async def execute(executor, pod, command, remaining):
        commands.append(command)
        return dict(exit=0, output="KL_COMPILER_READY\n")

    monkeypatch.setattr(verification, "review_box", box)
    monkeypatch.setattr(verification, "prepare_inputs", AsyncMock())
    monkeypatch.setattr(verification, "execute", execute)

    async def run():
        async with task_review.build(task, plan) as mount:
            assert mount.prior is None
            result, _ = await verification.build_only(
                SimpleNamespace(executor=None),
                check,
                volume,
                mount,
                ttl=1,
                hashes={},
                on_start=None,
                candidate="d1",
                scope="targeted",
                task=task,
                additions=plan,
            )
            assert result["executor"]["workspace"]["dependency_inputs"] == ["inc/new.h"]
            assert "export CCACHE_NODIRECT=1" in commands[0]
            mount.result = dict(added=list(plan.paths), pod="same", build=dict(revision="next"))
        async with task_review.build(task, plan) as next_mount:
            assert next_mount.prior["build"]["revision"] == "next"
            next_mount.result = next_mount.prior
        async with task_review.build(task, review_compiler.Additions((), ())) as removed:
            assert removed.prior is None

    asyncio.run(run())
