"""Full-review independence, evidence and cross-commit isolation."""

import asyncio
import hashlib
import json
import runpy
import xml.etree.ElementTree as ET
from contextlib import AsyncExitStack, ExitStack
from pathlib import Path
from types import SimpleNamespace

import pytest

from kernel_lab import feedback, repo, review_compiler, review_flow, review_probes, samples, verification
from kernel_lab.config import PodCheck

VERIFY = Path(__file__).parents[1] / "examples/zmproject/verify.py"
project = runpy.run_path(str(VERIFY))


def test_opt_in_requires_declared_verifier_and_library():
    with pytest.raises(ValueError):
        PodCheck(command="false", image="test", test_shards=2)
    with pytest.raises(ValueError):
        PodCheck(command="false", image="test", phased_review=True)
    check = PodCheck(
        command="false",
        image="test",
        verifier=VERIFY,
        phased_review=True,
        baseline_library="build/result",
        test_timings=True,
        test_shards=3,
    )
    assert check.test_shards == 3


def test_probe_inputs_require_original_inventory(tmp_path):
    script = tmp_path / "repro.sh"
    script.write_text("echo example")
    peer = dict(
        archive=feedback.archive_receipt(tmp_path, ""),
        scenarios=["one"],
        verdict="pass",
        answer="do not transplant",
    )
    files, inputs = review_probes.package(tmp_path, peer)
    assert files.keys() == {"repro.sh"} and inputs["entry"] == "repro.sh"
    assert not {"answer", "verdict"}.intersection(inputs)
    assert "bash /out/repro.sh" in review_probes.command(1, inputs)
    script.write_text("changed")
    assert review_probes.package(tmp_path, peer) is None
    script.unlink()
    script.symlink_to(VERIFY)
    assert review_probes.package(tmp_path, peer) is None


def test_probe_selection_keeps_replay_blind_to_history_and_other_series():
    current = dict(base="b", sha="new", started=11, source_lanes=["d1", "d2"])
    peer = dict(
        base="b",
        sha="other",
        state="completed",
        role="review",
        peers=[{}],
        integrated=True,
        ended=9,
        source_lanes=["d1", "d3"],
    )
    record = dict(base="b", agents=[peer], state="completed", ended=10, spec={"project": "demo"})
    replay = dict(record, replay=dict(run="original"), agents=[current], state="reviewing")
    records = dict(old=record, other=dict(record, replay=dict(run="another")), self=replay)
    assert not review_probes.previous(replay, records, current)
    records["prior"] = dict(record, replay=dict(run="original"))
    assert review_probes.previous(replay, records, current) == (records["prior"], peer)
    assert review_probes.previous(replay, records, dict(current, sha="other")) == (
        records["prior"],
        peer,
    )
    blind = dict(replay, replay=dict(run="original", blind=True))
    assert not review_probes.previous(blind, records, current)
    assert not review_probes.previous(replay, records, dict(current, source_lanes=["d4"]))
    assert review_probes.previous(record, records, current) == (record, peer)


@pytest.mark.parametrize("with_history", [False, True])
def test_replay_preserves_the_original_sample_order_only_for_old_scripts(
    tmp_path, monkeypatch, with_history
):
    root = tmp_path / "judge"
    root.mkdir()
    old = [{"path": "c"}, {"path": "b"}, {"path": "a"}] if with_history else []
    current = samples.encode([{"path": "a"}])
    (root / "samples.json").write_bytes(current)
    previous = tmp_path / "run/r0/p1/out"
    previous.mkdir(parents=True)
    (previous / "repro.sh").write_text("echo test")
    key = "/tests/samples.json"
    digest = hashlib.sha256(samples.encode(old)).hexdigest() if old else None
    peer = dict(
        index=1,
        state="completed",
        archive=feedback.archive_receipt(previous, ""),
        executor={"input_sha256": {key: digest} if old else {}},
    )
    record = dict(id="run")
    prior = dict(id="r0", sha="earlier", samples=old, peers=[peer], candidate_of="candidate1")
    row = dict(sha="new", candidate_of="candidate2")
    run = SimpleNamespace(data={}, lab=SimpleNamespace(root=tmp_path, records={}), source=tmp_path)
    monkeypatch.setattr(review_probes, "previous", lambda *args: (record, prior))
    monkeypatch.setattr(review_probes, "tree", lambda *args: {})
    peer["executor"]["input_sha256"][key] = "modified"
    assert not review_probes.stage(run, row, root)
    peer["executor"]["input_sha256"] = {key: digest} if old else {}
    assert review_probes.stage(run, row, root)[1]["entry"] == "repro.sh"
    team = verification.ReviewTeam()
    mounts = [dict(mountPath="/tests", subPath="run/judge")]
    current_hash = hashlib.sha256(current).hexdigest()
    team.prepare(None, None, mounts, root, "new", "base", {key: current_hash})
    with ExitStack() as live:
        child = review_flow.probe_team(team, live, row["probe_source"])
        assert child.volumes[0]["subPath"] == "run/judge-probes"
        assert child.hashes.get(key) == digest
        assert (child.root / "samples.json").exists() == with_history
        if old:
            assert (child.root / "samples.json").read_bytes() == samples.encode(old)
        assert (root / "samples.json").read_bytes() == current and team.hashes[key] == current_hash
    assert root.exists() and not child.root.exists()


def test_only_declared_plain_compilation_inputs_can_contribute(tmp_path):
    repo.git(tmp_path, "init", "-qb", "main")

    def commit():
        repo.git(tmp_path, "add", ".")
        repo.git(tmp_path, "commit", "-qm", "change")
        return repo.revision(tmp_path)

    path = tmp_path / "ordinary.c"
    path.write_text("first")
    start = commit()
    path.write_text("modified")
    safe = commit()
    allow = [r"[a-z]+\.c"]
    assert review_compiler.changes(tmp_path, start, safe, allow) == review_compiler.Additions((), ())
    assert review_compiler.changes(tmp_path, start, start, allow) is None
    assert list(review_probes.tree(tmp_path, safe)) == [b"ordinary.c"]
    path.chmod(0o755)
    assert review_compiler.changes(tmp_path, start, commit(), allow) is None
    path.unlink()
    path.symlink_to("anywhere")
    assert review_compiler.changes(tmp_path, start, commit(), allow) is None
    path.unlink()
    assert review_compiler.changes(tmp_path, start, commit(), allow) is None
    path.write_text("next")
    (tmp_path / "configure").write_text("hook")
    assert review_compiler.changes(tmp_path, start, commit(), allow) is None


def test_history_cost_balancing_and_dependencies():
    rows = [dict(name=str(n)) for n in range(12)]
    cost = {str(n): 12 - n for n in range(12)}
    parts = project["split_tests"](rows, cost, 3)
    assert len(parts) == 3 and sorted(n for group in parts for n in group) == sorted(cost)
    assert all(sum(cost[n] for n in group) == 26 for group in parts)
    for prop in ("DEPENDS", "FIXTURES_SETUP", "RESOURCE_LOCK", "RUN_SERIAL"):
        rows[2]["properties"] = [dict(name=prop)]
        assert not project["split_tests"](rows, cost, 3)


def test_partition_membership_status_and_checksum(tmp_path):
    merge = project["merge_partitions"]
    report = tmp_path / "all.xml"

    def xml(filename, name, result=""):
        path = tmp_path / filename
        path.write_text(
            f'<testsuite time="3"><testcase name="{name}" status="run">{result}</testcase></testsuite>'
        )
        return path, hashlib.sha256(path.read_bytes()).hexdigest()

    a = xml("a", "one")
    b = xml("b", "two", "<skipped/>")
    parts = [["one"], ["two"]]
    selection = {"one", "two"}
    assert merge(parts, [a, b], selection, report) == {"one"}
    assert ET.parse(report).getroot().get("skipped") == "1"
    for plan, files, cases in [
        (parts, [a, a], selection),
        ([["one"]] * 2, [a, a], selection),
        (parts, [a, b], selection | {"more"}),
        (parts, [a], selection),
        (parts, [a, xml("bad", "two", "<failure/>")], selection),
        (parts, [a, (b[0], "f" * 64)], selection),
    ]:
        with pytest.raises(ValueError):
            merge(plan, files, cases, report)


def test_no_nested_wait_for_shards():
    async def check():
        free, held = asyncio.Semaphore(1), asyncio.Semaphore(0)
        async with AsyncExitStack() as pool:
            assert not await review_flow.spare(pool, [free, held])
            assert not free.locked()
            assert await review_flow.spare(pool, [free])
            assert free.locked()
        assert not free.locked()

    asyncio.run(check())


def test_before_and_after_barriers(tmp_path):
    async def check():
        row = {"commands": [], "pipeline": {}}
        run = SimpleNamespace(
            slots=None, lab=SimpleNamespace(slots=None), save=lambda: None, draining=False, data={}
        )
        flow = review_flow.Flow(run, row)
        actor = dict(index=1, executor={})
        (tmp_path / "instruction.txt").write_text("plan now")
        observed = []

        async def deliver(info, hashes):
            observed.append(hashes)

        async def turn(text, *, final):
            actor["turn"] = len(observed)
            observed.append("final" if final else "work")
            return json.dumps({})

        flow.deliver = deliver
        flow.library_hashes = "library"
        flow.evidence = {"report": "fresh"}
        flow.result = {}
        task = asyncio.create_task(flow.judge(actor, tmp_path, turn))
        await asyncio.sleep(0)
        assert observed == ["work"]
        flow.built.set()
        await asyncio.sleep(0)
        assert observed == ["work", "library", "work"]
        flow.checked.set()
        await task
        assert observed[-2:] == [{"report": "fresh"}, "final"]

    asyncio.run(check())


def test_three_native_ctest_partitions_match_single_execution(tmp_path):
    directory = tmp_path / "suite"
    directory.mkdir()
    (directory / "CTestTestfile.cmake").write_text(
        "".join(f'add_test("case-{n}" "/usr/bin/true")\n' for n in range(12))
        + 'add_test("optional" "/usr/bin/false")\nset_tests_properties("optional" PROPERTIES SKIP_RETURN_CODE 1)\n'
    )
    rows = [dict(name=f"case-{n}") for n in range(12)] + [dict(name="optional")]
    cases = {r["name"]: None for r in rows}
    execute = project["execute_ctest"]
    expected = execute(
        directory, cases, set(cases), tmp_path / "complete.log", tmp_path / "complete.xml"
    )
    groups = project["split_tests"](rows, {}, 3)
    files = []
    for i, group in enumerate(groups):
        path = tmp_path / f"part-{i}.xml"
        execute(directory, cases, set(group), path.with_suffix(".log"), path)
        files.append((path, hashlib.sha256(path.read_bytes()).hexdigest()))
    passed = project["merge_partitions"](groups, files, set(cases), tmp_path / "merged.xml")
    assert passed == expected == set(cases) - {"optional"}


def test_failed_shard_must_match_its_own_xml():
    from kernel_lab import failure_control, phased

    xml = b'<testsuite><testcase name="bad" status="fail"><failure message="actual 2"/></testcase></testsuite>'
    for header in ("", "KL_PARTITION tests/math 1 1", "KL_PARTITION tests/math 2 5"):
        with pytest.raises(ValueError):
            phased.partition_failures(xml, header, 2)
    failures = phased.partition_failures(xml, "KL_PARTITION tests/math 2 1", 2)
    assert failures == [dict(suite="tests.math", name="bad", detail="actual 2")]
    result = dict(exit=101, stages=[dict(name="shard/2", exit=101)], failures=failures)
    assert failure_control.selection(result) == (("tests.math", "bad"),)


def test_header_addition_requires_a_new_dependency_graph_only_once(tmp_path):
    repo.git(tmp_path, "init", "-qb", "main")

    def commit():
        repo.git(tmp_path, "add", ".")
        repo.git(tmp_path, "commit", "-qm", "sources")
        return repo.revision(tmp_path)

    (tmp_path / "a.c").write_text("int main() {}")
    base = commit()
    rules = [r".+\.[ch]"]
    (tmp_path / "b.c").write_text("int other() {}")
    first = review_compiler.changes(tmp_path, base, commit(), rules, [".c"])
    assert first.paths == ("b.c",) and first.reusable({"added": []})
    (tmp_path / "stdio.h").write_text("/* shadows a system header */")
    second = review_compiler.changes(tmp_path, base, commit(), rules, [".c"])
    assert second.required == ("stdio.h",)
    assert not second.reusable({"added": first.paths})
    (tmp_path / "a.c").write_text("int main() {return 1;}")
    third = review_compiler.changes(tmp_path, base, commit(), rules, [".c"])
    assert third.reusable({"added": second.paths})
    assert not first.reusable({"added": third.paths})
    (tmp_path / "stdio.h").rename(tmp_path / "stdlib.h")
    fourth = review_compiler.changes(tmp_path, base, commit(), rules, [".c"])
    assert not fourth.reusable({"added": third.paths})
