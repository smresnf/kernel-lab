import asyncio
import json
from uuid import uuid4

import pytest

from kernel_lab import repo
from kernel_lab.config import Launch, Mount, Settings
from kernel_lab.runtime import Lab


def project(tmp_path):
    root = tmp_path / "sample"
    root.mkdir()
    repo.git(root, "init", "-qb", "main")
    (root / "name").write_text("base\n")
    repo.git(root, "add", ".")
    repo.git(root, "commit", "-qm", "initial")
    return Settings(
        projects={
            "sample": dict(name="sample", repo=root, brief="fixture", checks={"test": "grep base name"})
        }
    )


def launch(**kw):
    kw.setdefault("developers", 2)
    return Launch(request_id=uuid4(), project="sample", goal="both fixes", coordinated=True, **kw)


def test_lead_assigned_repair_and_independent_integration(tmp_path):
    config = project(tmp_path)
    document = tmp_path / "manual"
    document.write_text("readable")
    sample = config.projects["sample"]
    sample.resources["manual"] = document
    sample.mounts["manual"] = Mount(
        name="manual", location=str(document), target="/reference/book", purpose="核对接口"
    )
    initial = repo.revision(config.projects["sample"].repo)
    developers = {}
    decisions = []

    async def execute(settings, directory, prompt, review, handle, event, *, lead=False, resume=None):
        key = directory.name
        event("thread", resume or key)

        async def sh(cmd):
            res = await handle(dict(kind="bash", command=cmd))
            assert res.get("exit") == 0, res

        if lead:
            if key == "l1":
                assert "只读 /reference/book" in prompt and "核对接口" in prompt
                await sh("grep -q readable /reference/book && test ! -w /reference/book")
                await sh("test ! -w /work && test ! -w .git")
                assert "error" in await handle(dict(kind="parallel"))
                for task in ["test A", "test B"]:
                    decisions.append((await handle(dict(kind="dispatch", goal=task)))["task"])
                assert "error" in await handle(dict(kind="dispatch", goal="extra"))
                assert "error" in await handle(dict(kind="integrate", tasks=["d1"]))
            else:
                assert resume == "l1"
                status = await handle(dict(kind="list"))
                if ready := status["deliverable"]:
                    result = await handle(dict(kind="deliver", task=ready[0]))
                    assert result["task"] == ready[0]
                    return "wait"
                if any(t["running"] for t in status["tasks"]):
                    return "wait"
                current = next(t["id"] for t in status["tasks"] if t["id"].startswith("d1"))
                a = await handle(dict(kind="inspect", task=current))
                if a["id"] == "d1":
                    assert a["review"]["verdict"] == "reject"
                    assert (await handle(dict(kind="retry", task="d1")))["next"] == "d1v2"
                    return "retry"
                assert a["id"] == "d1v2" and a["review"]["verdict"] == "pass"
                assert "fixed A" in a["diff"]
                assert (await handle(dict(kind="inspect", task="d1")))["review"]["verdict"] == "reject"
                assert "error" in await handle(dict(kind="integrate", tasks=decisions))
                selected = [current, "d2"]
                assert "error" in await handle(dict(kind="integrate", tasks=["d1", "d1v2"]))
                merged = await handle(dict(kind="integrate", tasks=selected))
                assert merged["files"] == ["a", "b"], merged
                assert (await handle(dict(kind="integrate", tasks=selected)))["id"] == merged["id"]
                assert "error" in await handle(dict(kind="verify", task="d1"))
                assert (await handle(dict(kind="verify", task=merged["id"])))["review"] == "r3"
            return "wait"
        if review:
            if key == "r3":
                assert "both fixes" in prompt and "整合结果" in prompt
                await sh("grep 'fixed A' a && grep 'fixed B' b && test ! -w /work")
            else:
                assert "both fixes" not in prompt
                await sh("test ! -w /work && test ! -w /base && git diff --stat")
            return json.dumps(
                dict(
                    verdict="reject" if key == "r1" else "pass", summary="retry A", reproduction="grep a"
                )
            )
        developers[key] = resume
        assert "both fixes" not in prompt
        if key == "d1v2":
            assert resume == "d1" and "retry A" in prompt
            await sh("grep pending a && echo 'fixed A' >a")
        elif key == "d1":
            assert "test A" in prompt and "test B" not in prompt
            await sh("echo pending >a")
        else:
            assert "test B" in prompt and "test A" not in prompt
            await sh("echo 'fixed B' >b")
        return "done"

    async def run():
        lab = Lab(config, tmp_path / "runs", execute)
        rec = lab.start(launch(reviewers=2))
        await lab.active[rec["id"]].task
        assert rec["state"] == "completed", [
            (a["id"], a.get("error"), a.get("decisions")) for a in rec["agents"]
        ]
        assert developers == {"d1": None, "d2": None, "d1v2": "d1"}
        rows = {a["id"]: a for a in rec["agents"]}
        assert rec["integration"] == "d3" and rows["d3"]["sources"] == ["d1v2", "d2"]
        assert rows["r3"]["verdict"] == "pass" and rows["r3"]["sha"] == rows["d3"]["candidate"]["sha"]
        assert len(rows["r3"]["checks"]) == 1 and rows["r3"]["checks"][0]["candidate"] == 0
        work = lab.root / rec["id"] / "d3" / "work"
        for child in ("d1v2", "d2"):
            repo.git(work, "merge-base", "--is-ancestor", rows[child]["candidate"]["sha"], "HEAD")
        assert repo.revision(config.projects["sample"].repo) == initial
        replay = lab.start(launch(), {"run": rec["id"], "agent": "d3"})
        await lab.active[replay["id"]].task
        assert replay["agents"][0]["verdict"] == "pass" and len(replay["agents"]) == 1

        def fixed_commands(record, version):
            return [
                (a["id"], c["id"])
                for a in record["agents"]
                for c in a["commands"]
                if c["label"] == "test · " + version
            ]

        assert len(fixed_commands(rec, "base")) == 1
        assert len(fixed_commands(rec, "candidate")) == 4  # Includes the rejection.
        assert len(fixed_commands(replay, "base")) == 1
        batch = lab.start(launch(reviewers=2), {"run": rec["id"], "agent": "delivery"})
        await lab.active[batch["id"]].task
        assert batch["state"] == "completed"
        assert [r["candidate_of"] for r in batch["agents"]] == ["d1v2", "d2", "d3"]
        assert all(r["verdict"] == "pass" for r in batch["agents"])
        assert len(fixed_commands(batch, "candidate")) == 3
        [(owner, command)] = fixed_commands(batch, "base")
        for review in batch["agents"]:
            assert review["sha"] == rows[review["candidate_of"]]["candidate"]["sha"]
            if review["id"] != owner:
                assert review["baseline_sources"]["test"] == dict(agent=owner, command=command)

    asyncio.run(run())


@pytest.mark.parametrize("decision", ["stop", "retry", "unchanged"])
def test_repeated_rejections_need_one_lead_decision_per_version(tmp_path, decision):
    config = project(tmp_path)
    seen = []

    async def execute(settings, directory, prompt, review, handle, event, *, lead=False, resume=None):
        key = directory.name
        event("thread", resume or key)
        if lead:
            if key == "l1":
                return str(await handle(dict(kind="dispatch", goal="fix name")))
            [item] = (await handle(dict(kind="list")))["tasks"]
            seen.append(item["id"])
            assert not item["running"]
            delta = json.loads(prompt.split("\n")[-1])
            assert delta["finished"][0]["task"] == item["id"]
            assert delta["active"] == [] and "both fixes" not in prompt
            if key == "l2":
                assert item["id"] == "d1" and item["review"]["verdict"] == "reject"
                if decision != "stop":
                    assert (await handle(dict(kind="retry", task="d1")))["next"] == "d1v2"
                return "decided"
            if decision == "unchanged":
                [last] = (await handle(dict(kind="list")))["unfinished"]
                assert last["id"] == "d1" and last["review"]["verdict"] == "reject"
                if key == "l3":
                    assert (await handle(dict(kind="retry", task="d1")))["next"] == "d1v3"
                return "done"
            assert "error" in await handle(dict(kind="retry", task="d1"))
            if decision == "retry" and key == "l3":
                assert item["review"]["summary"] == "failed r1v2"
                assert "task" in await handle(dict(kind="retry", task="d1v2"))
            if decision != "stop":
                assert "error" in await handle(dict(kind="retry", task="d1v2"))
            return "done"
        if review:
            await handle(dict(kind="bash", command=f"echo {key} > /out/repro.txt"))
            return json.dumps(dict(verdict="reject", summary=f"failed {key}", reproduction="read name"))
        if resume:
            assert resume == "d1" and "fix name" in prompt and "failed r1" in prompt
        if key == "d1v3" and decision == "unchanged":
            assert (await handle(dict(kind="bash", command="grep d1 name")))["exit"] == 0
            return "unchanged"
        if key == "d1v3":
            assert "failed r1v2" in prompt
            check = await handle(
                dict(
                    kind="bash",
                    command=(
                        "grep d1v2 name && grep r1 /out/review1-repro.txt && grep r1v2 /out/review2-repro.txt"
                    ),
                )
            )
            assert check["exit"] == 0
        cmd = "cat name" if resume and decision == "unchanged" else f"echo {key} >>name"
        await handle(dict(kind="bash", command=cmd))
        return "done"

    async def run():
        lab = Lab(config, tmp_path / "runs", execute)
        rec = lab.start(launch())
        async with asyncio.timeout(8):
            await lab.active[rec["id"]].task
        rows = {a["id"]: a for a in rec["agents"]}
        assert seen == (["d1"] if decision == "stop" else ["d1", "d1v2", "d1v3"])
        if decision == "unchanged":
            assert rows["d1v3"]["base"] == rows["r1"]["sha"]
            assert "r1v3" not in rows
        assert all(a["state"] == "completed" for a in rows.values()), rec.get("error")
        assert [a["id"] for a in rows.values() if a["role"] == "dev"] == seen
        if decision != "stop":
            assert rows["d1v2"]["resumed_thread"] == "d1"
        assert ("r1v2" in rows) == (decision == "retry")
        if decision == "retry":
            assert rows["d1v3"]["base"] == rows["r1v2"]["sha"]
            assert rows["d1v3"]["resumed_thread"] == "d1"
            assert [x["review"] for x in rows["d1v3"]["feedback"]] == ["r1", "r1v2"]
            assert rows["r1v3"]["verdict"] == "reject"
        assert "integration" not in rec

    asyncio.run(run())


@pytest.mark.parametrize("minutes", [None, 1])
def test_lead_can_dispatch_and_integrate_with_one_optional_deadline(tmp_path, minutes):
    config = project(tmp_path)

    async def execute(settings, directory, prompt, review, handle, event, *, lead=False, resume=None):
        key = directory.name
        event("thread", resume or key)
        if lead:
            status = await handle(dict(kind="list"))
            if ready := status["deliverable"]:
                result = await handle(dict(kind="deliver", task=ready[0]))
                assert result["task"] == ready[0]
                return "wait"
            assert "work_seconds" not in status
            if minutes is None:
                assert status["remaining_seconds"] is None
            else:
                assert 0 < status["remaining_seconds"] <= (60 if key == "l1" else 8)
            if key == "l1":
                if minutes:
                    # Even the tail of a round is available for any role.
                    job.timeout.reschedule(asyncio.get_running_loop().time() + 8)
                return str(await handle(dict(kind="dispatch", goal="deliverable")))
            if key == "l2":
                return str(await handle(dict(kind="dispatch", goal="second task")))
            merged = await handle(dict(kind="integrate", tasks=["d1", "d2"]))
            return str(await handle(dict(kind="verify", task=merged["id"])))
        assert ("整轮还剩" in prompt) == bool(minutes)
        if review:
            await handle(dict(kind="bash", command="test -f d1 || test -f d2"))
            return json.dumps(dict(verdict="pass", summary="ok", reproduction="test"))
        await handle(dict(kind="bash", command=f"echo {key} > {key}"))
        return "done"

    async def run():
        nonlocal job
        lab = Lab(config, tmp_path / "runs", execute)
        rec = lab.start(launch(minutes=minutes))
        job = lab.active[rec["id"]]
        async with asyncio.timeout(10):
            await job.task
        rows = {a["id"]: a for a in rec["agents"]}
        assert rec.get("integration") == "d3", rec
        assert rows["d3"]["sources"] == ["d1", "d2"]
        assert all(rows[k]["verdict"] == "pass" for k in ("r1", "r2", "r3"))
        assert rows["r3"]["integrated"] and rows["r3"]["sha"] == rows["d3"]["candidate"]["sha"]

    job = None
    asyncio.run(run())


def test_round_deadline_cancels_running_and_queued_work(tmp_path):
    config = project(tmp_path)
    seen = []

    async def execute(settings, directory, prompt, review, handle, event, *, lead=False, resume=None):
        event("thread", directory.name)
        if lead:
            for goal in ("first", "second"):
                await handle(dict(kind="dispatch", goal=goal))
            return "waiting"
        seen.append(directory.name)
        job.timeout.reschedule(asyncio.get_running_loop().time())
        await asyncio.Event().wait()

    async def run():
        nonlocal job
        lab = Lab(config, tmp_path / "runs", execute)
        lab.agents = asyncio.Semaphore(1)
        rec = lab.start(launch(minutes=1))
        job = lab.active[rec["id"]]
        async with asyncio.timeout(5):
            await job.task
        assert rec["state"] == "failed" and rec["budget_exhausted"]
        assert rec["error"] == "整轮总时限已到" and job.remaining_seconds == 0
        assert len(seen) == 1 and not lab.active and not lab.agents.locked()
        assert [a["state"] for a in rec["agents"]] == ["completed", "timeout", "timeout"]

    job = None
    asyncio.run(run())


def test_explicit_delivery_finishes_without_waiting_for_unselected_task(tmp_path):
    config = project(tmp_path)
    active = asyncio.Event()
    stopped = asyncio.Event()

    async def execute(settings, directory, prompt, review, handle, event, *, lead=False, resume=None):
        key = directory.name
        event("thread", resume or key)
        if lead:
            if not resume:
                for goal in ("ready", "unfinished"):
                    await handle(dict(kind="dispatch", goal=goal))
                return "waiting"
            if ready := (await handle(dict(kind="list")))["deliverable"]:
                assert active.is_set() and ready == ["d3"]
                result = await handle(dict(kind="deliver", task=ready[0]))
                assert result["task"] == ready[0]
                await asyncio.wait_for(stopped.wait(), 2)
                return "wait"
            merged = await handle(dict(kind="integrate", tasks=["d1"]))
            return str(await handle(dict(kind="verify", task=merged["id"])))
        if key == "d2":
            active.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()
        if review:
            await active.wait()
            await handle(dict(kind="bash", command="grep d1 name"))
            return json.dumps(dict(verdict="pass", summary="ok", reproduction="test"))
        await handle(dict(kind="bash", command="echo d1 >> name"))
        return "done"

    async def run():
        lab = Lab(config, tmp_path / "runs", execute)
        rec = lab.start(launch())
        async with asyncio.timeout(8):
            await lab.active[rec["id"]].task
        rows = {a["id"]: a for a in rec["agents"]}
        assert rec.get("integration") == "d3" and rows["r3"]["verdict"] == "pass"
        assert rows["l3"]["state"] == "completed" and stopped.is_set()
        assert (
            rows["d2"]["state"] == "interrupted"
            and rows["l3"]["decisions"][0]["request"]["kind"] == "deliver"
        )

    asyncio.run(run())


def test_conflict_must_go_back_through_review(tmp_path):
    config = project(tmp_path)

    async def execute(settings, directory, prompt, review, handle, event, *, lead=False, resume=None):
        key = directory.name
        event("thread", resume or key)
        if lead:
            if not resume:
                for i in (1, 2):
                    await handle(dict(kind="dispatch", goal=f"change {i}"))
            else:
                status = await handle(dict(kind="list"))
                if ready := status["deliverable"]:
                    result = await handle(dict(kind="deliver", task=ready[0]))
                    assert result["task"] == ready[0]
                    return "wait"
                if any(t["running"] for t in status["tasks"]):
                    return "waiting"
                if len(status["tasks"]) == 2:
                    conflict = await handle(dict(kind="integrate", tasks=["d1", "d2"]))
                    assert "name" in conflict["error"]
                    assert "error" in await handle(dict(kind="verify", task="d3"))
                    return str(
                        await handle(dict(kind="dispatch", goal="reconcile", sources=["d1", "d2"]))
                    )
                if len(status["tasks"]) == 4:
                    result = await handle(dict(kind="integrate", tasks=["d4"]))
                    await handle(dict(kind="verify", task=result["id"]))
            return "end"
        if review:
            if key == "r4":
                assert "/out/d1.patch" in prompt
                result = await handle(
                    dict(kind="bash", command="grep d1 /out/d1.patch && grep d2 /out/d2.patch")
                )
                assert result["exit"] == 0
            await handle(dict(kind="bash", command="cat name"))
            return json.dumps(dict(verdict="pass", summary="ok", reproduction="test"))
        if key == "d4":
            assert "/out/d1.patch" in prompt
            result = await handle(
                dict(
                    kind="bash",
                    command="grep d1 /out/d1.patch && grep d2 /out/d2.patch && echo base-d1-d2 >name",
                )
            )
            assert result["exit"] == 0
        else:
            await handle(dict(kind="bash", command=f"echo base-{key} >name"))
        return "done"

    async def run():
        lab = Lab(config, tmp_path / "runs", execute)
        with pytest.raises(ValueError, match="独立验收"):
            lab.start(launch(reviewers=0))
        rec = lab.start(launch())
        await lab.active[rec["id"]].task
        assert rec.get("integration") == "d5", [
            (a["id"], a.get("error"), a.get("decisions")) for a in rec["agents"]
        ]
        stored = lab.root / rec["id"] / "d5" / "work"
        assert not (stored / "name").exists()
        assert repo.git(stored, "show", "HEAD:name", binary=True) == b"base-d1-d2\n"
        replay = lab.start(launch(), {"run": rec["id"], "agent": "d4"})
        await lab.active[replay["id"]].task
        assert replay["agents"][0]["verdict"] == "pass"

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["partial", "uncertain", "rejected", "regression", "thread"])
def test_unverified_combination_cannot_be_delivered(tmp_path, failure):
    config = project(tmp_path)
    # Each candidate works alone. Their combination can violate a global check.
    if failure == "regression":
        config.projects["sample"].checks["interaction"] = "test ! -f d1 || test ! -f d2"
    original = repo.revision(config.projects["sample"].repo)

    async def execute(settings, directory, prompt, review, handle, event, *, lead=False, resume=None):
        key = directory.name
        event("thread", key if failure == "thread" else resume or key)
        if lead:
            if not resume:
                for i in [1, 2]:
                    await handle(dict(kind="dispatch", goal="development " + str(i)))
                return "waiting"
            if failure == "thread":
                return "lost thread"
            status = await handle(dict(kind="list"))
            if len(status["tasks"]) == 2 and not any(a["running"] for a in status["tasks"]):
                combined = await handle(dict(kind="integrate", tasks=["d1", "d2"]))
                assert combined["id"] == "d3"
                if failure != "partial":
                    await handle(dict(kind="verify", task="d3"))
                    await handle(dict(kind="verify", task="d3"))
            return "done"
        if review:
            await handle(dict(kind="bash", command="cat name"))
            verdict = (
                {"uncertain": "uncertain", "rejected": "reject"}.get(failure, "pass")
                if key == "r3"
                else "pass"
            )
            return json.dumps(dict(verdict=verdict, summary="test", reproduction="test"))
        await handle(dict(kind="bash", command=f"echo test >{key}"))
        return "done"

    async def run():
        lab = Lab(config, tmp_path / "runs", execute)
        spec = launch(reviewers=2)
        rec = lab.start(spec)
        await lab.active[rec["id"]].task
        assert rec["state"] == "failed" and "integration" not in rec
        assert repo.revision(config.projects["sample"].repo) == original
        assert not any(a["state"] in ("running", "waiting") for a in rec["agents"])
        rows = [a for a in rec["agents"] if a.get("integrated")]
        if failure == "thread":
            assert any("线程" in a.get("error", "") for a in rec["agents"])
        elif failure == "partial":
            assert not rows and any(
                a.get("candidate") and a["role"] == "integration" for a in rec["agents"]
            )
        else:
            assert len(rows) == 1 and rows[0]["verdict"] == (
                "uncertain" if failure == "uncertain" else "reject"
            )
        saved = Lab(config, lab.root, execute)
        assert saved.start(spec)["id"] == rec["id"] and not saved.active

    asyncio.run(run())


@pytest.mark.parametrize("outcome", ["uncertain", "failed", "reject"])
def test_explicit_integrated_recheck_preserves_original_decision(tmp_path, outcome):
    async def execute(settings, directory, prompt, review, handle, event, *, lead=False, resume=None):
        key = directory.name
        event("thread", resume or key)
        if lead:
            if ready := (await handle(dict(kind="list")))["deliverable"]:
                result = await handle(dict(kind="deliver", task=ready[0]))
                assert result["task"] == ready[0]
                return "wait"
            if key == "l1":
                return str(await handle(dict(kind="dispatch", goal="one")))
            assert (await handle(dict(kind="integrate", tasks=["d1"])))["id"] == "d2"
            return str(await handle(dict(kind="verify", task="d2")))
        if review:
            await handle(dict(kind="bash", command="grep changed name"))
            if key == "r2" and outcome == "failed":
                raise RuntimeError("connection lost")
            verdict = outcome if key == "r2" else "pass"
            return json.dumps(dict(verdict=verdict, summary="tested", reproduction="example"))
        await handle(dict(kind="bash", command="echo changed >>name"))
        return "done"

    async def run():
        lab = Lab(project(tmp_path), tmp_path / "runs", execute)
        rec = lab.start(launch())
        await lab.active[rec["id"]].task
        reviews = [a for a in rec["agents"] if a.get("integrated")]
        if outcome == "reject":
            assert len(reviews) == 1 and "integration" not in rec
        else:
            first, second = reviews
            assert first["sha"] == second["sha"] and second["id"] == "r2x2"
            assert second["recheck"] and rec["integration"] == "d2"
            assert lab.deliveries["sample"].head() == second["sha"]

    asyncio.run(run())


@pytest.mark.parametrize("archived", [True, False])
def test_lost_forward_before_first_commit(tmp_path, archived):
    from kernel_lab import pods

    async def execute(settings, directory, prompt, review, handle, event, *, lead=False, resume=None):
        key = directory.name
        event("thread", resume or key)
        if lead:
            assign = dict(kind="dispatch", goal="one")
            if key == "l1":
                return str(await handle(assign))
            if key == "l2":
                state = await handle(dict(kind="list"))
                assert bool(state["unfinished"]) == archived
                if archived:
                    assert "error" in await handle(assign)
                    return str(await handle(dict(kind="retry", task="d1")))
                return str(await handle(assign))
            return "done"
        if key == "d1":
            if archived:
                path = directory.parent / "threads/2026/12/25/rollout-test-d1.jsonl"
                path.parent.mkdir(parents=True)
                path.write_text(json.dumps(dict(type="session_meta", payload=dict(id=key))))
            forward = asyncio.Event()
            forward.set()
            await pods.watch_forward(forward, asyncio.sleep(5))
        await handle(dict(kind="bash", command="cat name"))
        return "done"

    async def run():
        lab = Lab(project(tmp_path), tmp_path / "runs", execute)
        rec = lab.start(launch())
        await lab.active[rec["id"]].task
        first, second = [a for a in rec["agents"] if a["role"] == "dev"]
        assert first["state"] == "interrupted"
        assert second["state"] == "completed" and second["base"] == rec["base"]
        assert second["id"] == ("d1v2" if archived else "d2")
        assert second.get("resumed_thread") == ("d1" if archived else None)

    asyncio.run(run())


def test_drain_no_new_dispatch_and_one_slot_is_sufficient(tmp_path):
    config = project(tmp_path)
    config.max_agents = 1
    started = asyncio.Event()
    resume_worker = asyncio.Event()

    async def execute(settings, directory, prompt, review, handle, event, *, lead=False, resume=None):
        event("thread", directory.name)
        if lead:
            assert "task" in await handle(dict(kind="dispatch", goal="independent"))
            return "wait"
        assert not review
        started.set()
        await resume_worker.wait()
        assert "error" in await handle(dict(kind="bash", command="exit 1"))
        return "draining"

    async def run():
        lab = Lab(config, tmp_path / "runs", execute)
        rec = lab.start(launch(developers=1))
        async with asyncio.timeout(5):
            await started.wait()
            lab.drain(rec["id"])
            resume_worker.set()
            await lab.active[rec["id"]].task
        assert rec["state"] == "drained" and [a["id"] for a in rec["agents"]] == ["l1", "d1"]
        assert not lab.agents.locked()

    asyncio.run(run())


def test_resumed_lead_usage_preserves_native_totals_and_charges_only_delta(tmp_path):
    from kernel_lab.coordinator import account_lead_usage
    from kernel_lab.records import summary

    def row(role, key, thread, n):
        return dict(
            role=role,
            id=key,
            name=key,
            commands=[],
            state="completed",
            thread=thread,
            usage={"input_tokens": n, "output_tokens": n // 10, "cached_input_tokens": n // 2},
        )

    agents = [
        row("lead", "l1", "thread", 120),
        row("dev", "d1", "worker", 70),
        row("lead", "l2", "thread", 190),
        row("lead", "l3", "thread", 240),
    ]
    folder = tmp_path / "runs" / "run"
    folder.mkdir(parents=True)
    record = folder / "record.json"
    record.write_text(json.dumps(dict(id="run", state="completed", agents=agents)))
    original = record.read_bytes()
    data = Lab(project(tmp_path), folder.parent).records["run"]
    account_lead_usage(data["agents"])
    assert record.read_bytes() == original
    assert data["agents"][2]["total_usage"] == agents[2]["usage"]
    assert data["agents"][2]["usage"] == {
        "input_tokens": 70,
        "output_tokens": 7,
        "cached_input_tokens": 35,
    }
    assert [a["usage"]["input_tokens"] for a in summary(data)["agents"]] == [120, 70, 70, 50]


@pytest.mark.parametrize("expanded", ["pass", "reject", "running"])
def test_lead_can_coordinate_during_review_and_choose_an_earlier_pass(tmp_path, expanded):
    """A slow review cannot block the lead, and a later combination cannot overwrite an approval."""
    lab = None
    checking = asyncio.Event()
    release = asyncio.Event()
    retained = asyncio.Event()
    expanding = asyncio.Event()

    async def execute(settings, directory, prompt, review, handle, event, *, lead=False, resume=None):
        key = directory.name
        event("thread", resume or key)

        async def call(kind, **args):
            value = await handle(dict(kind=kind, **args))
            assert "error" not in value, value
            return value

        if lead:
            status = await call("list")
            store = lab.deliveries["sample"]
            assert store.head() is None
            if key == "l1":
                for name in ("small", "slow"):
                    await call("dispatch", goal=name)
            elif key == "l2":
                assert (await call("integrate", tasks=["d1"]))["id"] == "d3"
                for invalid in ("d1", "d3", "d99"):
                    assert "error" in await handle(dict(kind="deliver", task=invalid))
                await call("verify", task="d3")
            elif key == "l3":
                # d2 finished while r3 is blocked. We can still dispatch and integrate.
                assert checking.is_set() and not release.is_set()
                assert status["available"] == 2 and not status["deliverable"]
                assert (await call("integrate", tasks=["d1", "d2"]))["id"] == "d4"
                assert "error" in await handle(dict(kind="verify", task="d4"))
                assert "error" in await handle(dict(kind="deliver", task="d3"))
                assert (await call("dispatch", goal="more"))["task"] == "d5"
                release.set()
            elif not retained.is_set():
                assert status["deliverable"] == ["d3"]
                update = json.loads(prompt.split("\n", 1)[1])
                assert (
                    update["delivery_coverage"]
                    == status["delivery_coverage"]
                    == {"d3": {"includes": ["d1"], "accepted_not_included": ["d2"]}}
                )
                assert (await call("inspect", task="d5"))["running"]
                await call("verify", task="d4")
                retained.set()
            elif expanded == "running" or not any(a["running"] for a in status["tasks"]):
                if expanded == "running":
                    assert expanding.is_set() and (await call("inspect", task="d4"))["running"]
                assert status["deliverable"] == (["d3", "d4"] if expanded == "pass" else ["d3"])
                coverage = status["delivery_coverage"]
                assert list(coverage) == status["deliverable"]
                assert coverage["d3"]["accepted_not_included"] == ["d2", "d5"]
                if expanded == "pass":
                    assert coverage["d4"] == {"includes": ["d1", "d2"], "accepted_not_included": ["d5"]}
                if expanded == "reject":
                    assert "error" in await handle(dict(kind="deliver", task="d4"))
                chosen = await call("deliver", task="d3")
                assert chosen["sha"] == store.head()
                assert "error" in await handle(dict(kind="deliver", task="d4"))
                assert "error" in await handle(dict(kind="dispatch", goal="late"))
            return "wait"
        if review:
            if key == "r3":
                checking.set()
                await release.wait()
            if key == "r4" and expanded == "running":
                expanding.set()
                await asyncio.Event().wait()  # Only explicit delivery can end this review.
            assert (await call("bash", command="ls"))["exit"] == 0
            verdict = expanded if key == "r4" else "pass"
            return json.dumps(dict(verdict=verdict, summary="inspected", reproduction="ls"))
        if key == "d2":
            await checking.wait()
        if key == "d5":
            await retained.wait()
            if expanded == "running":
                await expanding.wait()
        assert (await call("bash", command=f"echo {key} >{key}"))["exit"] == 0
        return "done"

    async def run():
        nonlocal lab
        lab = Lab(project(tmp_path), tmp_path / "runs", execute)
        record = lab.start(launch(developers=2, reviewers=2))
        await asyncio.wait_for(lab.active[record["id"]].task, 20)
        rows = {a["id"]: a for a in record["agents"]}
        assert record.get("integration") == "d3", [a.get("error") for a in rows.values()]
        assert rows["r5"]["verdict"] == "pass"
        if expanded == "running":
            assert rows["r4"]["state"] == "interrupted" and not rows["r4"].get("verdict")
        else:
            assert rows["r4"]["verdict"] == expanded
        assert rows["r3"]["ended"] < rows["d5"]["ended"]
        assert rows["r2"]["ended"] < rows["r3"]["ended"]
        assert lab.deliveries["sample"].head() == rows["d3"]["candidate"]["sha"]
        assert rows["d4"]["candidate"]["sha"] != record["publication"]["sha"]

    asyncio.run(run())


def test_approval_alone_never_publishes_and_keeps_the_patch(tmp_path):
    cfg = project(tmp_path)

    async def execute(settings, directory, prompt, review, handle, event, *, lead=False, resume=None):
        key = directory.name
        event("thread", resume or key)
        if lead:
            if key == "l1":
                await handle(dict(kind="dispatch", goal="one"))
            elif key == "l2":
                merged = await handle(dict(kind="integrate", tasks=["d1"]))
                await handle(dict(kind="verify", task=merged["id"]))
            else:
                assert (await handle(dict(kind="list")))["deliverable"] == ["d2"]
                return "defer"
            return "wait"
        if review:
            await handle(dict(kind="bash", command="grep fixed name"))
            return json.dumps(dict(verdict="pass", summary="ok", reproduction="grep fixed name"))
        await handle(dict(kind="bash", command="echo fixed >> name"))
        return "done"

    async def run():
        root = tmp_path / "runs"
        lab = Lab(cfg, root, execute)
        rec = lab.start(launch())
        await lab.active[rec["id"]].task
        assert rec["agents"][-1].get("answer") == "defer"
        assert "publication" not in rec and "integration" not in rec
        restored = Lab(cfg, root, execute)
        store = restored.deliveries["sample"]
        assert store.head() is None
        saved = restored.records[rec["id"]]
        tip = store.verified(saved, "d2")
        assert tip == next(a["sha"] for a in saved["agents"] if a["id"] == "r2")
        (root / rec["id"] / "d2" / "change.patch").write_text("damaged")
        with pytest.raises(ValueError, match="补丁"):
            store.stage(saved, "d2")
        assert store.head() is None

    asyncio.run(run())


@pytest.mark.parametrize("retry", ["retry", "dispatch", "refusal"])
def test_lead_may_resume_an_unstarted_connection(tmp_path, retry):
    async def execute(settings, directory, prompt, review, handle, event, *, lead=False, resume=None):
        key = directory.name
        if lead:
            event("thread", resume or key)
            req = dict(kind="dispatch", goal="same goal")
            if key == "l1":
                return str(await handle(req))
            if key == "l2":
                status = await handle(dict(kind="list"))
                if retry == "refusal":
                    assert not status["unfinished"]
                    assert "error" in await handle(req)
                    assert "error" in await handle(dict(kind="retry", task="d1"))
                else:
                    assert status["unfinished"][0]["redispatchable"]
                    repeated = await handle(
                        req if retry == "dispatch" else dict(kind="retry", task="d1")
                    )
                    assert "error" not in repeated
            return "done"
        if key == "d1":
            if retry == "refusal":
                raise RuntimeError("provider refused")
            raise ConnectionError("network down")
        assert key == "d1v2" and not resume and "same goal" in prompt
        event("thread", key)
        await handle(dict(kind="bash", command="cat name"))
        return "done"

    async def run():
        lab = Lab(project(tmp_path), tmp_path / "runs", execute)
        rec = lab.start(launch())
        await lab.active[rec["id"]].task
        rows = {a["id"]: a for a in rec["agents"]}
        assert rows["l2"]["state"] == "completed", rows["l2"].get("error")
        if retry == "refusal":
            assert rows["d1"]["state"] == "failed" and "d1v2" not in rows
        else:
            assert rows["d1"]["redispatchable"] and rows["d1v2"]["state"] == "completed"
            assert rows["d1v2"]["restarted_from"] == "d1"

    asyncio.run(run())


@pytest.mark.parametrize("defer_to_next_round", [False, True])
def test_review_when_requested_without_repeating_development(tmp_path, monkeypatch, defer_to_next_round):
    from kernel_lab import context

    cfg = project(tmp_path)
    root = tmp_path / "runs"
    actors, inspected = [], []
    original = context.change_scope

    def measure(*args):
        inspected.append(args)
        return original(*args)

    monkeypatch.setattr(context, "change_scope", measure)

    async def execute(settings, directory, prompt, review, handle, event, *, lead=False, resume=None):
        key = directory.name
        event("thread", resume or key)

        async def call(kind, **kwargs):
            result = await handle(dict(kind=kind, **kwargs))
            assert "error" not in result, result
            return result

        if not lead:
            actors.append(key)
            result = await call("bash", command="grep saved name" if review else "echo saved >>name")
            assert result["exit"] == 0
            if review:
                return json.dumps(dict(verdict="pass", summary="ok", reproduction="grep saved name"))
            return "saved"

        status = await call("list")
        assert not inspected  # listing and wakeups must never diff the checkout
        if status["deliverable"]:
            await call("deliver", task=status["deliverable"][0])
        elif not status["tasks"] and not status["unfinished"]:
            for count in [True, -1, 2, 1.0]:
                assert "error" in await handle(dict(kind="dispatch", goal="fix", reviewers=count))
            result = await call("dispatch", goal="fix", reviewers=0)
            assert result["task"] == "d1"
            assert "error" in await handle(dict(kind="dispatch", goal="fix"))
            assert [item["id"] for item in (await call("list"))["tasks"]] == ["d1"]
        else:
            [item] = status["tasks"] or status["unfinished"]
            if not item.get("review"):
                assert actors == ["d1"] and item["sha"]
                assert {"files", "stat", "changes", "repair_history", "diff"}.isdisjoint(item)
                assert "error" in await handle(dict(kind="integrate", tasks=["d1"]))
                assert "error" in await handle(dict(kind="deliver", task="d1"))
                assert "error" in await handle(dict(kind="verify", task="d1", reviewers=0))
                if defer_to_next_round and not status["unfinished"]:
                    return "defer"
                assert (await call("verify", task="d1", reviewers=1))["sha"] == item["sha"]
                assert "error" in await handle(dict(kind="verify", task="d1"))
            else:
                assert item["review"]["verdict"] == "pass"
                merged = await call("integrate", tasks=["d1"])
                assert "error" in await handle(dict(kind="verify", task=merged["id"], reviewers=0))
                await call("verify", task=merged["id"])
        return "done"

    async def run():
        lab = Lab(cfg, root, execute)
        record = lab.start(launch(developers=2))
        await lab.active[record["id"]].task
        if defer_to_next_round:
            assert not record.get("integration") and actors == ["d1"]
            lab = Lab(cfg, root, execute)
            record = lab.continue_rejected(record["id"], uuid4())
            await lab.active[record["id"]].task
        assert record.get("integration") == "d2", [(a["id"], a.get("error")) for a in record["agents"]]
        assert actors == ["d1", "r1", "r2"]
        assert not inspected

    asyncio.run(run())
