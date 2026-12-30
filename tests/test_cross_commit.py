"""Independent compiler inputs, diagnostic controls and lead context."""

import asyncio
import hashlib
from dataclasses import replace
from types import SimpleNamespace

import pytest

from kernel_lab import (
    check_cache,
    failure_control,
    feedback,
    oci,
    review_compiler,
    timings,
    verification,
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


def test_precompile_key_does_not_depend_on_lane_or_candidate(monkeypatch, tmp_path):
    check = config(tmp_path)
    projection = SimpleNamespace(
        revisions={"r1": "1", "r1v2": "2"},
        sources={"r1": "one", "r1v2": "two"},
        project=SimpleNamespace(repo=tmp_path),
        inputs=SimpleNamespace(staging=tmp_path),
    )
    build = oci.BuildArtifact(IMAGE, BASE, "profile")
    volume = oci.ImageInputs([], [], "layout", IMAGE, "1", baseline=BASE, build=build)
    monkeypatch.setattr(review_compiler, "compiler_only", lambda *args: True)
    key = review_compiler.cache_scope(projection, check, volume, "r1")
    assert key and key == review_compiler.cache_scope(
        projection, check, replace(volume, revision="2"), "r1v2"
    )
    for wrong in (
        replace(volume, reference="latest"),
        replace(volume, revision="2"),
        replace(volume, build=None),
        replace(volume, build=replace(build, revision="1")),
    ):
        assert review_compiler.cache_scope(projection, check, wrong, "r1") is None
    projection.revisions["baseline"] = BASE
    projection.build_profile = "operator-profile"
    clean = replace(volume, build=None)
    fresh = review_compiler.cache_scope(projection, check, clean, "r1")
    assert fresh and fresh != key
    assert fresh == review_compiler.cache_scope(projection, check, replace(clean, revision="2"), "r1v2")
    projection.build_profile = "changed"
    assert fresh != review_compiler.cache_scope(projection, check, clean, "r1")
    projection.build_profile = None
    assert review_compiler.cache_scope(projection, check, clean, "r1") is None
    check.verifier.write_text("# other recipe")
    assert review_compiler.cache_scope(projection, check, volume, "r1") != key
    monkeypatch.setattr(review_compiler, "compiler_only", lambda *args: False)
    assert review_compiler.cache_scope(projection, check, volume, "r1") is None
    projection.build_profile = "operator-profile"
    assert review_compiler.cache_scope(projection, check, clean, "r1") is None


@pytest.mark.parametrize("exit_code,marked", [(0, True), (0, False), (2, False)])
@pytest.mark.parametrize("preprocess", [False, True])
def test_compiler_seed_is_unlinked_before_candidate_execution(
    monkeypatch, tmp_path, exit_code, marked, preprocess
):
    info = {"pod": "builder"}
    directory = tmp_path / "archive"
    directory.mkdir()
    (directory / "entries.zip").write_bytes(b"prior")
    saved = []

    async def checks(*args, **kwargs):
        assert args[3][0][1].startswith("export KL_TEST_PHASE=compile\n")
        assert ("export CCACHE_NODIRECT=1\n" in args[3][0][1]) is preprocess
        assert args[6] == "targeted" and args[7] is None and not kwargs.get("compiler")
        assert (tmp_path / "compiler.zip").read_bytes() == b"prior"
        return dict(
            exit=exit_code, output="KL_COMPILER_READY" if marked else "", stages=[dict(exit=exit_code)]
        )

    async def save(*args):
        saved.append(args[1])
        return 2

    monkeypatch.setattr(verification, "run_checks", checks)
    monkeypatch.setattr(verification, "save_compiler_cache", save)
    op = verification.precompile(
        None,
        info,
        config(tmp_path),
        tmp_path,
        directory,
        "build",
        "d1",
        "targeted",
        33,
        preprocess=preprocess,
    )
    if exit_code or marked:
        assert asyncio.run(op)["exit"] == exit_code
    else:
        with pytest.raises(ValueError, match="编译"):
            asyncio.run(op)
    assert saved == (["builder"] if marked and not exit_code else [])
    assert not (tmp_path / "compiler.zip").exists()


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
