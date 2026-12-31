"""The dashboard never owns the lifetime of a submitted experiment."""

import asyncio
import json
import subprocess
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from kernel_lab import local_inputs, repo, review_flow, runner
from kernel_lab.config import Launch, Settings
from kernel_lab.records import write
from kernel_lab.web import create_app

HEADERS = {"X-Kernel-Lab": "1"}


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "repo"
    path.mkdir()
    repo.git(path, "init", "-qb", "main")
    (path / "value").write_text("old\n")
    repo.git(path, "add", ".")
    repo.git(path, "commit", "-qm", "initial")
    return Settings(
        projects={
            "x": dict(name="example", repo=path, brief="sample", checks={"fixed": "test -s value"})
        }
    )


def launch():
    return Launch(
        project="x",
        goal="one improvement",
        developers=1,
        reviewers=1,
        coordinated=True,
        minutes=5,
        request_id=uuid4(),
    )


def test_reopen_panel_while_independent_runner_develops_and_publishes(config, tmp_path, monkeypatch):
    root = tmp_path / "runs"
    starts = []
    monkeypatch.setattr(runner, "start_service", lambda *args: starts.append(args))
    monkeypatch.setenv("INVOCATION_ID", uuid4().hex)
    spec = launch()
    payload = spec.model_dump(mode="json")
    directory = root / spec.request_id.hex

    def panel():
        return TestClient(create_app(config, root), base_url="http://127.0.0.1")

    with panel() as api:
        res = api.post("/api/runs", json=payload, headers=HEADERS)
        assert res.is_success, res.text
        unit = res.json()["runner"]["unit"]
    assert starts == [(directory, unit, False)]
    started, proceed = asyncio.Event(), asyncio.Event()
    calls = []
    original = runner.Lab

    async def execute(settings, folder, prompt, review, handle, event, *, lead=False, resume=None):
        calls.append(folder.name)
        event("thread", resume or folder.name)
        if lead:
            status = await handle(dict(kind="list"))
            if not status["tasks"]:
                assert (await handle(dict(kind="dispatch", goal="update")))["task"] == "d1"
            elif ready := status["deliverable"]:
                assert (await handle(dict(kind="deliver", task=ready[0])))["task"] == "d2"
            else:
                merge = await handle(dict(kind="integrate", tasks=["d1"]))
                assert (await handle(dict(kind="verify", task=merge["id"])))["review"] == "r2"
            return "done"
        if review:
            assert (await handle(dict(kind="bash", command="grep new value")))["exit"] == 0
            return json.dumps(dict(verdict="pass", summary="ok", reproduction="grep new value"))
        started.set()
        await proceed.wait()
        assert (await handle(dict(kind="bash", command="echo new >value")))["exit"] == 0
        return "changed"

    monkeypatch.setattr(
        runner, "Lab", lambda *args, **kwargs: original(*args, execute=execute, **kwargs)
    )

    async def run():
        work = asyncio.create_task(runner.run(directory))
        async with asyncio.timeout(30):
            await started.wait()
            with pytest.raises(BlockingIOError):
                await runner.run(directory)
            path = directory / "record.json"
            before = path.read_bytes()
            for _ in range(3):
                with panel() as api:
                    item = api.get("/api/runs/" + directory.name).json()
                    assert item["state"] == "developing" and not item["drain"]
                    assert item["agents"][-1]["thread"] == "d1" and 0 < item["remaining_seconds"] <= 300
                    assert (
                        api.post("/api/runs", json=payload, headers=HEADERS).json()["id"]
                        == directory.name
                    )
                    assert (
                        api.post(
                            "/api/runs", json=payload | {"goal": "another"}, headers=HEADERS
                        ).status_code
                        == 400
                    )
                assert path.read_bytes() == before
            assert len(starts) == 1 and not work.done()
            proceed.set()
            await work
        with pytest.raises(RuntimeError, match="已经启动"):
            await runner.run(directory)
        with panel() as api:
            record = api.get("/api/runs/" + directory.name).json()
            assert record["state"] == "completed" and record["integration"] == "d2"
            assert (
                record["publication"]["sha"]
                == api.get("/api/projects").json()["projects"][0]["delivery"]
            )
        assert calls == ["l1", "d1", "r1", "l2", "r2", "l3"]

    asyncio.run(run())


def test_drain_intent_survives_shutdown_and_uses_frozen_settings(config, tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "start_service", lambda *args: None)
    monkeypatch.setenv("INVOCATION_ID", uuid4().hex)
    root = tmp_path / "runs"
    controller = runner.Controller(config, root)
    item = controller.start(launch())
    directory = root / item["id"]
    config.projects["x"].checks.clear()
    _, settings, _ = runner.inputs(directory, item)
    assert settings.projects["x"].checks == {"fixed": "test -s value"}
    before = (directory / "record.json").read_bytes()
    controller.drain(item["id"])
    assert controller.records[item["id"]]["state"] == "draining"
    assert (directory / "record.json").read_bytes() == before
    asyncio.run(runner.run(directory))
    controller.refresh()
    assert controller.records[item["id"]]["state"] == "drained"
    assert not controller.records[item["id"]]["agents"]


def test_worker_exit_and_request_failure_never_restart_a_run(config, tmp_path, monkeypatch):
    root = tmp_path / "runs"
    control = runner.Controller(config, root)
    spec = launch()

    def fail(*args):
        raise subprocess.CalledProcessError(1, "systemd-run")

    monkeypatch.setattr(runner, "start_service", fail)
    with pytest.raises(RuntimeError, match="启动失败"):
        control.start(spec)
    assert control.start(spec)["state"] == "failed"
    monkeypatch.setattr(runner, "start_service", lambda *args: None)
    row = control.start(launch())
    directory = root / row["id"]
    row["runner"]["invocation"] = uuid4().hex
    row.update(state="developing", agents=[dict(role="dev", state="running", commands=[])])
    write(directory / "record.json", row)
    monkeypatch.setenv("INVOCATION_ID", uuid4().hex)
    with pytest.raises(ValueError, match="不匹配"):
        asyncio.run(runner.run(directory, finish=True))
    monkeypatch.setenv("INVOCATION_ID", row["runner"]["invocation"])
    asyncio.run(runner.run(directory, finish=True))
    control.refresh()
    assert control.records[row["id"]]["state"] == "interrupted"
    assert control.records[row["id"]]["agents"][0]["state"] == "interrupted"


def test_global_capacity_and_nonblocking_spares(tmp_path):
    from contextlib import AsyncExitStack

    a, b = (runner.SharedLimit(tmp_path, "slots", 1) for _ in range(2))

    async def check():
        async with a, AsyncExitStack() as stack:
            assert not b.try_acquire()
            assert not await review_flow.spare(stack, [b])
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(b.__aenter__(), 0.01)
        async with AsyncExitStack() as stack:
            assert await review_flow.spare(stack, [b])
            assert not a.try_acquire()
        assert a.try_acquire()
        a.release()

    asyncio.run(check())


def test_cleanup_never_reaps_another_runners_staging(monkeypatch):
    run, other = uuid4().hex, uuid4().hex
    deleted = []

    def job(key, suspended=True):
        return dict(
            spec=dict(suspend=suspended),
            metadata=dict(
                name="kl-source-" + key, labels={local_inputs.STAGING: key, local_inputs.OWNER: key}
            ),
        )

    async def kubectl(executor, *args):
        if args[0] == "get":
            assert f"{local_inputs.STAGING},{local_inputs.OWNER}={run}" in args
            return dict(items=[job(run), job(other), job(run, False)])
        deleted.append(args[3])

    monkeypatch.setattr(local_inputs, "kubectl", kubectl)
    asyncio.run(local_inputs.reap_suspended(None, run=run))
    assert deleted == [f"{local_inputs.STAGING}={run}"]


def test_transient_unit_owns_shutdown_and_does_not_forward_gateway(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setenv("KERNEL_LAB_GATEWAY_KEY", "test-only-value")
    monkeypatch.setenv("KERNEL_LAB_POOL_UNIT", "kernel-lab-tunnel.service")
    monkeypatch.setattr(subprocess, "run", lambda args, **kwargs: calls.append(args))
    unit = "kernel-lab-run-" + uuid4().hex + ".service"
    for needs_pool in (True, False):
        runner.start_service(tmp_path, unit, needs_pool)
    for args in calls:
        assert args[:2] == ["systemd-run", "--user"]
        assert "--unit=" + unit in args
        assert "--working-directory=" + str(tmp_path) in args
        assert any(v.startswith("--property=ExecStopPost=") and v.endswith("--finish") for v in args)
        assert "--scope" not in args and "--wait" not in args
        assert not any(
            "GATEWAY_KEY" in v or "test-only-value" in v or "kernel-lab.service" in v for v in args
        )
    for prop in ("After", "Wants"):
        arg = f"--property={prop}=kernel-lab-tunnel.service"
        assert arg in calls[0] and arg not in calls[1]
