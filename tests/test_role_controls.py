"""Observe explicit role choices, original instructions and independent subset delivery."""

import asyncio
import json
import threading
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from kernel_lab import agent, appserver, context, feedback, models, repo
from kernel_lab.config import Launch, Settings
from kernel_lab.coordinator import DELIVERY_SKILL
from kernel_lab.runtime import Lab
from kernel_lab.web import create_app


def project(tmp_path):
    src = tmp_path / "project"
    src.mkdir()
    repo.git(src, "init", "-qb", "main")
    (src / "AGENTS.md").write_text("original project instructions")
    repo.git(src, "add", ".")
    repo.git(src, "commit", "-qm", "source")
    (src / "AGENTS.md").write_text("uncommitted, must never be displayed")
    return Settings(projects={"sample": dict(name="Project", repo=src, brief="brief")})


def test_role_defaults_and_receipts_are_distinct_and_persist(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    (tmp_path / "models_cache.json").write_text(
        json.dumps(
            {
                "models": [
                    dict(
                        slug="limited",
                        visibility="list",
                        supported_reasoning_levels=[dict(effort="low")],
                    )
                ]
            }
        )
    )
    config = project(tmp_path)
    config.role_models["review"] = models.Choice(model="custom", effort="medium")
    root = tmp_path / "data"
    headers = {"X-Kernel-Lab": "1"}
    path = "/api/projects/sample/role-models"
    captured = threading.Event()

    async def execute(settings, directory, prompt, review, handle, event, *, lead=False, resume=None):
        assert lead and settings.model == "limited" and settings.reasoning_effort == "low"
        event("thread", uuid4().hex)
        event("model", "routed")
        event("effort", "high")
        event("reported_by", "turn_context")
        captured.set()
        return "no work"

    with TestClient(create_app(config, root, execute=execute), base_url="http://127.0.0.1") as c:
        current = c.get("/api/projects").json()
        assert current["models"] == {"limited": ["low"]}
        assert [v["effort"] for v in current["projects"][0]["role_models"].values()] == [
            "max",
            "xhigh",
            "medium",
            "max",
        ]
        values = {"lead": dict(model="limited", effort="low")}
        assert c.post(path, json=values).status_code == 403
        for payload in [
            dict(lead=dict(model="limited", effort="max")),
            dict(lead=dict(model="--arg", effort="high")),
            dict(lead=dict(model="limited", effort="persistent")),
            dict(other={}),
        ]:
            assert c.post(path, json=payload, headers=headers).status_code in (400, 422)
        assert c.post(path, json=values, headers=headers).json()["lead"] == values["lead"]
        request = dict(request_id=str(uuid4()), project="sample", goal="unit test", coordinated=True)
        response = c.post("/api/runs", json=request, headers=headers).json()
        key = response["id"]
        assert captured.wait(5)
        c.post(
            path, json={"dev": dict(model="custom", effort="low")}, headers=headers
        ).raise_for_status()
        record = c.post("/api/runs", json=request, headers=headers).json()
        assert record["id"] == key and record["settings"]["role_models"]["lead"] == values["lead"]
    with TestClient(create_app(config, root, execute=execute), base_url="http://127.0.0.1") as c:
        roles = c.get("/api/projects").json()["projects"][0]["role_models"]
        assert roles["dev"]["effort"] == "low" and roles["lead"] == values["lead"]
        url = f"/api/runs/{key}/l1/context"
        detail = c.get(url).json()
        assert detail["requested"] == values["lead"]
        assert detail["actual"]["model"] == "routed" and detail["actual"]["effort"] == "high"
        assert (
            detail["snapshot"] and detail["documents"][0]["content"] == "original project instructions"
        )
        assert DELIVERY_SKILL in detail["prompt"] and "unit test" in detail["prompt"]
        assert c.get(url + "?peer=../l2").status_code == 404
        path = root / key / "l1/instruction.txt"
        path.write_text("modified")
        assert c.get(url).status_code == 400


def test_cli_choice_and_current_turn_metadata(tmp_path, monkeypatch):
    config = project(tmp_path)
    client = tmp_path / "client"
    client.mkdir()
    config.model = "selected"
    config.reasoning_effort = "max"
    tid = str(uuid4())
    for resumed in (None, tid):
        cmd = agent.arguments(
            config, tmp_path / "socket", client, tmp_path / "answer", False, resumed, lead=True
        )
        assert cmd[cmd.index("--model") + 1] == "selected"
        assert 'model_reasoning_effort="max"' in cmd and "--ignore-user-config" in cmd
        if resumed:
            assert cmd[-3:] == ["resume", tid, "-"]
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    archive = tmp_path / "sessions/2026/01/01"
    archive.mkdir(parents=True)
    path = archive / f"rollout-time-{tid}.jsonl"
    path.write_text(
        "".join(
            json.dumps(
                dict(
                    type="turn_context",
                    payload=dict(cwd=str(tmp_path / folder), model="observed", effort=effort),
                )
            )
            + "\n"
            for folder, effort in (("old", "medium"), ("client", "high"), ("other", "low"))
        )
    )
    assert models.cli_receipt(tmp_path, tid) == dict(model="observed", effort="high")
    assert not models.cli_receipt(tmp_path / "different", tid)


@pytest.mark.parametrize("resume", [False, True])
def test_native_model_settings_and_reroute(resume):
    async def run():
        app = appserver.AppServer.__new__(appserver.AppServer)
        app.threads = {}
        app.persistent = True
        events = {}
        choice = models.Choice(model="chosen", effort="xhigh")

        async def rpc(method, **params):
            if method == "environment/add":
                return {}
            if method == "environment/info":
                return dict(cwd="/work")
            if method == ("thread/resume" if resume else "thread/start"):
                assert params["model"] == "chosen"
                assert params["config"] == {"model_reasoning_effort": "xhigh"}
                return dict(
                    model="chosen",
                    reasoningEffort="high",
                    instructionSources=["/work/AGENTS.md"],
                    thread=dict(id="native", environments=[dict(environmentId="dev", cwd="/work")]),
                )
            assert method == "turn/start" and params["model"] == "chosen" and params["effort"] == "xhigh"
            assert events["effort"] == "high" and events["model"] == "chosen"
            queue = app.threads["native"]
            queue.put_nowait(
                ("thread/settings/updated", dict(threadSettings=dict(model="chosen", effort="xhigh")))
            )
            queue.put_nowait(("model/rerouted", dict(turnId="stale", fromModel="x", toModel="ignored")))
            if resume:
                queue.put_nowait(
                    ("model/rerouted", dict(turnId="t", fromModel="chosen", toModel="other"))
                )
            queue.put_nowait(("item/completed", dict(item=dict(type="agentMessage", text="done"))))
            queue.put_nowait(("turn/completed", dict(turn=dict(id="t", status="completed"))))
            return {"turn": {"id": "t"}}

        app.call = rpc
        result = await app.develop(
            "dev",
            "ws://local",
            "token",
            choice,
            "question",
            events.__setitem__,
            resume="native" if resume else None,
        )
        assert result == "done" and events["instruction_sources"] == ["/work/AGENTS.md"]
        assert events["model"] == ("other" if resume else "chosen")
        assert events["effort"] == (None if resume else "xhigh")

    asyncio.run(run())


@pytest.mark.parametrize("defer_all", [False, True])
def test_joint_rejection_survives_subset_delivery(tmp_path, defer_all):
    conf = project(tmp_path)
    seen = {}

    async def execute(settings, directory, prompt, review, handle, event, *, lead=False, resume=None):
        key = directory.name
        event("thread", resume or ("thread-" + key))
        event("usage", dict(input_tokens=30, output_tokens=5, cached_input_tokens=11))
        seen[stage, key] = (settings.model, settings.reasoning_effort, prompt, resume)

        async def call(kind, **args):
            value = await handle(dict(kind=kind, **args))
            assert "error" not in value, value
            return value

        async def check(command):
            assert (await call("bash", command=command))["exit"] == 0

        if lead:
            assert (DELIVERY_SKILL in prompt) == (not resume)
            assert settings.reasoning_effort == "max"
            status = await call("list")
            if ready := status["deliverable"]:
                result = await handle(dict(kind="deliver", task=ready[0]))
                assert result["task"] == ready[0]
                return "wait"
            items = {a["id"]: a for a in status["tasks"]}
            if any(a["running"] for a in items.values()):
                return "wait"
            if not items:
                if stage == "first":
                    for goal in ("alpha", "beta"):
                        await call("dispatch", goal=goal)
                elif stage == "verify":
                    assert {a["id"] for a in status["unfinished"]} == {"d1", "d2"}
                    assert "error" in await handle(dict(kind="integrate", tasks=["d1"]))
                    await call("verify", task="d1")
                else:
                    assert [a["id"] for a in status["unfinished"]] == ["d2"]
                    joint = (await call("inspect", task="d2"))["integration_rejections"][0]
                    assert joint["review"] == "r3" and joint["reproduction"] == "joint example"
                    assert (await call("retry", task="d2"))["next"] == "d2v2"
                return "wait"
            assert "elapsed_seconds" in status and status["tokens"] >= 35
            if stage == "first" and "d3" not in items:
                assert "ready_seconds" in items["d1"]
                selection = ["d1", "d2"]
            elif stage == "first" and defer_all:
                return "defer"
            else:
                selection = ["d2v2"] if stage == "finish" else ["d1"]
            merged = await call("integrate", tasks=selection)
            await call("verify", task=merged["id"])
            return "wait"
        if review:
            await check("test -f AGENTS.md")
            if key == "r3":
                await check("echo original-example >/out/repro.txt")
                return json.dumps(
                    dict(verdict="reject", summary="in combination", reproduction="joint example")
                )
            if key == "r4":
                assert "d1 alpha" in prompt and "d2 beta" not in prompt
                await check("test -f d1 && test ! -f d2")
            if key == "r2v2" or (stage == "verify" and key == "r1"):
                await check("grep original-example /out/review1-repro.txt")
            return json.dumps(dict(verdict="pass", summary="passed", reproduction="test"))
        if key == "d2v2":
            assert resume == "thread-d2" and "joint example" in prompt
            await check(
                "grep original-example /out/review1-repro.txt && grep beta d2 && echo fixed >>d2"
            )
        else:
            await check(f"echo {'alpha' if key == 'd1' else 'beta'} >{key}")
        return "saved"

    async def run():
        nonlocal stage
        lab = Lab(conf, tmp_path / "runs", execute)
        current = lab.start(
            Launch(
                project="sample",
                goal="two optional fixes",
                request_id=uuid4(),
                coordinated=True,
                developers=2,
                reviewers=2,
            )
        )
        await lab.active[current["id"]].task
        first = current
        if defer_all:
            stage = "verify"
            current = lab.continue_rejected(current["id"], uuid4())
            await lab.active[current["id"]].task
        assert current.get("integration") == "d4", [(a["id"], a.get("error")) for a in current["agents"]]
        assert lab.continuation_error(current) is None
        stage = "finish"
        last = lab.continue_rejected(
            current["id"], uuid4(), role_models={"dev": dict(model="new-dev", effort="medium")}
        )
        await lab.active[last["id"]].task
        assert last.get("integration") == "d5", [(a["id"], a.get("error")) for a in last["agents"]]
        assert not feedback.unfinished(feedback.rounds(last, lab.records))
        old = {a["id"]: a for a in first["agents"]}
        row = next(a for a in last["agents"] if a["id"] == "d2v2")
        assert row["port"]["original"] == old["d2"]["candidate"]["sha"]
        work = lab.root / last["id"] / row["id"] / "work"
        assert repo.revision(work, "HEAD^^") == last["base"] == row["port"]["baseline"]
        assert repo.git(work, "show", "HEAD:d1", binary=True) == b"alpha\n"
        assert row["feedback"][0]["sha"] == old["d3"]["candidate"]["sha"]
        assert old["r2"]["verdict"] == "pass" and old["r3"]["verdict"] == "reject"
        assert seen["first", "d1"][1] == "xhigh" and seen["first", "r1"][1] == "high"
        assert seen["first", "r3"][1] == "max"
        assert seen["finish", "d2v2"][:2] == ("new-dev", "medium")

    stage = "first"
    asyncio.run(run())


def test_context_for_each_reviewer(tmp_path):
    config = project(tmp_path)
    root = tmp_path / "data"
    key = uuid4().hex
    folder = root / key
    work = config.projects["sample"].repo
    (folder / "frozen-refs").mkdir(parents=True)
    (folder / "project.json").write_text(
        json.dumps(
            dict(
                resources={"guide": "/fixed/AGENTS.md"},
                inputs=dict(aliases={"guide": "/work/.codex/AGENTS.md"}),
            )
        )
    )
    guide = folder / "frozen-refs/guide"
    guide.write_bytes(b"project rules")
    row = dict(role="review", id="r1", sha=repo.revision(work), integrated=True, peers=[])
    record = dict(
        id=key, agents=[row], settings=dict(ref_sha256={"guide": context.sha(guide.read_bytes())})
    )
    run = SimpleNamespace(data=record, directory=folder)
    for i in [1, 2, 3]:
        actor = dict(
            id=f"r1-p{i}",
            index=i,
            executor=dict(input_sha256={"/tests/prior/repro.txt": "artifact"}),
            instruction_sources=["/work/AGENTS.md"] if i == 2 else [],
        )
        row["peers"].append(actor)
        output = folder / "r1" / f"p{i}"
        output.mkdir(parents=True)
        context.capture(run, row, output, f"input {i}", work, actor=actor)
    guide.write_bytes(b"modified")
    app = create_app(config, root)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        app.state.lab.records[key] = record
        path = f"/api/runs/{key}/r1/context"
        assert client.get(path).status_code == 404
        assert client.get(path + "?peer=r2-p1").status_code == 404
        for i in [1, 2, 3]:
            info = client.get(path + f"?peer=r1-p{i}").json()
            assert info["role"] == "integrated_review" and info["prompt"] == f"input {i}"
            assert info["attachments"] == {"repro.txt": "artifact"}
            ref, git = info["documents"]
            assert ref["content"] == "project rules" and not ref["loaded"]
            assert ref["alias"] == "/work/.codex/AGENTS.md"
            assert git["content"] == "original project instructions" and git["loaded"] == (i == 2)
        (folder / "r1/p2/instructions.json").write_text("[]")
        assert client.get(path + "?peer=r1-p2").status_code == 400
        assert client.get(path + "?peer=r1-p3").status_code == 200
