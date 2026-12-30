"""Regression checks for handoff boundaries, immutable inputs and auxiliary Pods."""

import asyncio
import hashlib
import json
import os
import time
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from kernel_lab import (
    ccache,
    context,
    feedback,
    inputs,
    oci,
    phased,
    pods,
    review_flow,
    reviews,
    runtime,
    sandbox,
    verification,
)


def flow_for(row):
    run = SimpleNamespace(
        draining=False,
        data={},
        slots=asyncio.Semaphore(2),
        lab=SimpleNamespace(slots=asyncio.Semaphore(2)),
        save=lambda: None,
        check_pod=lambda info: None,
        remaining_seconds=900,
    )
    return review_flow.Flow(run, row)


def test_measurement_belongs_to_investigation_and_current_owner():
    peer = dict(
        id="p",
        executor=dict(uid="worker", sandbox="private"),
        phases=[{}, dict(first_command=2, turn="probe"), dict(first_command=4)],
    )
    cmd = dict(
        peer="p",
        sandbox="private",
        uid="worker",
        id=2,
        turn="probe",
        kind="pod",
        revision="rev",
        exit=0,
        state="completed",
        measurement=True,
    )
    row = dict(sha="rev", commands=[cmd])
    assert reviews.measured(row, peer)
    for key, wrong in dict(
        peer="other",
        sandbox="other",
        uid="other",
        turn="final",
        revision="old",
        measurement=False,
        exit=1,
        id=4,
    ).items():
        assert not reviews.measured(dict(row, commands=[dict(cmd, **{key: wrong})]), peer)


def test_drain_prevents_reserve_and_later_turns(tmp_path):
    async def run():
        actor = dict(index=1, executor={})
        flow = flow_for(dict(commands=[]))
        (tmp_path / "instruction.txt").write_text("first")

        async def turn(prompt, *, final):
            assert prompt == "first"
            actor["turn"] = "a"
            flow.run.draining = True
            flow.built.set()
            return "ok"

        with pytest.raises(review_flow.Draining):
            await flow.judge(actor, tmp_path, turn)
        assert len(actor["phases"]) == 1
        async with AsyncExitStack() as stack:
            assert not await flow.reserve(stack)

    asyncio.run(run())


@pytest.mark.parametrize("error", ["SandboxConnectionException", "SandboxReadyTimeoutException"])
def test_extra_pod_start_failure_releases_other_workers(monkeypatch, tmp_path, error):
    sdk = pytest.importorskip("opensandbox.exceptions.sandbox")
    row = dict(commands=[], role="review", id="r", name="review", state="running")
    flow = flow_for(row)
    active = []

    async def export(*args):
        return {"sha256": "archive"}

    async def fail():
        raise getattr(sdk, error)("unavailable")

    @asynccontextmanager
    async def member(seconds, ready):
        if active:
            assert runtime.receipt(row)["busy"] == 1
            assert runtime.receipt(row)["pending_pods"] == 1
            await pods.connect(fail)
        active.append(True)
        try:
            info = dict(pod="worker", uid="one", created=time.time())
            ready(info)
            yield info
        finally:
            active.pop()

    monkeypatch.setattr(verification, "export_library", export)
    team = SimpleNamespace(
        settings=SimpleNamespace(executor=None), member=member, flow=flow, root=tmp_path
    )
    builder = SimpleNamespace(info={})
    ret = asyncio.run(
        phased.shards(team, builder, 3, "archive", "d1", time.monotonic() + 60, None, "test")
    )
    assert ret is None and builder.info["shards"]["fallback"]
    assert not builder.info["shards"]["workers"] and not active
    assert not any(g.locked() for g in flow.gates)
    assert runtime.receipt(row)["busy"] == 0
    assert row["auxiliary"][0]["executor"]["released"]


@pytest.mark.parametrize("marked", [True, False])
def test_extra_suite_never_supplies_or_erases_main_receipt(monkeypatch, marked):
    async def fake(executor, pod, command, seconds):
        text = (
            ("KL_TESTS_COMPLETE" if marked else "ok")
            if "ordinary" in command
            else "x" * 65000 + "\nKL_TESTS_COMPLETE"
        )
        return dict(exit=0, output=text)

    monkeypatch.setattr(verification, "execute", fake)
    result = asyncio.run(
        verification.run_checks(
            None,
            None,
            SimpleNamespace(seconds=10),
            (("main", "ordinary"), ("suite/extra", "more")),
            "d1",
            (),
            "full",
            None,
        )
    )
    assert bool(result.get("tests_complete")) == marked


def test_probe_log_keeps_both_ends():
    async def run():
        stream = asyncio.StreamReader()
        stream.feed_data(b"start" + b"." * 100000 + b"finish")
        stream.feed_eof()
        return await sandbox.capture_log(stream, 64)

    text, size = asyncio.run(run())
    assert size == 100011 and text.startswith("start") and text.endswith("finish")
    assert "99947" in text


def test_phase_usage_is_incremental_and_instruction_is_verified(tmp_path):
    actor = {"phases": []}
    for i, name in enumerate(("plan", "investigate", "conclude")):
        (tmp_path / (name + ".txt")).write_text(name)
        actor["phases"].append(
            dict(
                phase=name,
                prompt_sha256=hashlib.sha256(name.encode()).hexdigest(),
                usage=dict(input_tokens=10 * (i + 1), cached_input_tokens=i * 4, output_tokens=i + 1),
            )
        )
    values = context.phase_inputs(tmp_path, actor)
    assert [step["prompt"] for step in values] == ["plan", "investigate", "conclude"]
    assert values[-1]["usage"] == dict(input_tokens=10, cached_input_tokens=4, output_tokens=1)
    (tmp_path / "investigate.txt").write_text("wrong")
    with pytest.raises(ValueError):
        context.phase_inputs(tmp_path, actor)
    assert context.phase_inputs(tmp_path, {}) == []


def test_only_verified_image_mounts_can_reuse_input_validation():
    pr = inputs.Projection.__new__(inputs.Projection)
    pr.git_cache = True
    pr.cache = SimpleNamespace(sha256="cache")
    pr.inputs = SimpleNamespace(image_inputs=SimpleNamespace(base="digest", cache_sha256="cache"))
    pr.project = SimpleNamespace(shared={}, mount_manifest=lambda: {}, revisions={})
    pr.modules = {}
    pr.ref_hashes = {}
    pr.lfs = {Path("assets/file"): "oid"}
    pr.roots = [Path("assets")]
    v = dict(mountPath="/work/assets", readOnly=True, name=oci.VOLUME, subPath="deps/assets")
    assert "dependency_image" not in json.loads(pr.manifest([]))
    assert json.loads(pr.manifest([v]))["dependency_image"] == "digest"
    for key, value in dict(name="claim", readOnly=False, subPath="not-assets").items():
        assert "dependency_image" not in json.loads(pr.manifest([dict(v, **{key: value})]))
    pr.inputs.image_inputs.cache_sha256 = "other"
    assert not pr.fixed_dependencies
    assert "dependency_image" not in json.loads(pr.manifest([v]))


def test_cache_budget_preserves_active_and_linked_readers(tmp_path, monkeypatch):
    root = tmp_path / "project"
    monkeypatch.setattr(ccache, "REVIEW_BUDGET", 20)
    dirs = [root / (c * 64) for c in "abcde"]

    def package(d):
        return d / "entries.zip"

    for i, d in enumerate(dirs):
        d.mkdir(parents=True)
        package(d).write_bytes(b"1234567890")
        os.utime(d, (i, i))
    os.link(package(dirs[1]), tmp_path / "reader")
    unowned = root / "evidence"
    unowned.write_bytes(b"kept")
    with ccache.review_archive(dirs[0]):
        with ccache.inventory(root):
            ccache.trim(root)
        assert package(dirs[0]).is_file() and package(dirs[1]).is_file()
        assert not any(d.exists() for d in dirs[2:])
    assert unowned.read_bytes() == b"kept"
    assert sum(f.stat().st_size for f in root.glob("*/entries.zip")) == 20


def test_historical_transport_failure_is_narrowly_recoverable():
    dev = dict(
        id="d1", role="dev", state="failed", goal="task", error="Network connectivity error: unavailable"
    )
    assert "d1" in feedback.unfinished([{"agents": [dev]}])
    for extra in (
        dict(error="provider refused"),
        dict(thread="thread"),
        dict(commands=[{}]),
        dict(candidate={"sha": "rev"}),
    ):
        assert not feedback.fresh_start(dict(dev, **extra))
