"""Delivery is a reviewed Git ref, independent of work selection and model decisions."""

import asyncio
import json
from unittest.mock import patch
from uuid import uuid4

import pytest

from kernel_lab import delivery, feedback, git_cache, repo
from kernel_lab.config import Launch, Settings
from kernel_lab.records import finish_record
from kernel_lab.runtime import Lab


def configuration(tmp_path):
    upstream = tmp_path / "project"
    upstream.mkdir()
    repo.git(upstream, "init", "-qb", "main")
    (upstream / "f").write_text("original\n")
    repo.git(upstream, "add", "f")
    repo.git(upstream, "commit", "-qm", "start")
    return Settings(projects={"sample": dict(name="sample", repo=upstream, brief="project")})


def launch():
    return Launch(
        project="sample", coordinated=True, developers=2, goal="two features", request_id=uuid4()
    )


@pytest.mark.parametrize("resolve", [False, True])
def test_inherited_conflict_returns_to_owner_on_new_delivery(tmp_path, resolve):
    cfg = configuration(tmp_path)
    root = tmp_path / "runs"
    before = repo.revision(cfg.projects["sample"].repo)
    observed = []

    async def execute(settings, directory, prompt, review, handle, event, *, lead=False, resume=None):
        key = directory.name
        event("thread", resume or key)

        async def shell(command):
            result = await handle(dict(kind="bash", command=command))
            assert result["exit"] == 0, result
            return result["output"]

        if lead:
            status = await handle(dict(kind="list"))
            if ready := status["deliverable"]:
                result = await handle(dict(kind="deliver", task=ready[0]))
                assert result["task"] == ready[0]
                return "wait"
            if any(t["running"] for t in status["tasks"]):
                return "wait"
            if not status["tasks"]:
                if not status["delivery_base"]:
                    for goal in ("first", "second"):
                        await handle(dict(kind="dispatch", goal=goal))
                else:
                    assert await shell("cat f") == "first\n"
                    assert status["unfinished"][0]["id"] == "d2"
                    result = await handle(dict(kind="verify", task="d2"))
                    assert "冲突" in result["error"]
                    result = await handle(dict(kind="retry", task="d2"))
                    assert result["next"] == "d2v2"
                return "wait"
            if status["delivery_base"] and not resolve:
                return "defer"
            choice = "d2v2" if status["delivery_base"] else "d1"
            merged = await handle(dict(kind="integrate", tasks=[choice]))
            await handle(dict(kind="verify", task=merged["id"]))
            return "wait"
        if review:
            await shell("cat f")
            if key in ("r2v2", "r4"):
                await shell("grep first /base/f && grep 'first and second' f && grep saved g")
                observed.append(key)
            return json.dumps(dict(verdict="pass", summary="tested", reproduction="cat f"))
        if key == "d1":
            await shell("echo first > f")
        elif key == "d2":
            await shell("echo second > f && echo saved > g")
        else:
            assert resume == "d2" and "解决" in prompt
            await shell("grep '<<<<<<<' f && grep saved g && grep second /out/previous-candidate.patch")
            observed.append(key)
            if resolve:
                await shell("echo 'first and second' > f")
        return "changes"

    async def scenario():
        lab = Lab(cfg, root, execute)
        first = lab.start(launch())
        await lab.active[first["id"]].task
        assert first.get("integration") == "d3", [(a["id"], a.get("error")) for a in first["agents"]]
        tip = lab.deliveries["sample"].head()
        assert tip != before
        assert (
            git_cache.ancestor(lab.deliveries["sample"].path, tip, ["git-" + before], "git-") == before
        )
        frozen = (root / first["id"] / "record.json").read_bytes()
        lab = Lab(cfg, root, execute)
        prior = first["id"]
        if resolve:
            with patch.object(repo, "prepare", side_effect=OSError("out of space")):
                broken = lab.continue_rejected(prior, uuid4())
                await lab.active[broken["id"]].task
            assert broken["state"] == "failed" and not broken["baseline_ready"]
            assert broken["base"] == tip and not broken["agents"]
            prior = broken["id"]
            lab = Lab(cfg, root, execute)
        request = uuid4()
        run = lab.continue_rejected(prior, request)
        await lab.active[run["id"]].task
        assert lab.continue_rejected(prior, request) is run
        assert run["baseline_ready"] and run["baseline_run"] == request.hex
        assert first["publication"]["task"] == "d3"
        assert run["base"] == run["delivery_base"] == tip
        rows = {a["id"]: a for a in run["agents"]}
        assert rows["d2v2"]["port"]["conflicts"] == ["f"]
        assert observed == (["d2v2", "r2v2", "r4"] if resolve else ["d2v2"])
        store = lab.deliveries["sample"]
        if resolve:
            assert store.head() == rows["d4"]["candidate"]["sha"] != tip
            assert repo.git(store.path, "show", delivery.REF + ":f") == "first and second"
            assert repo.git(store.path, "show", delivery.REF + ":g") == "saved"
            with pytest.raises(ValueError, match="已有更新交付"):
                store.advance(tip, tip, run="stale")
            assert not repo.git(store.path, "for-each-ref", delivery.PUBLICATIONS + "stale")
            assert store.head() == rows["d4"]["candidate"]["sha"]
            with pytest.raises(ValueError, match="最新版本"):
                lab.start(launch().model_copy(update={"revision": tip}))
            replay = lab.start(launch(), {"run": first["id"], "agent": "d1"})
            await lab.active[replay["id"]].task
            assert replay["base"] == before and replay["agents"][0]["verdict"] == "pass"
            assert store.head() == rows["d4"]["candidate"]["sha"]
        else:
            assert rows["d2v2"]["state"] == "failed" and "冲突标记" in rows["d2v2"]["error"]
            assert "r2v2" not in rows and store.head() == tip
        assert repo.revision(cfg.projects["sample"].repo) == before
        assert (root / first["id"] / "record.json").read_bytes() == frozen

    asyncio.run(scenario())


def test_repair_history_counts_only_real_attempts_and_group_totals():
    def pair(i):
        return [
            dict(
                role="dev",
                id=f"d1v{i}",
                lane="d1",
                candidate={"stat": f"{i} files"},
                started=1,
                ended=6,
                usage={"input_tokens": 10, "output_tokens": 3, "cached_input_tokens": 9},
            ),
            dict(
                role="review",
                lane="d1",
                candidate_of=f"d1v{i}",
                started=7,
                ended=15,
                state="completed",
                verdict="reject",
                usage={"input_tokens": 20, "output_tokens": 2},
                peers=[
                    dict(verdict="uncertain", answer="incomplete"),
                    dict(verdict="reject", answer=f"case {i}", usage={"input_tokens": 20}),
                ],
            ),
        ]

    previous = dict(agents=sum([pair(i) for i in range(1, 8)], []))
    current = dict(
        agents=[
            dict(role="dev", id="d1v7", lane="d1", reused_candidate=True, usage={"input_tokens": 999}),
            *pair(8),
        ]
    )
    h = feedback.repair_history([current, previous], "d1")
    assert h["attempts"] == h["rejections"] == 8
    assert h["seconds"] == 8 * 13 and h["tokens"] == 8 * 35
    assert len(h["recent"]) == 7 and h["recent"][0]["version"] == "d1v2"
    assert h["recent"][-1] == dict(version="d1v8", stat="8 files", reasons=["case 8"])
    assert len(feedback.repair_history([current, previous], "d1", details=True)["recent"]) == 8
    assert not feedback.repair_history([current, previous], "d2")


def test_restore_uses_only_reviewed_combination_and_keeps_upstream_untouched(tmp_path):
    cfg = configuration(tmp_path)
    root = tmp_path / "runs"
    project = cfg.projects["sample"]
    base = repo.revision(project.repo)
    folder = root / "historical"
    target = folder / "d3"
    repo.checkout(project.repo, target / "work", base)
    (target / "work" / "f").write_text("approved\n")
    c = repo.freeze(target / "work", base, target / "change.patch", "accepted")
    (folder / "project.json").write_text(json.dumps({"repo": str(project.repo)}))
    check = dict(
        id="r3",
        role="review",
        candidate_of="d3",
        integrated=True,
        base=base,
        sha=c["sha"],
        state="completed",
        verdict="pass",
        peers=[dict(state="completed", verdict="pass") for _ in range(3)],
    )
    candidate = dict(id="d3", role="integration", state="completed", candidate=c, sources=["d1", "d2"])
    record = dict(
        id="historical",
        spec={"project": "sample", "coordinated": True},
        state="completed",
        settings=dict(parallel_review=True),
        base=base,
        integration="d3",
        agents=[candidate, check],
    )
    store = delivery.Delivery(root, "sample", project)
    for change in [
        dict(sha=base),
        dict(verdict="uncertain"),
        dict(peers=[]),
        dict(peers=check["peers"][:1]),
        dict(peers=check["peers"][:2]),
        dict(integrated=False),
        dict(state="failed"),
        dict(verdict="reject"),
    ]:
        with pytest.raises(ValueError, match="回执"):
            store.restore([record | dict(agents=[candidate, check | change])])
        assert store.head() is None
    patch = target / "change.patch"
    data = patch.read_bytes()
    patch.write_bytes(data + b"x")
    with pytest.raises(ValueError, match="补丁"):
        store.restore([record])
    patch.write_bytes(data)
    store.restore([record])
    assert store.head() == c["sha"]
    assert delivery.Delivery(root, "other", project).head() is None
    assert repo.revision(project.repo) == base
    assert not repo.git(project.repo, "for-each-ref", delivery.REF)
    assert not repo.git(project.repo, "status", "--porcelain")

    # An identical tip (without this round's publication ref) proves nothing.
    record.pop("integration")
    record.update(state="running", publication=dict(task="d3", sha=c["sha"], expected=None))
    for a in record["agents"]:
        a["commands"] = []
    assert not store.published(record)
    repo.git(store.path, "update-ref", "-d", delivery.REF, c["sha"])
    path = folder / "record.json"
    path.write_text(json.dumps(record))
    store.advance(c["sha"], None, run=record["id"])
    # Crash after the Git transaction but before the second record write.
    recovered = Lab(cfg, root).records["historical"]
    assert recovered["state"] == "completed" and recovered["integration"] == "d3"
    assert "服务中断" in recovered["post_delivery_error"] and "error" not in recovered
    assert Lab(cfg, root).records["historical"] == recovered
    assert json.loads(path.read_bytes()) == recovered
    with pytest.raises(ValueError, match="回执"):
        store.published(record | dict(agents=[candidate, check | dict(verdict="reject")]))
    recovered["error"] = "整轮总时限已到"
    finish_record(recovered, "failed")
    assert recovered["state"] == "completed" and "时限" in recovered["post_delivery_error"]


@pytest.mark.parametrize("include", [False, True])
def test_patch_reference_only_closes_a_goal_if_reviewed_and_shipped(tmp_path, include):
    async def execute(settings, directory, prompt, review, handle, event, *, lead=False, resume=None):
        event("thread", resume or uuid4().hex)
        key = directory.name
        if lead:
            status = await handle(dict(kind="list"))
            if ready := status["deliverable"]:
                assert status["delivery_coverage"][ready[0]] == {
                    "includes": ["d1", "d2"] if include else ["d2"],
                    "accepted_not_included": [] if include else ["d1"],
                }
                result = await handle(dict(kind="deliver", task=ready[0]))
                assert result["task"] == ready[0]
                return "wait"
            if key == "l1":
                return str(await handle(dict(kind="dispatch", goal="create file A")))
            if key == "l2":
                request = dict(kind="dispatch", goal="create file B", sources=["d1"])
                assert "error" in await handle(dict(**request, covers=["d99"]))
                return str(await handle(dict(**request, covers=["d1"] if include else [])))
            result = await handle(dict(kind="integrate", tasks=["d2"]))
            return str(await handle(dict(kind="verify", task=result["id"])))
        if review:
            await handle(dict(kind="bash", command="ls"))
            return json.dumps(dict(verdict="pass", summary="tested", reproduction="ls"))
        command = "echo one >A" if key == "d1" else "test -s /out/d1.patch && echo two >B"
        if key == "d2" and include:
            command += " && echo one >A"
        assert (await handle(dict(kind="bash", command=command)))["exit"] == 0
        return "changes"

    async def run():
        lab = Lab(configuration(tmp_path), tmp_path / "runs", execute)
        record = lab.start(launch())
        await lab.active[record["id"]].task
        assert record.get("integration") == "d3", [(a["id"], a.get("error")) for a in record["agents"]]
        rows = {a["id"]: a for a in record["agents"]}
        assert rows["r2"]["goal"] == rows["d2"]["goal"]
        assert ("create file A" in rows["r3"]["delivery_scope"][0]["goal"]) == include
        tree = repo.git(
            lab.deliveries["sample"].path, "ls-tree", "--name-only", delivery.REF
        ).splitlines()
        assert "B" in tree and ("A" in tree) == include
        assert set(feedback.unfinished([record])) == (set() if include else {"d1"})
        assert bool(lab.continuation_error(record)) == include

    asyncio.run(run())


@pytest.mark.parametrize("outcome", ["advance", "reject", "idle"])
def test_publish_during_development_and_continue_on_exact_approved_tip(tmp_path, outcome):
    running = asyncio.Event()
    released = asyncio.Event()

    async def execute(settings, directory, prompt, review, handle, event, *, lead=False, resume=None):
        event("thread", resume or uuid4().hex)
        key = directory.name
        if lead:

            async def call(kind, **arguments):
                result = await handle(dict(kind=kind, **arguments))
                assert "error" not in result, result
                return result

            status = await call("list")
            if key == "l1":
                assert "error" in await handle(dict(kind="finish"))
                await call("dispatch", goal="first")
                await call("dispatch", goal="second")
            elif key == "l2":
                await asyncio.wait_for(running.wait(), timeout=10)
                version = await call("integrate", tasks=["d1"])
                await call("verify", task=version["id"])
            elif key == "l3":
                try:
                    assert status["deliverable"] == ["d3"]
                    first = await call("publish", task="d3")
                    assert first == await call("publish", task="d3")
                    assert first["sha"] == lab.deliveries["sample"].head()
                    assert not record.get("integration")
                    assert (await call("list"))["published"]["sources"] == ["d1"]
                    assert not released.is_set()
                finally:
                    released.set()
            elif key == "l4":
                assert status["published"]["task"] == "d3"
                assert "error" in await handle(dict(kind="integrate", tasks=["d2"]))
                if outcome != "idle":
                    version = await call("integrate", tasks=["d2", "d1"])
                    assert "error" in await handle(dict(kind="publish", task=version["id"]))
                    await call("verify", task=version["id"])
            else:
                if outcome == "advance":
                    assert status["deliverable"] == ["d4"]
                    await call("publish", task="d4")
                    assert "error" in await handle(dict(kind="publish", task="d3"))
                else:
                    assert not status["deliverable"]
                    assert "error" in await handle(dict(kind="publish", task="d4"))
                await call("finish")
            return "done"
        if review:
            await handle(dict(kind="bash", command="ls"))
            verdict = "reject" if key == "r4" and outcome == "reject" else "pass"
            return json.dumps(dict(verdict=verdict, summary="tested", reproduction="ls"))
        if key == "d2":
            running.set()
            await asyncio.wait_for(released.wait(), timeout=20)
        assert (await handle(dict(kind="bash", command=f"echo ok >{key}")))["exit"] == 0
        return "done"

    lab = Lab(configuration(tmp_path), tmp_path / "runs", execute)
    record = None

    async def run():
        nonlocal record
        record = lab.start(launch())
        await asyncio.wait_for(lab.active[record["id"]].task, timeout=45)
        store = lab.deliveries["sample"]
        assert record["state"] == "completed", [(a["id"], a.get("error")) for a in record["agents"]]
        rows = {a["id"]: a for a in record["agents"]}
        history = record["publications"]
        assert rows["d2"]["started"] <= history[0]["at"] <= rows["d2"]["ended"]
        assert rows["d2"]["state"] == "completed"
        assert [p["task"] for p in history] == (["d3", "d4"] if outcome == "advance" else ["d3"])
        assert store.head() == rows[record["integration"]]["candidate"]["sha"] == history[-1]["sha"]
        assert not any(a.get("error") for a in rows.values() if a["role"] == "lead")
        crash = {key: value for key, value in record.items() if key != "integration"}
        if outcome == "advance":
            repo.git(store.path, "merge-base", "--is-ancestor", history[0]["sha"], store.head())
            crash["publications"] = history[:1]  # CAS succeeded, second receipt write interrupted
        else:
            crash["publication"] = {"sha": "f" * 40, "task": "d99"}  # interrupted before CAS
        assert store.published(crash) == record["integration"]
        assert crash["publications"] == history and crash["publication"] == history[-1]
        assert len([a for a in rows.values() if a.get("candidate_of") == "d3"]) == 1

    asyncio.run(run())


def test_speculative_integration_preserves_pending_two_task_parent(tmp_path):
    project = configuration(tmp_path).projects["sample"]
    root = tmp_path / "runs"
    store = delivery.Delivery(root, "sample", project)
    directory = root / "round"
    base = project.repo
    selected = []
    for key in ("a", "b", "c"):
        work = directory / key / "work"
        work.parent.mkdir(parents=True)
        repo.branch(base, work)
        (work / key).write_text(key)
        repo.git(work, "add", key)
        repo.git(work, "commit", "-qm", key)
        selected.append(dict(id=key, role="dev", candidate=dict(sha=repo.revision(work))))
    record = dict(
        id="round",
        agents=selected.copy(),
        spec=dict(project="sample", coordinated=True),
        base=repo.revision(base),
        publications=[dict(task="a", sources=["a"], sha=selected[0]["candidate"]["sha"])],
    )

    def assemble(key, sources):
        folder = directory / key
        folder.mkdir()
        inputs = store.merge_inputs(record, sources)
        candidate = repo.integrate(base, repo.revision(base), inputs, folder)
        result = dict(
            id=key,
            role="integration",
            state="completed",
            sources=[s["id"] for s in sources],
            candidate=candidate,
        )
        record["agents"].append(result)
        return result

    pending = assemble("two", selected[:2])
    assert not store.approved(record, pending)
    source = directory / "two/work"
    assert store.merge_inputs(record, selected)[0] == (source, pending["candidate"]["sha"])
    assert source not in [
        p for p, _ in store.merge_inputs(record, [selected[0], selected[2], selected[1]])
    ]
    combined = assemble("three", selected)
    assert not store.approved(record, combined)
    record["publications"].append(dict(task="two", sources=["a", "b"], sha=pending["candidate"]["sha"]))
    assert store.extends_tip(record, combined)
    store.check_target(record, "three")
    store.check_target(record, "a")
    stale = dict(combined, id="stale", candidate=selected[-1]["candidate"])
    repo.branch(directory / "c/work", directory / "stale/work")
    record["agents"].append(stale)
    with pytest.raises(ValueError, match="重新整合"):
        store.check_target(record, "stale")
    assert repo.git(directory / "three/work", "rev-parse", "HEAD^1") == pending["candidate"]["sha"]
    assert not store.approved(record, combined)
