"""The timing archive is evidence, never a way to approve tests or select a subset."""

import asyncio
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from kernel_lab import timings

CTEST = b"""<testsuite>
  <testcase name="valid case" time="12.5" status="run"/>
  <testcase name="not applicable" time="1" status="notrun"><skipped/></testcase>
</testsuite>"""
CATCH = b"""<Catch2TestRun><TestCase name="case with sections">
  <Section><OverallResults durationInSeconds="0.4"/></Section>
  <OverallResult success="true" durationInSeconds="0.9"/>
</TestCase></Catch2TestRun>"""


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
