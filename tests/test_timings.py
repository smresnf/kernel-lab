"""The timing archive is evidence, never a way to approve tests or select a subset."""

import asyncio
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from kernel_lab import timings, verification

CTEST = b"""<testsuite>
  <testcase name="valid case" time="12.5" status="run"/>
  <testcase name="not applicable" time="1" status="notrun"><skipped/></testcase>
</testsuite>"""
CATCH = b"""<Catch2TestRun><TestCase name="case with sections">
  <Section><OverallResults durationInSeconds="0.4"/></Section>
  <OverallResult success="true" durationInSeconds="0.9"/>
</TestCase></Catch2TestRun>"""


def test_paired_failures_do_not_contaminate_timings_or_match_ambiguous_cases(tmp_path):
    old = CATCH.replace(b"case with sections", b"valid case").replace(b"true", b"false")
    report = "comparison-" + hashlib.sha256(old).hexdigest() + ".xml"
    reports = {report: old, "ctest-module.xml": CTEST}

    async def read(path, *, range_header):
        return reports[Path(path).name]

    def collect():
        manifest = "\n".join(hashlib.sha256(b).hexdigest() + "  /out/" + n for n, b in reports.items())
        result = dict(exit=0)
        asyncio.run(timings.collect(SimpleNamespace(read_bytes=read), manifest, tmp_path, None, result))
        return result

    result = collect()
    assert result["comparisons"] == [
        dict(name="valid case", baseline="failed", candidate="passed", suite="module", report=report)
    ]
    assert (tmp_path / report).read_bytes() == old
    assert [t["status"] for t in result["test_timings"]] == ["passed", "skipped"]
    reports["ctest-second.xml"] = CTEST
    assert collect()["comparisons"] == []
    reports[report] = CATCH
    with pytest.raises(ValueError, match="摘要"):
        collect()


@pytest.mark.parametrize("damage", [None, "results.json", "xml"])
def test_full_review_gets_exact_targeted_bytes_and_xml(tmp_path, damage):
    prior = tmp_path / "r1/cmd-2-tests"
    prior.mkdir(parents=True)
    report = "comparison-" + hashlib.sha256(CATCH).hexdigest() + ".xml"
    (prior / report).write_bytes(CATCH if damage != "xml" else CTEST)
    raw = b'{"scope":"targeted"}'
    (prior / "results.json").write_bytes(raw if damage != "results.json" else b"{}")
    coverage = dict(
        review="r1",
        command=2,
        results_sha256=hashlib.sha256(raw).hexdigest(),
        comparisons=[dict(report=report)],
    )
    team = verification.ReviewTeam()
    team.root = tmp_path / "full"
    team.root.mkdir()
    team.hashes = {"/tests/results.json": "b" * 64}
    if damage:
        with pytest.raises(ValueError, match="摘要"):
            team.add_coverage(coverage, tmp_path)
        assert not (team.root / "coverage.json").exists()
        return
    team.add_coverage(coverage, tmp_path)
    assert (team.root / report).read_bytes() == CATCH
    assert (team.root / "targeted-results.json").read_bytes() == raw
    for key in ("targeted-results.json", report, "coverage.json"):
        assert hashlib.sha256((team.root / key).read_bytes()).hexdigest() == team.hashes["/tests/" + key]


def test_archive_both_engines_and_exclude_skips(tmp_path):
    destination = tmp_path / "cmd-3-tests"
    folder = tmp_path / "costs"
    reports = {"ctest-module.xml": CTEST, "catch-unit.xml": CATCH}
    manifest = "\n".join(hashlib.sha256(b).hexdigest() + "  /out/" + n for n, b in reports.items())

    async def read(path, *, range_header):
        assert range_header.startswith("bytes=0-")
        return reports[Path(path).name]

    result = dict(exit=0)
    asyncio.run(timings.collect(SimpleNamespace(read_bytes=read), manifest, destination, folder, result))
    assert reports == {p.name: p.read_bytes() for p in destination.iterdir()}
    assert [(x["seconds"], x["status"]) for x in result["test_timings"]] == [
        (12.5, "passed"),
        (1, "skipped"),
        (0.9, "passed"),
    ]
    key = hashlib.sha256(b"module\nvalid case").hexdigest()
    assert timings.history(folder) == {key: 12.5}
    assert "valid case" not in (folder / "module.json").read_text()
    # A partial module has evidence of its own, but cannot replace full-suite costs.
    short = CTEST.replace(b"valid case", b"new regression")
    reports["ctest-module.xml"] = short
    result = dict(exit=0)
    asyncio.run(
        timings.collect(
            SimpleNamespace(read_bytes=read),
            hashlib.sha256(short).hexdigest() + "  /out/ctest-module.xml",
            tmp_path / "targeted",
            None,
            result,
        )
    )
    assert result["test_timings"][0]["name"] == "new regression"
    assert timings.history(folder) == {key: 12.5}
    failed = CTEST.replace(b"/>", b"><failure/></testcase>", 1)
    reports["ctest-module.xml"] = failed
    result = dict(exit=101)
    asyncio.run(
        timings.collect(
            SimpleNamespace(read_bytes=read),
            hashlib.sha256(failed).hexdigest() + "  /out/ctest-module.xml",
            tmp_path / "cmd-4-tests",
            folder,
            result,
        )
    )
    assert result["test_timings"][0]["status"] == "failed"
    assert result["exit"] == 101 and timings.history(folder) == {key: 12.5}


def test_history_ignores_invalid_inputs_and_isolated_by_project_and_image(tmp_path):
    pr = SimpleNamespace(
        inputs=SimpleNamespace(staging=tmp_path), project=SimpleNamespace(repo=tmp_path)
    )
    opts = SimpleNamespace(image="a", cpu=4, command="check")
    folder = timings.scope(pr, opts)
    opts.image = "b"
    assert folder != timings.scope(pr, opts)
    opts.image = "a"
    pr.project.repo = tmp_path / "other"
    assert folder != timings.scope(pr, opts)
    folder.mkdir(parents=True)
    (folder / "a.json").write_text("{")
    (folder / "b.json").write_text(
        json.dumps(
            dict(
                [
                    ("0" * 64, 0),
                    ("1" * 64, float("nan")),
                    ("2" * 64, "bad"),
                    ("3" * 64, False),
                    ("name", 2),
                ]
            )
        )
    )
    assert not timings.history(folder)


def test_archive_rejects_bad_transfer_and_untrusted_paths(tmp_path):
    async def read(path, *, range_header):
        assert path == "/out/ctest-safe.xml"
        return CTEST[:-2]

    result = dict(exit=0)
    manifest = "\n".join(
        "a" * 64 + "  /out/" + s
        for s in ("../ctest-evil.xml", "nested/ctest-evil.xml", "ctest-safe.xml")
    )
    with pytest.raises(ValueError, match="传输"):
        asyncio.run(
            timings.collect(SimpleNamespace(read_bytes=read), manifest, tmp_path, tmp_path, result)
        )
    assert not list(tmp_path.iterdir())
    for xml in (
        b"<!DOCTYPE t><testsuite/>",
        b'<testsuite><testcase name="bad" time="inf"/></testsuite>',
    ):
        with pytest.raises(ValueError):
            list(timings.cases(xml, "ctest", "suite"))


def test_retry_only_the_interrupted_report_not_the_completed_suite(tmp_path):
    expected = {"/out/ctest-unit.xml": CTEST, "/out/catch-regression.xml": CATCH}
    manifest = "\n".join(hashlib.sha256(b).hexdigest() + "  " + n for n, b in expected.items())
    reads = []

    async def read(path, *, range_header):
        reads.append(path)
        if len(reads) == 2:
            raise ConnectionResetError("connection closed")
        return expected[path]

    result = dict(exit=0)
    asyncio.run(timings.collect(SimpleNamespace(read_bytes=read), manifest, tmp_path, None, result))
    assert reads == [*expected, "/out/catch-regression.xml"]
    assert result["transfer_retries"] == {"/out/catch-regression.xml": 1}
    assert len(result["test_timings"]) == 3
    assert (tmp_path / "catch-regression.xml").read_bytes() == CATCH
