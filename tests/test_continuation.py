"""Exercise the lead capability with real Git, sandbox work and per-round records."""

import asyncio
import json
from uuid import uuid4

import pytest

from kernel_lab import feedback, pods, repo
from kernel_lab.config import Launch, Settings
from kernel_lab.runtime import Lab


def settings(tmp_path):
    source = tmp_path / "repo"
    source.mkdir()
    repo.git(source, "init", "-qb", "main")
    (source / "name").write_text("base\n")
    repo.git(source, "add", ".")
    repo.git(source, "commit", "-qm", "base")
    return Settings(
        projects={
            "p": dict(name="Case", repo=source, brief="fixture", checks={"smoke": "grep base name"})
        }
    )


def launch():
    return Launch(
        request_id=uuid4(), project="p", coordinated=True, goal="improvements", developers=2, reviewers=2
    )


def test_selective_resume_after_delivery_and_defer_across_rounds(tmp_path):
    cfg = settings(tmp_path)
    root = tmp_path / "runs"
    seen = []
    first = None
    session_ids = {}
    original_heads = {}
    review_ids = set()
    errors = []

    async def execute(settings, directory, prompt, review, handle, event, *, lead=False, resume=None):
        key = directory.name
        number = round_number
        tid = resume or uuid4().hex
        event("thread", tid)

        async def call(kind, **kwargs):
            result = await handle(dict(kind=kind, **kwargs))
            assert "error" not in result, result
            return result

        async def sh(command):
            result = await call("bash", command=command)
            assert result["exit"] == 0, result

        if lead:
            status = await call("list")
            if ready := status["deliverable"]:
                result = await handle(dict(kind="deliver", task=ready[0]))
                assert result["task"] == ready[0]
                return "wait"
            old = {t["id"] for t in status["unfinished"]}
            if not resume:
                seen.append((number, old))
                if number == 1:
                    assert not old and not status["previous_delivery"]
                    await call("dispatch", goal="reference")
                elif number == 2:
                    assert "round two" in prompt
                    assert old == {"d2v2", "d3v2"} and status["previous_delivery"] == "d4"
                    assert (await call("inspect", task="d4"))["review"]["verdict"] == "pass"
                    assert "error" in await handle(dict(kind="integrate", tasks=["d4"]))
                    d = await call("inspect", task="d2v2")
                    assert (
                        d["run"] == first["id"]
                        and "d2v2" in d["diff"]
                        and d["review"]["reproduction"] == "repro r2v2"
                    )
                    for bad in ["d1", "d2", "d2v1", "d4", "../test"]:
                        assert "error" in await handle(dict(kind="retry", task=bad))
                    assert (await call("retry", task="d2v2", direction="test endpoints"))[
                        "next"
                    ] == "d2v3"
                    assert "error" in await handle(dict(kind="retry", task="d2v2"))
                elif number == 3:
                    assert old == {"d3v2"} and status["previous_delivery"] == "d5"
                    assert (await call("retry", task="d3v2"))["next"] == "d3v3"
                else:
                    assert not old
                return "picked"
            if any(a["running"] for a in status["tasks"]):
                return "wait"
            if number == 1 and len(status["tasks"]) == 1:
                for goal in ["left", "right"]:
                    await call("dispatch", goal=goal, sources=["d1"])
                return "wait"
            if number == 1 and status["tasks"][1]["id"] == "d2":
                for target in ("d2", "d3"):
                    await call("retry", task=target)
                return "retry both"
            if number == 2 and status["tasks"][0]["id"] == "d2v3":
                assert "error" in await handle(dict(kind="retry", task="d2v2"))
                await call("retry", task="d2v3")
                return "retry"
            choice = {1: "d1", 2: "d2v4", 3: "d3v3"}[number]
            merged = await call("integrate", tasks=[choice])
            await call("verify", task=merged["id"])
            return "submitted"
        if review:
            assert resume is None and tid not in review_ids
            review_ids.add(tid)
            await sh("test ! -w /work && grep base name && echo " + key + " >/out/repro.txt")
            if key in {"r2v3", "r2v4", "r3v3"}:
                assert "test endpoints" not in prompt
                await sh(f"grep reference /out/d1.patch && grep r{key[1]}v2 /out/review2-repro.txt")
            reject = key in {"r2", "r3", "r2v2", "r3v2", "r2v3"}
            return json.dumps(
                dict(
                    verdict="reject" if reject else "pass",
                    summary="reason " + key,
                    reproduction="repro " + key,
                )
            )
        lane = key[:2]
        if key == "d1":
            await sh("echo reference >ref")
            return "reference"
        if key == lane:
            assert not resume
            session_ids[lane] = tid
        else:
            assert resume == session_ids[lane]
            await sh(f"grep r{key[1]} /out/review1-repro.txt && grep reference /out/d1.patch")
        if key.endswith("v3"):
            assert "你从原始基线出发" not in prompt
            assert ("test endpoints" in prompt) == (key == "d2v3")
            await sh(
                f"grep {lane}v2 {lane} && grep reference ref && grep r{key[1]}v2 /out/review2-repro.txt"
            )
        if key == "d2v4":
            await sh("grep r2v3 /out/review3-repro.txt && grep d2v3 d2")
        await sh(f"echo {key} >> {lane}")
        return key

    async def run():
        nonlocal first, round_number
        lab = Lab(cfg, root, execute)
        first = lab.start(launch())
        await lab.active[first["id"]].task
        assert first.get("integration") == "d4", [(a["id"], a.get("error")) for a in first["agents"]]
        frozen = (root / first["id"] / "record.json").read_bytes()
        for row in first["agents"]:
            if row["id"] in ("d2v2", "d3v2"):
                original_heads[row["lane"]] = row["candidate"]["sha"]
        prior = first
        for number in (2, 3):
            round_number = number
            lab = Lab(cfg, root, execute)
            rid = uuid4()
            record = lab.continue_rejected(prior["id"], rid, "round two" if number == 2 else None)
            assert lab.continue_rejected(prior["id"], rid, record["spec"]["goal"]) is record
            with pytest.raises(ValueError, match="重复派发"):
                lab.continue_rejected(prior["id"], uuid4())
            await lab.active[record["id"]].task
            errors.extend((a["id"], a.get("error")) for a in record["agents"] if a.get("error"))
            assert not errors, errors
            assert record["integration"] == f"d{number + 3}"
            dev = next(a for a in record["agents"] if a["role"] == "dev")
            assert dev["continued_task"] == dict(run=first["id"], task=f"d{number}v2")
            assert dev["sources_run"] == first["id"]
            assert dev["port"]["original"] == original_heads[dev["lane"]]
            tip = next(a for a in prior["agents"] if a["id"] == prior["integration"])
            assert record["base"] == tip["candidate"]["sha"] == dev["port"]["baseline"]
            work = root / record["id"] / dev["id"] / "work"
            assert repo.revision(work, "HEAD^^") == record["base"]
            assert dev["candidate"]["files"] == [dev["lane"]]
            assert dev["resumed_thread"] == session_ids[dev["lane"]]
            assert dev["base"] == repo.revision(root / record["id"] / dev["id"] / "work", "HEAD^")
            assert [v["run"] for v in dev["feedback"]] == [first["id"]] * 2
            assert (root / first["id"] / "record.json").read_bytes() == frozen
            prior = record
        assert lab.continuation_error(record) == "没有可接续的未完成任务"
        replay = lab.start(launch(), {"run": record["id"], "agent": "d3v3"})
        await lab.active[replay["id"]].task
        assert replay["agents"][0]["verdict"] == "pass"
        assert lab.continuation_error(replay)
        round_number = 4
        independent = lab.start(launch())
        await lab.active[independent["id"]].task
        assert independent["base"] == lab.deliveries["p"].head()
        assert seen == [(1, set()), (2, {"d2v2", "d3v2"}), (3, {"d3v2"}), (4, set())]

    round_number = 1
    asyncio.run(run())


@pytest.mark.parametrize("damage", ["probe", "commit", "archive"])
def test_corrupt_task_does_not_start_another_session_or_block_sibling(tmp_path, damage):
    cfg = settings(tmp_path)
    root = tmp_path / "runs"
    invoked = []
    first = None

    async def execute(settings, directory, prompt, review, handle, event, *, lead=False, resume=None):
        key = directory.name
        event("thread", resume or key)
        if lead:
            if not resume:
                for i in (1, 2):
                    if first is None:
                        await handle(dict(kind="dispatch", goal=f"fix {i}"))
                    else:
                        await handle(dict(kind="retry", task=f"d{i}v2"))
            elif not first:
                state = await handle(dict(kind="list"))
                for task in state["tasks"]:
                    if not task["running"] and task["attempt"] == 1:
                        assert "next" in await handle(dict(kind="retry", task=task["id"]))
            return "waiting"
        await handle(
            dict(kind="bash", command=f"echo {key} > /out/repro.txt" if review else f"echo {key} >>name")
        )
        if review:
            return json.dumps(
                dict(verdict="pass" if first else "reject", summary=key, reproduction="repro")
            )
        if first:
            invoked.append(key)
        return "done"

    async def run():
        nonlocal first
        lab = Lab(cfg, root, execute)
        r = lab.start(launch())
        await lab.active[r["id"]].task
        first = r
        old = root / r["id"]
        if damage == "probe":
            (old / "r1v2/out/repro.txt").write_text("changed")
        elif damage == "commit":
            repo.git(old / "d1v2/work", "checkout", "-q", "--detach", "HEAD^")
        else:
            r["settings"]["persistent_threads"] = False
        child = lab.continue_rejected(r["id"], uuid4())
        await lab.active[child["id"]].task
        rows = {a["id"]: a for a in child["agents"]}
        assert rows["d1v3"]["state"] == "failed"
        assert invoked == ([] if damage == "archive" else ["d2v3"])
        if damage != "archive":
            assert rows["r2v3"]["verdict"] == "pass"
        pending = feedback.unfinished(feedback.rounds(child, lab.records))
        assert set(pending) == ({"d1v2", "d2v2"} if damage == "archive" else {"d1v2", "d2v3"})

    asyncio.run(run())


def test_pod_rollout_is_copied_not_shared(tmp_path):
    from kernel_lab import appserver

    old, new = tmp_path / "old", tmp_path / "new"
    file = old / "2026/02/10/rollout-stamp-original.jsonl"
    with pytest.raises(ValueError, match="存档缺失"):
        appserver.restore_thread(old, new, "original")
    file.parent.mkdir(parents=True)
    file.write_text(json.dumps(dict(type="session_meta", payload=dict(id="different"))) + "\n")
    with pytest.raises(ValueError, match="记录不一致"):
        appserver.restore_thread(old, new, "original")
    original = json.dumps(dict(type="session_meta", payload=dict(id="original"))) + "\n"
    file.write_text(original)
    appserver.restore_thread(old, new, "original")
    restored = new / file.relative_to(old)
    assert restored.read_text() == original
    restored.write_text("new turn")
    assert file.read_text() == original


def test_recover_interrupted_turn_and_unreviewed_commit(tmp_path):
    cfg = settings(tmp_path)
    root = tmp_path / "runs"
    old = None

    async def execute(settings, directory, prompt, review, handle, event, *, lead=False, resume=None):
        key = directory.name
        event("thread", resume or key)
        if lead:
            if not resume:
                for i in (1, 2):
                    if old is None:
                        await handle(dict(kind="dispatch", goal=f"fix {i}"))
                    else:
                        await handle(dict(kind="retry", task=f"d{i}"))
            return "wait"
        if not old and (key == "d1" or key == "r2"):
            raise asyncio.CancelledError
        if review:
            await handle(dict(kind="bash", command="cat name"))
            return json.dumps(dict(verdict="pass", summary="ok", reproduction="test"))
        if old:
            assert resume == key[:2] and "退回 1" not in prompt
        await handle(dict(kind="bash", command=f"echo {key} >> name"))
        return key

    async def run():
        nonlocal old
        lab = Lab(cfg, root, execute)
        r = lab.start(launch())
        await lab.active[r["id"]].task
        old = r
        child = lab.continue_rejected(old["id"], uuid4())
        await lab.active[child["id"]].task
        rows = {a["id"]: a for a in child["agents"]}
        assert rows["d1v2"]["base"] == old["base"]
        assert rows["d2v2"]["base"] == next(
            a["candidate"]["sha"] for a in old["agents"] if a["id"] == "d2"
        )
        assert rows["r1v2"]["verdict"] == rows["r2v2"]["verdict"] == "pass"

    asyncio.run(run())


def test_control_plane_continues_only_explicitly_linked_run(tmp_path):
    from fastapi.testclient import TestClient

    from kernel_lab.web import create_app

    cfg = settings(tmp_path)
    root = tmp_path / "runs"
    observed = []

    async def execute(settings, directory, prompt, review, handle, event, *, lead=False, resume=None):
        event("thread", resume or directory.name)
        if lead:
            tasks = await handle(dict(kind="list"))
            if tasks["unfinished"]:
                observed.append((tasks["unfinished"][0]["id"], tasks["remaining_seconds"]))
                return "defer"
            if not resume:
                await handle(dict(kind="dispatch", goal="fix"))
            elif tasks["tasks"][0]["id"] == "d1":
                await handle(dict(kind="retry", task="d1"))
            return "wait"
        if review:
            await handle(dict(kind="bash", command="cat name"))
            return json.dumps(dict(verdict="reject", summary="gap", reproduction="check"))
        await handle(dict(kind="bash", command="echo change >> name"))
        return "fix"

    async def seed():
        lab = Lab(cfg, root, execute)
        old = lab.start(launch())
        await lab.active[old["id"]].task
        return old["id"]

    old = asyncio.run(seed())
    app = create_app(cfg, root, execute=execute)
    with TestClient(app, base_url="http://127.0.0.1") as api:
        api.headers.update({"X-Kernel-Lab": "1"})
        url = f"/api/runs/{old}"
        assert api.get(url).json()["can_continue"]
        payload = {"request_id": str(uuid4()), "goal": "finish the gap", "minutes": 180}
        assert api.post(url + "/continue", json=payload | {"minutes": 0}).status_code == 422
        assert api.post(url + "/continue", json=payload | {"goal": " "}).status_code == 422
        child = api.post(url + "/continue", json=payload).json()
        assert child["continued_from"] == old and child["spec"]["goal"] == "finish the gap"
        assert api.post(url + "/continue", json=payload).json()["id"] == child["id"]
        assert not api.get(url).json()["can_continue"]
        assert api.post(url + "/continue", json={"request_id": str(uuid4())}).status_code == 400

        async def completed():
            if job := app.state.lab.active.get(child["id"]):
                await job.task

        api.portal.call(completed)
        assert api.get("/api/runs/" + child["id"]).json()["can_continue"]
        assert len(observed) == 1 and observed[0][0] == "d1v2"
        assert 10770 <= observed[0][1] <= 10800
        assert child["spec"]["minutes"] == 180
        again = "/api/runs/" + child["id"] + "/continue"
        previous = app.state.lab.records[child["id"]]
        previous["created"] -= 11000
        previous["budget_exhausted"] = True
        assert api.get("/api/runs/" + child["id"]).json()["can_continue"]
        fresh = payload | {"request_id": str(uuid4())}
        grandson = api.post(again, json=fresh).json()
        assert grandson["spec"]["minutes"] == 180 and grandson["continued_from"] == child["id"]
        assert api.post(again, json=fresh | {"minutes": 1}).status_code == 400
        child = grandson
        api.portal.call(completed)
        assert 10770 <= observed[-1][1] <= 10800
        next_url = "/api/runs/" + grandson["id"] + "/continue"
        payload = {"request_id": str(uuid4())}
        untimed = api.post(next_url, json=payload)
        assert "minutes" not in untimed.json()["spec"]
        assert untimed.json()["spec"]["goal"] == "接续上一轮未完成的任务。"
        assert api.post(next_url, json=payload).json()["id"] == untimed.json()["id"]
        assert api.get("/api/runs/" + grandson["id"]).json()["spec"]["goal"] == "finish the gap"
        child = untimed.json()
        api.portal.call(completed)
        assert observed[-1][1] is None


@pytest.mark.parametrize("historical", [False, True])
@pytest.mark.parametrize("rejected", [False, True])
def test_recheck_exact_unfinished_commit(tmp_path, historical, rejected):
    root = tmp_path / "runs"
    initial = None
    developers = []
    reviews = []

    async def execute(settings, directory, prompt, review, handle, event, *, lead=False, resume=None):
        key = directory.name
        event("thread", resume or uuid4().hex)
        if lead:
            info = await handle(dict(kind="list"))
            if ready := info["deliverable"]:
                result = await handle(dict(kind="deliver", task=ready[0]))
                assert result["task"] == ready[0]
                return "wait"
            if initial is None and not resume:
                await handle(dict(kind="dispatch", goal="original goal"))
                return "launch"
            if historical and initial is None:
                return "defer"
            task = (info["unfinished"] or info["tasks"])[0]
            if task["review"]["verdict"] == "uncertain":
                result = await handle(dict(kind="verify", task="d1"))
                assert result["sha"] == task["sha"]
                assert "error" in await handle(dict(kind="verify", task="d1"))
                return "recheck"
            assert "error" in await handle(dict(kind="verify", task=task["id"]))
            if task["review"]["verdict"] == "reject":
                assert "error" in await handle(dict(kind="integrate", tasks=["d1"]))
                assert (await handle(dict(kind="retry", task="d1")))["next"] == "d1v2"
                return "revise"
            merged = await handle(dict(kind="integrate", tasks=[task["id"]]))
            await handle(dict(kind="verify", task=merged["id"]))
            return "check"
        if review:
            reviews.append(key)
            assert resume is None
            result = await handle(dict(kind="bash", command="cat name && echo sample >/out/repro.txt"))
            assert result["exit"] == 0
            if len(reviews) <= 2:
                assert "original goal" in prompt
            verdict = (
                "uncertain"
                if len(reviews) == 1
                else "reject"
                if rejected and len(reviews) == 2
                else "pass"
            )
            return json.dumps(dict(verdict=verdict, summary="check", reproduction="example"))
        developers.append((key, resume))
        if resume:
            assert "退回 1" in prompt
            assert (await handle(dict(kind="bash", command="grep sample /out/review1-repro.txt")))[
                "exit"
            ] == 0
        await handle(dict(kind="bash", command=f"echo {key} >> name"))
        return "develop"

    async def run():
        nonlocal initial
        lab = Lab(settings(tmp_path), root, execute)
        first = lab.start(launch())
        await lab.active[first["id"]].task
        initial = first
        first_dev = next(a for a in first["agents"] if a["id"] == "d1")
        record = first
        if historical:
            frozen = (root / first["id"] / "record.json").read_bytes()
            record = lab.continue_rejected(first["id"], uuid4())
            await lab.active[record["id"]].task
            assert (root / first["id"] / "record.json").read_bytes() == frozen
        assert record.get("integration") == "d2", [(a["id"], a.get("error")) for a in record["agents"]]
        repeat = [a for a in record["agents"] if a.get("recheck")]
        assert len(repeat) == 1 and repeat[0]["sha"] == first_dev["candidate"]["sha"]
        assert repeat[0]["id"] == ("r1" if historical else "r1x2")
        expected = [("d1", None)]
        if rejected:
            expected.append(("d1v2", first_dev["thread"]))
        assert developers == expected
        assert not feedback.unfinished([record, first])

    asyncio.run(run())


def test_drained_team_keeps_only_recorded_rejections():
    review = dict(
        state="skipped",
        verdict="reject",
        assessment="reject",
        probe_hashes={},
        peers=[dict(state="completed", verdict="reject")],
    )
    assert feedback.has_rejection(review)
    for missing in ("probe_hashes", "assessment", "peers", "verdict"):
        assert not feedback.has_rejection({k: v for k, v in review.items() if k != missing})
    assert not feedback.has_rejection(review | {"peers": [dict(state="skipped", verdict="reject")]})
    assert not feedback.has_rejection(review | {"verdict": "pass"})
    assert not feedback.has_rejection(review | {"state": "failed"})


def test_joint_feedback_keeps_commit_identity_when_attachments_are_reordered():
    versions = ["d1", "d2v3"]
    record = {"agents": []}
    for n, sources in enumerate([versions, versions[::-1]], 3):
        record["agents"].append(
            dict(role="integration", id=f"d{n}", sources=sources, candidate={"sha": f"sha{n}"})
        )
        record["agents"].append(
            dict(
                role="review",
                candidate_of=f"d{n}",
                sha=f"sha{n}",
                state="completed",
                verdict="reject",
                ended=n,
            )
        )

    def matches(sources, before=5):
        return [r["sha"] for r in feedback.joint_rejections(record, sources, before=before)]

    assert matches(versions[::-1], before=3) == ["sha3"]
    assert matches(versions) == ["sha3", "sha4"]
    assert matches(["d1", "d2v4"]) == []
    assert matches(["d1", "d2v3", "d2v3"]) == []
    assert record["agents"][0]["sources"] == ["d1", "d2v3"]
    record["agents"][-1]["sha"] = "sha3"
    with pytest.raises(ValueError, match="整合反例与提交不匹配"):
        matches(versions)


def test_integrated_probes_travel_with_sources_and_survive_continuation(tmp_path):
    root = tmp_path / "runs"

    async def execute(settings, directory, prompt, review, handle, event, *, lead=False, resume=None):
        key = directory.name
        event("thread", resume or key)
        if lead:
            if key == "l1":
                status = await handle(dict(kind="list"))
                if status["unfinished"]:
                    return str(await handle(dict(kind="retry", task="d3v2")))
                return str(await handle(dict(kind="dispatch", goal="fix")))
            if key == "l2" and (await handle(dict(kind="list")))["tasks"][0]["id"] == "d1":
                merged = await handle(dict(kind="integrate", tasks=["d1"]))
                return str(await handle(dict(kind="verify", task=merged["id"])))
            if key == "l3":
                return str(await handle(dict(kind="dispatch", goal="coordinate", sources=["d1"])))
            if key == "l4":
                return str(await handle(dict(kind="retry", task="d3")))
            return "done"

        async def sh(command):
            result = await handle(dict(kind="bash", command=command))
            assert result["exit"] == 0, result

        if key.startswith(("d3", "r3")):
            await sh("grep source /out/d1.patch && grep joint /out/review1-repro.txt")
            if key in ("d3", "r3"):
                assert "整合验收退回" in prompt
            if key.endswith("v3"):
                await sh("grep r3 /out/review2-repro.txt && grep r3v2 /out/review3-repro.txt")
        if review:
            await sh("echo joint >/out/repro.txt" if key == "r2" else f"echo {key} >/out/repro.txt")
            reject = key in ("r2", "r3", "r3v2")
            return json.dumps(
                dict(verdict="reject" if reject else "pass", summary=key, reproduction="test")
            )
        await sh(f"echo source-{key} >>name")
        return "changes"

    async def run():
        lab = Lab(settings(tmp_path), root, execute)
        first = lab.start(launch())
        await lab.active[first["id"]].task
        assert not [a for a in first["agents"] if a.get("error")]
        reports = feedback.joint_rejections(first, ["d1"], before=first["ended"])
        assert [r["id"] for r in reports] == ["r2"]
        assert not list(feedback.joint_rejections(first, ["d1", "d3"], before=first["ended"]))
        second = lab.continue_rejected(first["id"], uuid4())
        await lab.active[second["id"]].task
        rows = {x["id"]: x for x in second["agents"]}
        assert [e["review"] for e in rows["d3v3"]["feedback"]] == ["r2", "r3", "r3v2"]
        assert rows["r3v3"]["verdict"] == "pass" and rows["d3v3"]["resumed_thread"] == "d3"

    asyncio.run(run())


@pytest.mark.parametrize("defer", [False, True])
def test_saved_commit_survives_lost_worker_and_keeps_latest_usage(tmp_path, defer):
    root = tmp_path / "runs"
    second = False

    async def execute(settings, directory, prompt, review, handle, event, *, lead=False, resume=None):
        key = directory.name
        event("thread", resume or key)
        if lead:
            info = await handle(dict(kind="list"))
            if not resume and not second:
                return str(await handle(dict(kind="dispatch", goal="fix")))
            if not second and key == "l2":
                assert (await handle(dict(kind="retry", task="d1")))["next"] == "d1v2"
                return "retry"
            if not second and key == "l3":
                assert (await handle(dict(kind="retry", task="d1v2")))["next"] == "d1v3"
                return "revise"
            if not second and key == "l4" or second and not resume:
                if not second:
                    assert info["tasks"][0]["id"] == "d1v3"
                    assert "error" in await handle(dict(kind="retry", task="d1v3"))
                assert [x["id"] for x in info["unfinished"]] == ["d1v2"]
                if defer and not second:
                    return "defer"
                result = await handle(dict(kind="retry", task="d1v2"))
                assert result["next"] == "d1v4"
                assert "error" in await handle(dict(kind="retry", task="d1v2"))
                return "recover"
            assert not info["unfinished"]
            return "done"
        if review:
            await handle(dict(kind="bash", command=f"echo {key} >/out/repro.txt"))
            return json.dumps(
                dict(verdict="pass" if key == "r1v4" else "reject", summary=key, reproduction="test")
            )
        if key == "d1v3":
            event("total_usage", {"input_tokens": 260})
            await handle(dict(kind="bash", command="echo lost > scratch"))
            raise RuntimeError("Pod forwarding interrupted")
        if key == "d1v2":
            event("total_usage", {"input_tokens": 150})
        if key == "d1v4":
            assert resume == "d1"
            check = await handle(
                dict(
                    kind="bash",
                    command="grep d1v2 name && test ! -e scratch && grep r1v2 /out/review2-repro.txt",
                )
            )
            assert check["exit"] == 0
        await handle(dict(kind="bash", command=f"echo {key} >> name"))
        return key

    async def run():
        nonlocal second
        lab = Lab(settings(tmp_path), root, execute)
        old = lab.start(launch())
        await lab.active[old["id"]].task
        record = old
        original = {a["id"]: a for a in old["agents"]}
        assert original["d1v3"]["state"] == "failed" and not original["d1v3"].get("candidate")
        if defer:
            second = True
            record = lab.continue_rejected(old["id"], uuid4())
            await lab.active[record["id"]].task
        rows = {a["id"]: a for a in record["agents"]}
        assert rows["d1v4"]["base"] == original["d1v2"]["candidate"]["sha"]
        assert rows["d1v4"]["prior_usage"] == {"input_tokens": 260}
        assert [f["review"] for f in rows["d1v4"]["feedback"]] == ["r1", "r1v2"]
        assert rows["r1v4"]["verdict"] == "pass"
        assert set(feedback.unfinished([record, old])) == {"d1v4"}

    asyncio.run(run())


def test_two_passes_deliver_one_then_recheck_other_without_development(tmp_path):
    root = tmp_path / "runs"
    developed = []

    async def execute(settings, directory, prompt, review, handle, event, *, lead=False, resume=None):
        event("thread", resume or uuid4().hex)
        key = directory.name
        if lead:
            info = await handle(dict(kind="list"))
            if ready := info["deliverable"]:
                result = await handle(dict(kind="deliver", task=ready[0]))
                assert result["task"] == ready[0]
                return "wait"
            if not info["tasks"]:
                if not info["previous_delivery"]:
                    for goal in ("left", "right"):
                        await handle(dict(kind="dispatch", goal=goal))
                else:
                    assert [a["id"] for a in info["unfinished"]] == ["d2"]
                    assert info["previous_lead_note"] == "wait"
                    assert "已交付 d3 " in info["previous_conclusion"]
                    assert "r3 pass。未完成目标 d2" in info["previous_conclusion"]
                    assert "wait" not in info["previous_conclusion"]
                    assert info["unfinished"][0]["review"]["verdict"] == "pass"
                    assert info["recent_seconds"]["integrated_review"]
                    assert "error" in await handle(dict(kind="integrate", tasks=["d2"]))
                    assert (await handle(dict(kind="verify", task="d2")))["review"] == "r2"
            elif not any(t["running"] for t in info["tasks"]):
                selection = "d2" if info["previous_delivery"] else "d1"
                result = await handle(dict(kind="integrate", tasks=[selection]))
                await handle(dict(kind="verify", task=result["id"]))
            return "wait"
        if review:
            await handle(dict(kind="bash", command="git diff --stat HEAD^"))
            return json.dumps(dict(verdict="pass", summary=key, reproduction="ok"))
        developed.append(key)
        await handle(dict(kind="bash", command=f"echo {key} >{key}"))
        return key

    async def run():
        lab = Lab(settings(tmp_path), root, execute)
        first = lab.start(launch())
        await lab.active[first["id"]].task
        assert first.get("integration") == "d3"
        assert set(feedback.unfinished([first])) == {"d2"}
        second = lab.continue_rejected(first["id"], uuid4())
        await lab.active[second["id"]].task
        assert second.get("integration") == "d4"
        passed = next(x for x in first["agents"] if x["id"] == "d2")
        checked = next(x for x in second["agents"] if x["id"] == "d2")
        assert checked["port"]["original"] == passed["candidate"]["sha"]
        assert checked["candidate"]["sha"] != passed["candidate"]["sha"]
        assert checked["candidate"]["files"] == ["d2"]
        assert checked["base"] == second["spec"]["revision"] == second["base"]
        stored = root / second["id"] / "d4" / "work"
        assert {p.name for p in stored.iterdir()} == {".git"}
        final = tmp_path / "restored"
        repo.branch(stored, final)
        assert (final / "d1").read_text() == "d1\n"
        assert (final / "d2").read_text() == "d2\n"
        assert sorted(developed) == ["d1", "d2"]
        assert not feedback.unfinished([second, first])

    asyncio.run(run())


def test_group_related_work_without_hiding_independent_alternatives():
    pending = {}

    def entry(key, verdict, *sources):
        time = 10 * len(pending)
        dev = dict(candidate={"sha": key}, covers=list(sources), started=time, ended=time + 5)
        pending[key] = ({}, dev, dict(state="completed", verdict=verdict))

    entry("a", "pass")
    entry("b", "pass")
    entry("unrelated", "pass")
    entry("early", "reject", "a", "b")
    assert not feedback.related_versions(pending)
    entry("new_b", "pass", "b")
    entry("combined", "pass", "new_b", "a")
    entry("retry", "reject", "combined")
    assert feedback.related_versions(pending) == {
        "b": "new_b",
        "early": "combined",
        "a": "combined",
        "new_b": "combined",
        "combined": "retry",
    }
    assert "early" in pending and "a" in pending


def test_elapsed_samples_ignore_incomplete_reused_and_parallel_children():
    def row(role, end, **kwargs):
        return dict(role=role, started=0, ended=end, state="completed") | kwargs

    samples = feedback.recent_seconds(
        [
            dict(
                agents=[
                    row("lead", 23),
                    row("dev", 11),
                    row("dev", 15, reused_candidate=True),
                    row("dev", 17, state="interrupted"),
                    row("review", 9, peers=[{}, {}]),
                    row("integration", 8),
                    row("review", None, state="running"),
                ]
            ),
            dict(
                agents=[
                    row("review", 19, integrated=True),
                    row("dev", 20),
                    row("dev", 24),
                    row("dev", 9),
                ]
            ),
        ]
    )
    assert samples == dict(dev=[11, 24, 20], review=[9], integrated_review=[19], integration=[8])


def test_peer_feedback_has_separate_space_and_preserves_errors():
    first = dict(id="a", state="completed", verdict="reject", answer="x" * 2000, reproduction="a1")
    second = dict(id="b", state="completed", verdict="reject", answer="second", reproduction="b2")
    third = dict(id="c", state="failed", verdict="uncertain", error="unavailable")
    review = dict(peers=[first, second, third])
    combined = feedback.combine(review["peers"])
    assert combined["verdict"] == "reject" and "unavailable" in combined["summary"]
    summary = feedback.peer_reports(review)
    assert len(summary[0]["answer"]) == 240
    assert summary[1] == second and summary[2] == third
    assert feedback.peer_reports(review, details=True) == review["peers"]


def test_dedup_preserves_all_original_probe_names_and_distinct_contents():
    old = dict(sha="a", summary="prior", failures="", reproduction="old")
    new = dict(sha="b", summary="now", failures="", reproduction="new")
    history = [
        (old, {"p1-probe.cpp": b"x", "p2-repro.c": b"x"}),
        (new, {"p1-probe.cpp": b"y", "p2-probe.c": b"x"}),
    ]
    files = feedback.attachments(history)
    aliases = json.loads(files["review-files.json"])
    assert len(aliases) == 2 and list(files.values()).count(b"x") == 1
    for i, (_, probes) in enumerate(history, 1):
        for key, data in probes.items():
            original = f"review{i}-{key}"
            assert files[aliases.get(original, original)] == data
    assert "p2-probe.c=/out/review1-p1-probe.cpp" in feedback.message(history)
    assert b"p2-repro.c=/out/review1-p1-probe.cpp" in files["review1-details.txt"]


def test_shipped_combination_does_not_reactivate_failed_predecessor():
    rows = []
    for key, sources, verdict in [
        ("d1", [], "pass"),
        ("d2", [], "pass"),
        ("d3", ["d1", "d2"], "reject"),
        ("d4", ["d2"], "pass"),
        ("d5", ["d1", "d4"], "pass"),
    ]:
        t = 10 * len(rows)
        rows.append(
            dict(
                role="dev",
                state="completed",
                id=key,
                lane=key,
                candidate={"sha": key},
                sources=sources,
                covers=sources,
                started=t,
                ended=t + 2,
            )
        )
        rows.append(
            dict(role="review", state="completed", id="r" + key, candidate_of=key, verdict=verdict)
        )
    rows.append(dict(role="integration", id="d6", sources=["d5"]))
    record = {"agents": rows}
    assert set(feedback.unfinished([record])) == {"d5"}
    record["integration"] = "d6"
    assert not feedback.unfinished([record])
    saved, related = feedback.carryover([record])
    assert set(saved) == {"d3"} and related["d3"] == "d5"


@pytest.mark.parametrize("joint,disconnect", [(False, False), (True, False), (False, True)])
def test_lead_can_switch_developer_with_evidence_but_no_old_solution(tmp_path, joint, disconnect):
    root = tmp_path / "runs"
    cfg = settings(tmp_path)
    old = "d1" if joint else "d1v3"
    new = "d3" if joint or disconnect else "d2"
    expected = ["r2"] if joint else ["r1", "r1v2", "r1v3"]

    async def execute(settings, directory, prompt, review, handle, event, *, lead=False, resume=None):
        key = directory.name
        event("thread", resume or uuid4().hex)

        async def call(kind, **kwargs):
            result = await handle(dict(kind=kind, **kwargs))
            assert "error" not in result, result
            return result

        async def integrate(task):
            merge = await call("integrate", tasks=[task])
            await call("verify", task=merge["id"])

        if lead:
            status = await call("list")
            if ready := status["deliverable"]:
                result = await handle(dict(kind="deliver", task=ready[0]))
                assert result["task"] == ready[0]
                return "wait"
            tasks = status["tasks"]
            if not status["unfinished"] and not status["related_versions"]:
                if not tasks:
                    await call("dispatch", goal="repair this defect")
                    return "start"
                dev = tasks[0]
                assert "changes" not in dev and "repair_history" not in dev
                if dev["id"] == "d1" and not joint:
                    await call("retry", task="d1")
                    return "first revision"
                if key == "l2" or dev["id"] == "d1v2":
                    if joint:
                        assert "error" in await handle(dict(kind="dispatch", redesign_from="d1"))
                        await integrate("d1")
                    else:
                        await call("retry", task="d1v2", direction="old suggestion")
                    return "decision"
                assert dev["id"] == old
                dev = await call("inspect", task=old)
                assert dev["repair_history"]["rejections"] == len(expected)
                if joint:
                    assert dev["repair_history"]["recent"][-1]["integration"] == "d2"
                return "pause this approach"
            assert status["previous_lead_note"] == "pause this approach"
            assert "未交付" in status["previous_conclusion"]
            assert old in status["previous_conclusion"]
            assert ("r2 reject" in status["previous_conclusion"]) == joint
            if not tasks or tasks[-1].get("redispatchable"):
                assert status["unfinished"][0]["id"] == old
                for invalid in (dict(goal="new"), dict(sources=[old])):
                    assert "error" in await handle(dict(kind="dispatch", redesign_from=old, **invalid))
                for stale in ("d1v2", "d42"):
                    assert "error" in await handle(dict(kind="dispatch", redesign_from=stale))
                start = await call("dispatch", redesign_from=old)
                assert start == dict(
                    task="d2" if disconnect and not tasks else new, goal="repair this defect"
                )
                assert "error" in await handle(dict(kind="dispatch", redesign_from=old))
                return "fresh design"
            assert not status["unfinished"] and status["related_versions"][0]["id"] == old
            assert "changes" not in tasks[-1]
            assert (await call("inspect", task=new))["changes"] == dict(
                other=dict(files=1, added=1, removed=0), tests=dict(files=1, added=1, removed=0)
            )
            await integrate(new)
            return "submitted"

        async def sh(command):
            assert (await call("bash", command=command))["exit"] == 0

        if disconnect and key == "d2":
            raise pods.ForwardLost("disconnected")
        if key in (new, "r" + new[1:]):
            assert not resume and "repair this defect" in prompt
            assert "old suggestion" not in prompt
            await sh("! grep old name && test ! -f /out/d1.patch")
            for i, probe in enumerate(expected, 1):
                await sh(f"grep -x {probe} /out/review{i}-repro.txt")
            if not review:
                assert "从本轮交付基线独立设计" in prompt
                await sh("echo fresh >>name && mkdir tests && echo regression >tests/new")
                return "new solution"
        if review:
            reject = key in expected
            await sh("grep base name && test ! -w name")
            if not reject and key != "r1":
                await sh("grep fresh name && grep regression tests/new")
            if reject:
                await sh(f"echo {key} >/out/repro.txt")
            return json.dumps(
                dict(verdict="reject" if reject else "pass", summary=key, reproduction="repro")
            )
        await sh(f"echo old-{key} >>name")
        return "old solution"

    async def run():
        lab = Lab(cfg, root, execute)
        first = lab.start(launch())
        await lab.active[first["id"]].task
        assert not [a.get("error") for a in first["agents"] if a.get("error")]
        path = root / first["id"] / "record.json"
        saved = path.read_bytes()
        lab = Lab(cfg, root, execute)
        second = lab.continue_rejected(first["id"], uuid4(), minutes=180)
        await lab.active[second["id"]].task
        assert second.get("integration"), [(a["id"], a.get("error")) for a in second["agents"]]
        assert path.read_bytes() == saved
        dev = next(a for a in second["agents"] if a["id"] == new)
        assert dev["base"] == first["base"] and not dev.get("resumed_thread")
        assert dev["redesigned_from"] == dict(run=first["id"], task=old)
        assert [r["review"] for r in dev["feedback"]] == expected
        assert not feedback.unfinished([second, first])
        pending, related = feedback.carryover([second, first])
        assert old in pending and related[old] == new

    asyncio.run(run())


def test_redesign_goal_survives_retries_on_either_thread_and_chained_handoffs():
    def dev(lane, version, original=None):
        row = dict(role="dev", lane=lane, id=version, state="completed", candidate=dict(sha=version))
        if original:
            row["redesigned_from"] = dict(task=original)
        return row

    old = dict(agents=[dev("d1", "d1v2"), dev("d2", "d2", "d1v2")])
    new = dict(agents=[dev("d1", "d1v3"), dev("d3", "d3", "d2"), dev("d3", "d3v2", "d2")])
    assert set(feedback.unfinished([new, old])) == {"d3v2"}
    for shipped in ("d3v2", "d2", "d1v3", "d1v2"):
        end = dict(integration="d4", agents=[dict(role="integration", id="d4", sources=[shipped])])
        saved, related = feedback.carryover([end, new, old])
        assert set(saved) == {"d1v3", "d2", "d3v2"} - {shipped}
        assert related == dict.fromkeys(saved, shipped)
        assert not feedback.unfinished([end, new, old])


def test_concurrent_rechecks_respect_single_inflight_slot(tmp_path):
    seen = []

    async def execute(settings, directory, prompt, review, handle, event, *, lead=False, resume=None):
        event("thread", resume or uuid4().hex)
        key = directory.name
        if lead:
            tasks = (await handle(dict(kind="list")))["tasks"]
            if len(tasks) < 3:
                return str(await handle(dict(kind="dispatch", goal=f"work{len(tasks)}")))
            if not seen:
                results = await asyncio.gather(
                    *(handle(dict(kind="verify", task=t["id"])) for t in tasks)
                )
                seen.extend(results)
                assert (await handle(dict(kind="list")))["available"] == 0
            return "done"
        if review:
            await handle(dict(kind="bash", command="cat name"))
            return json.dumps(dict(verdict="uncertain", summary="inconclusive", reproduction="test"))
        await handle(dict(kind="bash", command=f"echo {key} >>name"))
        return "changes"

    async def run():
        lab = Lab(settings(tmp_path), tmp_path / "runs", execute)
        record = lab.start(launch().model_copy(update=dict(developers=1)))
        await lab.active[record["id"]].task
        assert not [a for a in record["agents"] if a.get("error")]
        assert sum("并发已满" in r.get("error", "") for r in seen) == 2
        assert len([a for a in record["agents"] if a.get("recheck")]) == 1

    asyncio.run(run())


def test_first_rejection_can_go_to_new_developer_with_only_accepted_inputs(tmp_path):
    cfg = settings(tmp_path)
    root = tmp_path / "runs"
    calls = []

    async def execute(settings, directory, prompt, review, handle, event, *, lead=False, resume=None):
        key = directory.name
        event("thread", resume or key)

        async def call(kind, **kwargs):
            result = await handle(dict(kind=kind, **kwargs))
            assert "error" not in result, result
            return result

        if lead:
            if key == "l1":
                await call("dispatch", goal="reference")
            elif key == "l2":
                await call("dispatch", goal="combine", sources=["d1"], covers=["d1"])
            elif key == "l3":
                assert (await call("inspect", task="d2"))["review"]["verdict"] == "reject"
                await call("dispatch", redesign_from="d2")
                assert "error" in await handle(dict(kind="dispatch", redesign_from="d2"))
            return "done"

        calls.append(key)
        if key in ("d3", "r3"):
            assert not resume and "reference" in prompt and "combine" in prompt
            assert "d1.patch" in prompt and "d2.patch" not in prompt
            probe = "grep reference /out/d1.patch && grep rejected /out/review1-repro.txt && test ! -f /out/d2.patch && ! grep discarded name"
            assert (await call("bash", command=probe))["exit"] == 0
        if review:
            await call("bash", command="echo rejected >/out/repro.txt")
            return json.dumps(
                dict(verdict="reject" if key == "r2" else "pass", summary=key, reproduction="check")
            )
        line = dict(d1="reference", d2="discarded", d3="reference replacement")[key]
        await call("bash", command=f"echo {line} >>name")
        return "version"

    async def run():
        lab = Lab(cfg, root, execute)
        record = lab.start(launch())
        await lab.active[record["id"]].task
        assert not [a.get("error") for a in record["agents"] if a.get("error")]
        assert calls == ["d1", "r1", "d2", "r2", "d3", "r3"]
        rows = {a["id"]: a for a in record["agents"]}
        assert rows["d3"]["covers"] == rows["d3"]["sources"] == ["d1"]
        assert rows["r3"]["verdict"] == "pass"
        assert rows["r3"]["goal"] == rows["d3"]["goal"] == rows["d2"]["goal"]

    asyncio.run(run())
