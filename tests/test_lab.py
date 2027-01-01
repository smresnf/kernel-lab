import asyncio
import hashlib
import json
import secrets
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from kernel_lab import (
    agent,
    appserver,
    continuation,
    development,
    feedback,
    repo,
    reviews,
    samples,
    sandbox,
    verification,
)
from kernel_lab.acceptance import Acceptance
from kernel_lab.config import Executor, Launch, PodCheck, PodInputs, Pool, Settings
from kernel_lab.records import write
from kernel_lab.runtime import Lab, Run
from kernel_lab.sessions import payload_files, pod_events
from kernel_lab.web import create_app


@pytest.fixture
def configuration(tmp_path):
    r = tmp_path / "project"
    r.mkdir()
    repo.git(r, "init", "-qb", "main")
    (r / "version").write_text("original\n")
    repo.git(r, "add", ".")
    repo.git(r, "commit", "-qm", "initial")
    (r / "version").write_text("local uncommitted edit\n")
    ref = tmp_path / "samples"
    ref.mkdir()
    (ref / "model").write_text("model")
    return Settings(
        projects={
            "x": dict(
                name="Example",
                repo=r,
                brief="Inspect the project",
                resources={"models": ref},
                checks={"regression": "grep fixed version"},
            )
        },
        max_slots=3,
        max_agents=3,
    )


def request(**kwargs):
    return Launch(
        **(dict(request_id=uuid4(), project="x", goal="repair", developers=2, reviewers=2) | kwargs)
    )


async def exercise(settings, directory, prompt, review, handle, event):
    event("thread", uuid4().hex)
    event("usage", {"input_tokens": 12, "output_tokens": 3, "cached_input_tokens": 2})

    async def sh(text):
        x = await handle(dict(kind="bash", command=text))
        assert x["exit"] == 0, x

    if review:
        assert "other agent findings" not in prompt
        await sh(
            "test ! -w /work/version && grep original /base/version && grep fixed version && git diff HEAD^ HEAD"
        )
        return json.dumps({"verdict": "pass", "summary": "tested", "reproduction": "grep fixed version"})
    await handle(dict(kind="focus", note="other agent findings"))
    await sh("grep original version && test ! -w .git && echo fixed >version && sleep .2")
    x = await handle(
        dict(
            kind="parallel",
            commands=[
                "test ! -w /work/version && touch /out/q && sleep .15",
                "test ! -f /out/q && sleep .15",
            ],
        )
    )
    assert all(item["exit"] == 0 for item in x["results"])
    return "done"


@pytest.mark.parametrize("cancel_owner", [False, True])
def test_baseline_cancellation_is_shared_without_restarting(configuration, tmp_path, cancel_owner):
    async def test():
        lab = Lab(configuration, tmp_path / "runs")
        job = Run(
            lab,
            request(),
            configuration.projects["x"],
            dict(replay=None, baseline_run="test", continued_from=None),
            tmp_path,
            tmp_path,
            [],
        )
        started = asyncio.Event()
        done = asyncio.Event()
        calls = []

        async def command(row, *args, **kwargs):
            calls.append(row["id"])
            started.set()
            await done.wait()
            return {"exit": 0}

        job.command = command

        def check(key):
            row = dict(id=key, lane=key, commands=[])
            return job.acceptance.baseline(row, "name", "test", "check")

        owner = asyncio.create_task(check("one"))
        await started.wait()
        peer = asyncio.create_task(check("two"))
        await asyncio.sleep(0)
        cancelled = owner if cancel_owner else peer
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        done.set()
        other = peer if cancel_owner else owner
        result = await asyncio.wait_for(other, 1)
        assert ("error" in result) == cancel_owner
        assert await check("three") == result and calls == ["one"]

    asyncio.run(test())


def test_shared_incomplete_baseline_never_approves_candidates(configuration, tmp_path):
    async def test():
        configuration.projects["x"].checks = {"health": "grep -q fixed version || exit 125"}
        lab = Lab(configuration, tmp_path / "runs", execute=exercise)
        rec = lab.start(request())
        await lab.active[rec["id"]].task
        reviews = [v for v in rec["agents"] if v["role"] == "review"]
        assert len(reviews) == 2 and all(a["verdict"] == "uncertain" for a in reviews)
        assert len([c for a in reviews for c in a["commands"] if c["label"] == "health · base"]) == 1
        assert all(a["checks"][0]["candidate"] == 0 and a["checks"][0]["incomplete"] for a in reviews)

    asyncio.run(test())


def fake_pods(configuration, tmp_path, monkeypatch):
    project = configuration.projects["x"]
    project.pod_development = True
    project.inputs = PodInputs(claim="test", staging=tmp_path)
    configuration.pool = Pool(domain="127.0.0.1:1", key_file=tmp_path / "key", image="dev")
    configuration.executor = Executor(image="dev", kubectl="/bin/kubectl", kubeconfig="/config")

    async def develop(run, row):
        path = run.directory / row["id"]
        work = path / "work"
        repo.branch(run.base, work)
        (work / "version").write_text("fixed")
        row.update(
            thread=uuid4().hex,
            executor={"uid": uuid4().hex},
            candidate=repo.freeze(work, row["base"], path / "change.patch", "change"),
        )

    async def review(name, url, token, model, prompt, event, *, schema):
        assert schema == agent.REVIEW_SCHEMA and "/tests/change.patch" in prompt
        event("thread", uuid4().hex)
        event("item/completed", dict(id="test", command="probe", exitCode=0))
        return json.dumps(dict(verdict="pass", summary="tested", reproduction="probe"))

    @asynccontextmanager
    async def connect(directory):
        yield SimpleNamespace(process=SimpleNamespace(pid=1), develop=review)

    @asynccontextmanager
    async def reviewer(executor, pod):
        yield "url", SimpleNamespace(wait=asyncio.Event().wait), "token"

    monkeypatch.setattr(development, "develop_in_pod", develop)
    monkeypatch.setattr(appserver, "connect", connect)
    monkeypatch.setattr(verification, "reviewer", reviewer)


@pytest.mark.parametrize("staged", [True, False])
@pytest.mark.parametrize("available", [True, False])
def test_autonomous_pod_review_without_fixed_tests(
    configuration, tmp_path, monkeypatch, staged, available
):
    import tarfile

    from kernel_lab import local_inputs, pods, storage
    from kernel_lab.config import Mount

    fake_pods(configuration, tmp_path, monkeypatch)
    p = configuration.projects["x"]
    p.resources, p.checks = {}, {}
    if not staged:
        p.inputs = None
    share = dict(claim="models", uid=str(uuid4()), subpath="NIST/step")
    p.mounts = {"cases": Mount(name="cases", shared=share, target="/samples/step")}
    uids = []

    async def validate(self, project):
        assert project.shared["cases"].subpath == "NIST/step"

    @asynccontextmanager
    async def stage(executor, inputs, bundle, digest, nodes):
        assert not staged and inputs is None
        with tarfile.open(bundle) as tar:
            assert tar.extractfile("work/version").read() == b"fixed"
            assert tar.extractfile("base/version").read() == b"original\n"
            assert not any("/.git/" in name or name.endswith("/.git") for name in tar.getnames())
            assert json.load(tar.extractfile("tests/mounts.json"))["cases"]["target"] == "/samples/step"
        yield "tmp-claim", "node"

    @asynccontextmanager
    async def allocate(settings, ttl, volumes, *, role):
        assert role == "review"
        paths = {v["mountPath"]: v for v in volumes}
        assert set(paths) == {"/work", "/base", "/tests", "/samples/step"}
        assert all(v["readOnly"] for v in volumes)
        assert paths["/samples/step"]["subPath"] == "NIST/step"
        assert paths["/work"]["pvc"]["claimName"] == ("test" if staged else "tmp-claim")
        if not available:
            raise RuntimeError("No review Pod")
        uid = uuid4().hex
        uids.append(uid)
        yield SimpleNamespace(info=dict(uid=uid, sandbox=uid, pod=uid, node="node"))

    async def execute(executor, pod, command, seconds):
        assert "os.ST_RDONLY" in command and pod == uids[-1]
        return dict(exit=0, output="")

    monkeypatch.setattr(storage.Browser, "validate", validate)
    monkeypatch.setattr(local_inputs, "stage", stage)
    monkeypatch.setattr(pods, "allocate", allocate)
    monkeypatch.setattr(verification, "execute", execute)

    async def run():
        lab = Lab(configuration, tmp_path / "runs", execute=lambda *a: pytest.fail("local fallback"))
        replay = None
        for i in range(2):
            rec = lab.start(request(developers=1, reviewers=1), replay)
            await lab.active[rec["id"]].task
            review = rec["agents"][-1]
            assert review["role"] == "review" and review["checks"] == []
            if not available:
                assert review["state"] == "failed" and "No review Pod" in review["error"]
                return
            assert rec["state"] == "completed" and review["verdict"] == "pass", review
            assert review["executor"]["readonly"] and review["executor"]["uid"] == uids[i]
            assert [c["kind"] for c in review["commands"]] == ["pod"]
            folder = lab.root / rec["id"] / review["id"]
            assert "没有固定测试" in (folder / "instruction.txt").read_text()
            assert not (folder / "work").exists()
            replay = {"run": rec["id"], "agent": "d1"}
        assert len(set(uids)) == 2

    asyncio.run(run())


def started(callback):
    uid = uuid4().hex
    info = dict(sandbox=uid, uid=uid, pod=uid)
    callback(info)
    return info


def test_plain_pod_runs_selected_fixed_commands_before_review(configuration, tmp_path, monkeypatch):
    fake_pods(configuration, tmp_path, monkeypatch)
    project = configuration.projects["x"]
    project.inputs, project.resources = None, {}
    project.checks["extra"] = "test -f version"
    tested = []

    async def verify(settings, check, projection, volumes, lane, *, snapshot, on_start, live, **kwargs):
        _, source, base = snapshot
        assert projection is None and volumes == []
        assert (source == base) == (live is None)
        assert check.image == settings.executor.image
        assert "grep fixed version" in check.command and "test -f version" in check.command
        tested.append((source / "version").read_text().strip())
        return dict(exit=int(source == base), output="checked", executor=started(on_start))

    monkeypatch.setattr(verification, "run", verify)

    async def run():
        lab = Lab(configuration, tmp_path / "runs", execute=lambda *a: pytest.fail("local fallback"))
        rec = lab.start(request(developers=1, reviewers=1))
        await lab.active[rec["id"]].task
        review = rec["agents"][-1]
        assert rec["state"] == "completed" and review["verdict"] == "pass", review
        assert tested == ["original", "fixed"]
        assert [c["kind"] for c in review["commands"]] == ["verify", "verify", "pod"]
        assert review["checks"][0]["base"] == 1 and review["checks"][0]["candidate"] == 0
        assert project.pod_check is None

    asyncio.run(run())


def test_round_timeout_during_input_staging_removes_projection(configuration, tmp_path, monkeypatch):
    from threading import Event

    from kernel_lab import runtime

    fake_pods(configuration, tmp_path, monkeypatch)
    projection = runtime.Projection

    async def run():
        loop = asyncio.get_running_loop()
        staged = asyncio.Event()
        release = Event()

        def prepare(*args):
            inputs = projection(*args)
            loop.call_soon_threadsafe(staged.set)
            assert release.wait(5)
            return inputs

        monkeypatch.setattr(runtime, "Projection", prepare)
        lab = Lab(configuration, tmp_path / "runs", exercise)
        rec = lab.start(request(minutes=1))
        job = lab.active[rec["id"]]
        async with asyncio.timeout(5):
            await staged.wait()
            job.timeout.reschedule(loop.time())
            loop.call_soon(release.set)
            await job.task
        assert rec["budget_exhausted"] and not rec["agents"]
        assert not (tmp_path / rec["id"]).exists()

    asyncio.run(run())


@pytest.mark.parametrize("suite", [None, "common", "distinct"])
@pytest.mark.parametrize("mutable", [False, True])
def test_verification_baseline_shares_only_equal_inputs(
    configuration, tmp_path, monkeypatch, suite, mutable
):
    p = configuration.projects["x"]
    if not mutable:
        p.resources = {}
    fake_pods(configuration, tmp_path, monkeypatch)
    p.pod_check = PodCheck(
        command="build",
        image="tools",
        suites={"common": "run all", "distinct": "probe"},
        lane_suites=["distinct"],
    )
    calls = []

    alive = set()

    async def run(settings, check, projection, volumes, candidate, **kw):
        data = (
            projection.root.parent / volumes[0]["subPath"].removeprefix("inputs/") / "version"
        ).read_bytes()
        calls.append((data.strip(), candidate))
        assert "cache_dir" not in kw
        assert "grep fixed version" in check.command
        info = started(kw["on_start"])
        if kw["live"]:
            assert b"+fixed" in kw["patch"]
            alive.add(info["uid"])
            kw["live"].callback(alive.remove, info["uid"])
        await asyncio.sleep(0.1)
        return dict(executor=info, exit=0, output="ok")

    original = Acceptance.pod_review

    async def review(self, row, result):
        assert row["executor"]["uid"] in alive
        assert (self.run.directory / row["id"] / f"cmd-{len(row['commands'])}.json").is_file()
        return await original(self, row, result)

    monkeypatch.setattr(Acceptance, "pod_review", review)
    monkeypatch.setattr(verification, "run", run)

    async def verify():
        lab = Lab(configuration, tmp_path / "runs", execute=exercise)
        rec = lab.start(request(check_suite=suite))
        await lab.active[rec["id"]].task
        assert all(a["verdict"] == "pass" for a in rec["agents"] if a["role"] == "review")
        assert not alive and rec["state"] == "completed", rec
        actual = sorted(k for version, k in calls if version == b"original")
        if suite == "distinct":
            assert actual == ["d1", "d2"]
        else:
            assert actual == ["base"]
        assert sorted(k for version, k in calls if version == b"fixed") == ["d1", "d2"]

    asyncio.run(verify())


def test_default_task_has_one_developer_and_one_independent_review(configuration, tmp_path):
    async def run():
        lab = Lab(configuration, tmp_path / "runs", execute=exercise)
        spec = Launch(request_id=uuid4(), project="x", goal="repair")
        record = lab.start(spec)
        await lab.active[record["id"]].task
        assert record["state"] == "completed"
        assert spec.developers == spec.reviewers == 1
        developer, reviewer = record["agents"]
        assert (developer["role"], reviewer["role"]) == ("dev", "review")
        assert developer["thread"] != reviewer["thread"]
        assert reviewer["candidate_of"] == developer["id"]
        assert reviewer["sha"] == developer["candidate"]["sha"]
        assert reviewer["verdict"] == "pass"
        await lab.close()

    asyncio.run(run())


def test_parallel_isolation_review_and_replay(configuration, tmp_path):
    async def run():
        lab = Lab(configuration, tmp_path / "runs", execute=exercise)
        spec = request()
        rec = lab.start(spec)
        assert lab.start(spec) is rec
        with pytest.raises(ValueError):
            lab.start(spec.model_copy(update={"goal": "other"}))
        await lab.active[rec["id"]].task
        assert rec["state"] == "completed", rec
        assert len(rec["agents"]) == 4
        d1, d2, r1, r2 = rec["agents"]
        assert d1["started"] < d2["ended"] and d2["started"] < d1["ended"]
        assert d1["thread"] != d2["thread"]
        for r in [r1, r2]:
            assert r["verdict"] == "pass"
            assert r["checks"] == [dict(name="regression", base=1, candidate=0)]
        original = configuration.projects["x"].repo
        assert (original / "version").read_text() == "local uncommitted edit\n"
        assert repo.revision(original) == rec["base"]
        assert (lab.root / rec["id"] / "d1/change.patch").read_bytes().startswith(b"diff --git")
        new = lab.start(request(), {"run": rec["id"], "agent": "d1"})
        await lab.active[new["id"]].task
        assert new["id"] != rec["id"]
        assert len(new["agents"]) == 1
        assert new["agents"][0]["sha"] == d1["candidate"]["sha"]
        assert new["agents"][0]["verdict"] == "pass"
        reload = Lab(configuration, lab.root, execute=exercise)
        assert reload.records == lab.records and not reload.active

    asyncio.run(run())


def test_limits_and_drain(configuration, tmp_path, monkeypatch):
    async def run():
        seen = []
        begun = asyncio.Event()
        finish = asyncio.Event()

        async def command(*args):
            seen.append(args[2])
            begun.set()
            await finish.wait()
            return {"exit": 0, "output": "OK"}

        async def do(settings, directory, prompt, review, handle, event):
            event("thread", "session")
            await handle(dict(kind="parallel", commands=["a", "b", "c"]))
            assert "error" in await handle(dict(kind="bash", command="late"))
            return "without changes"

        monkeypatch.setattr(sandbox, "local", command)
        lab = Lab(configuration, tmp_path / "runs", do)
        rec = lab.start(request(slots=1, per_agent=1))
        await asyncio.wait_for(begun.wait(), 4)
        lab.drain(rec["id"])
        lab.drain(rec["id"])
        finish.set()
        await lab.close()
        assert seen == ["a"]
        assert rec["state"] == "drained"
        assert all(a["role"] == "dev" for a in rec["agents"])

    asyncio.run(run())


def test_no_false_pass(configuration, tmp_path):
    async def do(settings, directory, prompt, review, handle, event, *, resume=None):
        if not resume:
            return await exercise(settings, directory, prompt, review, handle, event)
        assert "exit=9" in prompt and "missing second line" in prompt
        event("thread", resume)
        assert (await handle(dict(kind="bash", command="echo done >>version")))["exit"] == 0
        return "retry"

    async def run():
        configuration.projects["x"].checks = {
            "fails": "grep done version || { echo 'missing second line'; exit 9; }"
        }
        lab = Lab(configuration, tmp_path / "runs", do)
        rec = lab.start(request(developers=1))
        await lab.active[rec["id"]].task
        r = rec["agents"][1]
        assert r["assessment"] == "pass"
        assert r["verdict"] == "reject"
        assert r["checks"][0]["candidate"] == 9
        assert rec["state"] == "completed", rec
        assert rec["agents"][3]["verdict"] == "pass"
        assert rec["agents"][2]["resumed_thread"] == rec["agents"][0]["thread"]

    asyncio.run(run())


def test_interrupted_is_never_launched(configuration, tmp_path):
    record = dict(
        id=uuid4().hex,
        state="developing",
        agents=[dict(state="running", commands=[dict(state="running"), dict(state="waiting")])],
    )
    root = tmp_path / "runs"
    path = root / record["id"]
    path.mkdir(parents=True)
    write(path / "record.json", record)
    lab = Lab(configuration, root)
    assert not lab.active
    restored = lab.records[record["id"]]
    assert restored["state"] == "interrupted"
    assert [c["state"] for c in restored["agents"][0]["commands"]] == ["interrupted", "skipped"]


def test_pod_limits_preserve_local_and_legacy_settings(configuration, tmp_path):
    assert (configuration.pod_cpu, configuration.pod_memory_mb) == (2, 4096)
    params = configuration.model_dump()
    params["executor"] = dict(image="executor", kubectl="/bin/kubectl", kubeconfig="/config")
    legacy = Settings.model_validate(params)
    assert (legacy.pod_cpu, legacy.pod_memory_mb) == (legacy.cpu, legacy.memory_mb)
    params["executor"].update(cpu=4, memory_mb=6144)
    params["pool"] = dict(domain="127.0.0.1:1", key_file="/key", image="test", capacity=4)
    params["projects"]["x"].update(
        pod_development=True,
        inputs=dict(staging=tmp_path, claim="test"),
        pod_check=dict(cpu=8, memory_mb=10240, image="test", command="true"),
    )
    settings = Settings.model_validate(params)
    with TestClient(create_app(settings, tmp_path / "runs"), base_url="http://127.0.0.1") as api:
        cfg = api.get("/api/projects").json()
        assert (cfg["cpu"], cfg["memory"]) == (2, 4096)
        assert (cfg["pod_cpu"], cfg["pod_memory"], cfg["pool_slots"]) == (4, 6144, 4)
        assert cfg["projects"][0]["check_resources"] == {"cpu": 8, "memory": 10240}


def test_pod_run_uses_service_capacity_unless_explicit(configuration, tmp_path, monkeypatch):
    from kernel_lab.runtime import Run

    async def skip_execution(self):
        return

    monkeypatch.setattr(Run, "run", skip_execution)
    params = configuration.model_dump()
    params.update(max_slots=16, max_agents=16)
    params["executor"] = dict(image="executor", kubectl="/bin/kubectl", kubeconfig="/config")
    params["pool"] = dict(domain="127.0.0.1:1", key_file="/key", image="test", capacity=16)
    params["projects"]["x"].update(pod_development=True, resources={})
    lab = Lab(Settings.model_validate(params), tmp_path / "runs")

    async def start():
        assert lab.start(request(developers=9))["spec"]["slots"] == 16
        assert lab.start(request(developers=9, slots=3))["spec"]["slots"] == 3
        with pytest.raises(ValueError):
            lab.start(request(developers=9, slots=17))
        await lab.close()

    asyncio.run(start())


def test_review_probe_download_checks_peer_and_content(configuration, tmp_path):
    root = tmp_path / "runs"
    app = create_app(configuration, root, execute=exercise)
    with TestClient(app, base_url="http://127.0.0.1") as api:
        key = uuid4().hex
        folder = root / key / "r1/p1/out"
        folder.mkdir(parents=True)
        script = folder / "repro.sh"
        script.write_text("echo probe")
        (folder / "probe.cpp").symlink_to(script)
        receipt = feedback.archive_receipt(folder, "bash /out/repro.sh and /out/probe.cpp")
        assert receipt["missing"] == ["probe.cpp"]
        peer = dict(index=1, id="r1-p1", verdict="pass", archive=receipt)
        manifest = [dict(resource="cases", path="sample", purpose="对照", sha256="0" * 64)]
        row = dict(id="r1", role="review", peers=[peer], samples=manifest)
        app.state.lab.records[key] = dict(agents=[row])
        assert api.get(f"/api/runs/{key}/r1/samples").content == samples.encode(manifest)
        url = f"/api/runs/{key}/r1/probes/repro.sh"
        assert api.get(url).status_code == 404
        assert api.get(url + "?peer=r1-p2").status_code == 404
        url += "?peer=r1-p1"
        response = api.get(url)
        assert response.content == b"echo probe"
        assert response.headers["content-disposition"].startswith("attachment")
        script.write_text("changed")
        assert api.get(url).status_code == 409


def test_api(configuration, tmp_path):
    app = create_app(configuration, tmp_path / "runs", execute=exercise)
    with TestClient(app, base_url="http://127.0.0.1") as api:
        assert api.get("/", headers={"Host": "untrusted.invalid"}).status_code == 403
        assert api.get("/api/projects", headers={"Origin": "https://example.org"}).status_code == 403
        assert api.get("/api/projects").json()["projects"][0]["id"] == "x"
        spec = request(developers=1, reviewers=0, minutes=5).model_dump(mode="json")
        assert api.post("/api/runs", json=spec).status_code == 403
        api.headers.update({"x-kernel-lab": "1"})
        assert api.post("/api/runs", json=spec | {"repo": "/etc"}).status_code == 422
        assert api.post("/api/runs", json=spec | {"minutes": 0}).status_code == 422
        assert api.post("/api/runs", json=spec | {"per_agent": 4}).status_code == 400
        rec = api.post("/api/runs", json=spec).json()
        path = "/api/runs/" + rec["id"]
        assert api.post("/api/runs", json=spec).json()["id"] == rec["id"]
        for _ in range(120):
            result = api.get(path).json()
            if result["state"] not in ("starting", "developing"):
                break
            time.sleep(0.05)
        assert result["state"] == "completed", result
        assert api.get(path + "/d1/patch").content.startswith(b"diff --git")
        assert api.get(path + "/d1/commands/1").json()["exit"] == 0
        assert (
            api.post(path + "/review", json={"request_id": str(uuid4()), "agent": "d9"}).status_code
            == 400
        )
        for limit in ({}, {"minutes": 2}):
            replay = api.post(
                path + "/review", json={"request_id": str(uuid4()), "agent": "d1", **limit}
            ).json()
            assert replay["spec"].get("minutes") == limit.get("minutes")
            assert "review_minutes" not in replay["spec"]


def test_real_bwrap_and_transfer_guard(configuration, tmp_path):
    src = configuration.projects["x"].repo
    work = sandbox.Work(src, tmp_path / "out", {}, configuration.projects["x"].resources)
    res = asyncio.run(
        sandbox.local(
            configuration,
            work,
            "test -f /refs/models/model && test ! -w /refs/models/model && test ! -e /home && "
            "test ! -w .git && touch /out/file && echo ok && exit 7",
            10,
        )
    )
    assert res["exit"] == 7 and "ok" in res["output"]
    assert (tmp_path / "out/file").exists()
    (src / "unsafe").symlink_to(tmp_path / "samples/model")
    for name in ["../samples/model", "unsafe", ".git/HEAD", "/etc/passwd", "no-file", "./version"]:
        with pytest.raises(ValueError):
            payload_files(src, [name])
    assert payload_files(src, ["version"])["version"].startswith(b"local")


def test_no_change_and_no_host_fallback(configuration, tmp_path, monkeypatch):
    base = tmp_path / "snapshot"
    src = configuration.projects["x"].repo
    sha = repo.revision(src)
    repo.prepare(src, base, sha)
    assert repo.freeze(base, sha, tmp_path / "patch", "no change") is None
    monkeypatch.setenv("PATH", str(tmp_path / "missing"))
    work = sandbox.Work(base, tmp_path / "out", {}, {})
    with pytest.raises(FileNotFoundError):
        asyncio.run(sandbox.local(configuration, work, "touch " + str(tmp_path / "leak"), 5))
    assert not (tmp_path / "leak").exists()


def test_budget_caps_across_runs(configuration, tmp_path, monkeypatch):
    async def run():
        count = peak = 0
        counts = {}
        maxima = {}

        async def command(settings, work, cmd, secs):
            nonlocal count, peak
            count += 1
            peak = max(peak, count)
            path = work.source.parent
            counts[path] = counts.get(path, 0) + 1
            maxima[path] = max(counts[path], maxima.get(path, 0))
            try:
                await asyncio.sleep(0.12)
                return {"exit": 0, "output": ""}
            finally:
                counts[path] -= 1
                count -= 1

        async def session(settings, directory, prompt, review, handle, event):
            event("thread", "test")
            await handle({"kind": "parallel", "commands": ["a", "b", "c", "d"]})
            return "explored"

        monkeypatch.setattr(sandbox, "local", command)
        lab = Lab(configuration, tmp_path / "runs", session)
        runs = [lab.start(request(developers=2, reviewers=0, per_agent=1, slots=2)) for _ in range(2)]
        await asyncio.gather(*(r.task for r in lab.active.values()))
        assert all(r["state"] == "completed" for r in runs)
        assert 1 < peak <= configuration.max_slots
        assert max(maxima.values()) == 1

    asyncio.run(run())


def test_replay_refuses_changed_baseline(configuration, tmp_path):
    async def run():
        lab = Lab(configuration, tmp_path / "runs", exercise)
        rec = lab.start(request(developers=1, reviewers=0))
        await lab.active[rec["id"]].task
        (lab.root / rec["id"] / "base" / "version").write_text("altered")
        retry = lab.start(request(), {"run": rec["id"], "agent": "d1"})
        await lab.active[retry["id"]].task
        assert retry["state"] == "failed"
        assert retry["agents"] == []
        assert "基线" in retry["error"]

    asyncio.run(run())


def test_native_timeout(configuration, tmp_path):
    src = configuration.projects["x"].repo
    r = asyncio.run(
        sandbox.local(configuration, sandbox.Work(src, tmp_path / "out", {}, {}), "sleep 8", 1)
    )
    assert r["exit"] == 124 and r["timeout"]


def test_incomplete_gateway_fails_closed(configuration, tmp_path, monkeypatch):
    monkeypatch.setenv("KERNEL_LAB_PUBLIC_ORIGIN", "https://lab.example.org")
    monkeypatch.delenv("KERNEL_LAB_GATEWAY_KEY", raising=False)
    monkeypatch.delenv("KERNEL_LAB_AUTHENTIK_UID", raising=False)
    with pytest.raises(ValueError, match="公网入口"):
        create_app(configuration, tmp_path)
    monkeypatch.setenv("KERNEL_LAB_AUTHENTIK_UID", "operator")
    monkeypatch.setenv("KERNEL_LAB_GATEWAY_KEY", secrets.token_hex(32))
    for origin in (
        "http://lab.example.org",
        "https://lab.example.org/api",
        "https://user@lab.example.org",
    ):
        monkeypatch.setenv("KERNEL_LAB_PUBLIC_ORIGIN", origin)
        with pytest.raises(ValueError, match="公网入口"):
            create_app(configuration, tmp_path)


def test_gateway_requires_operator_and_same_origin(configuration, tmp_path, monkeypatch):
    origin = "https://lab.example.org:19443"
    uid = "test-operator"
    key = secrets.token_hex(32)
    monkeypatch.setenv("KERNEL_LAB_PUBLIC_ORIGIN", origin)
    monkeypatch.setenv("KERNEL_LAB_AUTHENTIK_UID", uid)
    monkeypatch.setenv("KERNEL_LAB_GATEWAY_KEY", key)
    headers = {"X-Kernel-Lab-Gateway": key, "X-Authentik-Uid": uid}
    with TestClient(create_app(configuration, tmp_path / "runs"), base_url=origin) as api:
        assert api.get("/").status_code == 403
        assert api.get("/api/runs", headers={"X-Authentik-Uid": uid}).status_code == 403
        assert api.get("/api/runs", headers=headers | {"Host": "localhost"}).status_code == 403
        assert api.get("/api/runs", headers=headers | {"Host": "other.example.org"}).status_code == 403
        assert api.get("/api/runs", headers=headers | {"X-Authentik-Uid": "other"}).status_code == 403
        assert (
            api.get(
                "/", headers=headers | {"sec-fetch-site": "same-site", "sec-fetch-mode": "navigate"}
            ).status_code
            == 200
        )
        assert api.get("/api/runs", headers=headers).json() == []
        assert (
            api.get("/api/projects", headers=headers | {"sec-fetch-site": "cross-site"}).status_code
            == 403
        )
        endpoint = "/api/runs"
        assert api.post(endpoint, headers=headers | {"X-Kernel-Lab": "1"}, json={}).status_code == 403
        assert api.post(endpoint, headers=headers | {"Origin": origin}, json={}).status_code == 403
        assert (
            api.post(
                endpoint,
                headers=headers | {"Origin": "https://evil.example.org", "X-Kernel-Lab": "1"},
                json={},
            ).status_code
            == 403
        )
        assert (
            api.post(
                endpoint, headers=headers | {"Origin": origin, "X-Kernel-Lab": "1"}, json={}
            ).status_code
            == 422
        )


def test_feedback_loop_reuses_only_developer_and_stops_passed_lane(configuration, tmp_path):
    seen = []

    async def do(settings, directory, prompt, review, handle, event, *, resume=None):
        key = directory.name
        seen.append((key, resume))
        event("thread", resume or ("tid-" + key))
        if not review:
            if resume:
                assert resume == "tid-d1"
                assert "wrong sign" in prompt and "test -s" in prompt
                command = 'test "$(cat version)" = broken && grep example /out/review1-probe.py && echo fixed >version'
            elif key == "d1":
                command = "echo broken >version"
            else:
                command = "echo fixed >version"
            assert (await handle(dict(kind="bash", command=command)))["exit"] == 0
            return "report"
        assert resume is None and "report" not in prompt
        check = await handle(dict(kind="bash", command="cat version; echo example >/out/probe.py"))
        if key == "r1":
            return json.dumps(
                dict(verdict="reject", summary="wrong sign", reproduction="test -s version")
            )
        assert "fixed" in check["output"]
        assert ("wrong sign" in prompt) == (key == "r1v2")
        return json.dumps(dict(verdict="pass", summary="ok", reproduction="cat version"))

    async def run():
        lab = Lab(configuration, tmp_path / "runs", do)
        rec = lab.start(request())
        await lab.active[rec["id"]].task
        assert rec["state"] == "completed", rec
        rows = {a["id"]: a for a in rec["agents"]}
        assert set(rows) == {"d1", "d2", "r1", "r2", "d1v2", "r1v2"}
        assert (
            rows["r1"]["verdict"] == "reject"
            and rows["r1v2"]["verdict"] == rows["r2"]["verdict"] == "pass"
        )
        assert rows["r1v2"]["thread"] != rows["r1"]["thread"]
        assert rows["d1v2"]["resumed_thread"] == rows["d1"]["thread"]
        assert rows["d1v2"]["base"] == rows["d1"]["candidate"]["sha"]
        root = lab.root / rec["id"]
        assert repo.revision(root / "d1v2/work", "HEAD^") == rows["d1"]["candidate"]["sha"]
        assert "original" in (root / "d1v2/change.patch").read_text()
        assert "broken" in (root / "d1v2/step.patch").read_text()
        assert len(seen) == 6
        with pytest.raises(ValueError, match="没有可继续"):
            lab.continue_rejected(rec["id"], uuid4())

    asyncio.run(run())


def test_activity_counts_active_time_once_and_carries_over(monkeypatch):
    from types import SimpleNamespace

    clock = 10
    monkeypatch.setattr(feedback, "time", SimpleNamespace(monotonic=lambda: clock))
    activity = feedback.Activity(12)
    with activity.track():
        clock = 12
        with activity.track():
            clock = 20
            assert activity.used == 22
        clock = 21
    clock = 101
    assert activity.used == 23
    with activity.track():
        clock = 108
    assert activity.used == 30
    past = {"agents": [dict(role="dev", started=1, ended=20), dict(role="dev", started=5, ended=22)]}
    assert feedback.previous_seconds(past, "dev") == 21
    assert feedback.previous_seconds({"spent": {"dev": activity.used}}, "dev") == 30


def test_evidence_only_transfers_small_regular_probe_sources(tmp_path):
    import hashlib
    import os

    output = tmp_path / "r1/out"
    output.mkdir(parents=True)
    (output / "probe.cpp").write_text("ok")
    (output / "secret.txt").write_text("private")
    (output / "probe.log").write_text("not source")
    (output / "probe.bin.cpp").write_bytes(b"test\0")
    (output / "probe2.py").write_text("a" * 131073)
    (output / "probe3.py").symlink_to(output / "secret.txt")
    os.link(output / "secret.txt", output / "probe4.py")
    (output / "review1-probe.cpp").write_text("previous")
    row = dict(id="r1", sha="candidate", commands=[])
    item, files = feedback.evidence(tmp_path, row)
    assert item["files"] == {"probe.cpp": hashlib.sha256(b"ok").hexdigest()}
    assert feedback.attachments([(item, files)]) == {"review1-probe.cpp": b"ok"}


def test_review_context_keeps_previous_evidence_on_disk():
    old = dict(sha="a", summary="prior", failures="old failure", reproduction="old command")
    new = dict(sha="b", summary="latest", failures="new failure", reproduction="new command")
    history = [(old, {"probe.cpp": b"source"}), (new, {})]
    for review in (False, True):
        message = feedback.message(history, review)
        assert "old command" not in message
        assert "/out/review1-details.txt" in message
        assert "new command" in message and "new failure" in message
    files = feedback.attachments(history)
    details = files["review1-details.txt"].decode()
    assert "old command" in details and "old failure" in details
    assert "/out/review1-probe.cpp" in details and files["review1-probe.cpp"] == b"source"


def test_legacy_limits():
    assert request().minutes is None
    assert request(minutes="108", review_minutes="72").minutes == 180
    assert request(minutes=5, review_minutes=72, reviewers=0).minutes == 5
    for key in ("minutes", "review_minutes"):
        with pytest.raises(ValueError):
            request(**{key: 0})


def test_unchanged_repair_stops_and_keeps_last_rejection_across_rounds(configuration, tmp_path):
    seen = []

    async def execute(settings, directory, prompt, review, handle, event, *, resume=None):
        key = directory.name
        seen.append(key)
        event("thread", resume or key)
        if review:
            await handle(dict(kind="bash", command="echo probe >/out/repro.txt"))
            verdict = "reject" if key == "r1" else "pass"
            return json.dumps(dict(verdict=verdict, summary="boundary", reproduction="sample"))
        if key == "d1":
            cmd = "echo broken >version"
        else:
            assert resume == "d1" and "boundary" in prompt
            cmd = "grep broken version && grep probe /out/review1-repro.txt"
            if key == "d1v4":
                cmd += " && echo fixed >version"
        assert (await handle(dict(kind="bash", command=cmd)))["exit"] == 0
        return "done"

    async def run():
        lab = Lab(configuration, tmp_path / "runs", execute)
        rec = lab.start(request(developers=1))
        async with asyncio.timeout(10):
            await lab.active[rec["id"]].task
            assert seen == ["d1", "r1", "d1v2"]
            sha = rec["agents"][0]["candidate"]["sha"]
            for i in (3, 4):
                lab = Lab(configuration, lab.root, execute)
                rec = lab.continue_rejected(rec["id"], uuid4())
                await lab.active[rec["id"]].task
                dev = rec["agents"][0]
                assert dev["id"] == f"d1v{i}" and dev["base"] == sha
                assert dev["resumed_thread"] == "d1" and len(dev["feedback"]) == 1
        assert seen[-3:] == ["d1v3", "d1v4", "r1v4"]
        assert rec["agents"][-1]["verdict"] == "pass"
        assert lab.continuation_error(rec)

    asyncio.run(run())


@pytest.mark.parametrize("minutes", [None, 1])
def test_continue_after_drain_keeps_thread_and_starts_a_fresh_budget(configuration, tmp_path, minutes):
    async def do(settings, directory, prompt, review, handle, event, *, resume=None):
        if directory.name == "r1":
            event("thread", "first-review")
            assert (await handle(dict(kind="bash", command="cat version")))["exit"] == 0
            return json.dumps(dict(verdict="reject", summary="boundary", reproduction="run sample"))
        if resume:
            assert resume == original["agents"][0]["thread"]
            assert "boundary" in prompt and "run sample" in prompt
            event("thread", resume)
            assert (await handle(dict(kind="bash", command="echo more >>version")))["exit"] == 0
            return "fixed"
        return await exercise(settings, directory, prompt, review, handle, event)

    original = None

    async def run():
        nonlocal original
        root = tmp_path / "runs"
        lab = Lab(configuration, root, do)
        original = lab.start(request(developers=1, minutes=minutes))
        job = lab.active[original["id"]]
        review_candidate = job.acceptance.review

        async def review(row):
            await review_candidate(row)
            lab.drain(original["id"])

        job.acceptance.review = review
        await job.task
        assert original["state"] == "drained" and original["agents"][-1]["verdict"] == "reject"
        old_record = root / original["id"] / "record.json"
        original_bytes = old_record.read_bytes()
        lab = Lab(configuration, root, do)
        previous = lab.records[original["id"]]
        if minutes:
            previous["created"] = previous["ended"] - 60
            previous["budget_exhausted"] = True
        assert lab.continuation_error(previous) is None
        rid = uuid4()
        child = lab.continue_rejected(original["id"], rid, minutes=minutes)
        assert lab.active[child["id"]].remaining_seconds == (60 if minutes else None)
        assert lab.continue_rejected(original["id"], rid, minutes=minutes) is child
        with pytest.raises(ValueError, match="重复派发"):
            lab.continue_rejected(original["id"], uuid4())
        await lab.active[child["id"]].task
        assert child["state"] == "completed", child
        assert child["agents"][-1]["verdict"] == "pass"
        assert all(child["spent"][role] > original["spent"][role] for role in ("dev", "review"))
        assert child["agents"][0]["base"] == original["agents"][0]["candidate"]["sha"]
        assert child["baseline_run"] == original["id"]
        assert old_record.read_bytes() == original_bytes

    asyncio.run(run())


def test_one_invalid_checkout_does_not_cancel_other_task(configuration, tmp_path):
    async def run():
        lab = Lab(configuration, tmp_path / "runs", exercise)
        record = lab.start(request())
        job = lab.active[record["id"]]
        solve = job.solve

        async def solve_task(lane, dev, review):
            if lane == "d1":
                raise ValueError("invalid checkout")
            await solve(lane, dev, review)

        job.solve = solve_task
        await job.task
        assert record["state"] == "failed" and record["error"] == "invalid checkout"
        assert [a["id"] for a in record["agents"]] == ["d2", "r2"]
        assert record["agents"][-1]["verdict"] == "pass"

    asyncio.run(run())


@pytest.mark.parametrize("outcome", ["startup", "twice", "test", "other", "candidate", "later"])
def test_verification_baseline_retry_is_shared_and_bounded(
    configuration, tmp_path, monkeypatch, outcome
):
    project = configuration.projects["x"]
    project.checks = {}
    project.pod_check = PodCheck(image="test", command="verify")
    fake_pods(configuration, tmp_path, monkeypatch)
    calls = []
    waiter = asyncio.Event()
    baseline = Acceptance.baseline

    async def observe_waiter(self, *args):
        if self.baselines:
            waiter.set()
        return await baseline(self, *args)

    monkeypatch.setattr(Acceptance, "baseline", observe_waiter)

    async def run(settings, check, projection, volumes, candidate, **kw):
        calls.append(candidate)
        info = started(kw["on_start"])
        if candidate == "base":
            if outcome != "later":
                await asyncio.wait_for(waiter.wait(), 10)
            if outcome == "twice" or (outcome == "startup" and calls.count("base") == 1):
                raise verification.EnvironmentStartError("no worker")
            if outcome == "other" or (outcome == "later" and calls.count("base") == 1):
                raise RuntimeError("no evidence")
        elif outcome == "candidate":
            raise verification.EnvironmentStartError("no candidate worker")
        return dict(
            executor=info, exit=9 if outcome == "test" and candidate == "base" else 0, output="ok"
        )

    monkeypatch.setattr(verification, "run", run)

    async def verify():
        lab = Lab(configuration, tmp_path / "runs", execute=exercise)
        rec = lab.start(request(reviewers=1 if outcome == "later" else 2))
        job = lab.active[rec["id"]]
        await job.task
        reviews = [r for r in rec["agents"] if r["role"] == "review"]
        assert len(reviews) == 2, rec
        expected_count = 0 if outcome in ("twice", "other") else 1 if outcome == "later" else 2
        assert sum(c != "base" for c in calls) == expected_count, rec
        if outcome == "later":
            assert calls.count("base") == 2
            assert sorted(r["verdict"] for r in reviews) == ["pass", "uncertain"]
            return
        assert calls.count("base") == (2 if outcome in ("startup", "twice") else 1)
        assert bool(job.acceptance.baselines) == (outcome not in ("twice", "other", "test"))
        expected = "pass" if outcome in ("startup", "test") else "uncertain"
        assert all(r["verdict"] == expected for r in reviews)
        if outcome == "startup":
            owner = next(r for r in reviews if "baseline_sources" not in r)
            other = next(r for r in reviews if r != owner)
            assert owner["commands"][0]["startup_failed"]
            assert owner["commands"][1]["exit"] == 0
            assert other["baseline_sources"]["Pod · 受控测试"] == dict(agent=owner["id"], command=2)
        if outcome == "test":
            assert all(r["checks"][0]["base"] == 9 for r in reviews)

    asyncio.run(verify())


@pytest.mark.parametrize("outcome", ["fail", "timeout", "missing", "no-probe"])
def test_candidate_cannot_pass_without_both_checks(configuration, tmp_path, monkeypatch, outcome):
    fake_pods(configuration, tmp_path, monkeypatch)
    configuration.projects["x"].pod_check = PodCheck(command="verify", image="test")
    reviewed = []

    async def run(settings, check, projection, volumes, candidate, **kw):
        info = started(kw["on_start"])
        if candidate == "base":
            return dict(executor=info, exit=0, output="ok")
        if outcome == "missing":
            raise RuntimeError("incomplete result")
        return dict(
            executor=info,
            exit={"fail": 101, "timeout": 124}.get(outcome, 0),
            timeout=outcome == "timeout",
            output="failed case",
        )

    async def review(self, row, result):
        reviewed.append(row["id"])
        return dict(verdict="pass", summary="ok", reproduction="")

    monkeypatch.setattr(verification, "run", run)
    monkeypatch.setattr(Acceptance, "pod_review", review)

    async def test():
        lab = Lab(configuration, tmp_path / "runs", execute=exercise)
        spec = request(developers=1, reviewers=0)
        record = lab.start(spec)
        await lab.active[record["id"]].task
        replay = lab.start(request(developers=1), {"run": record["id"], "agent": "d1"})
        await lab.active[replay["id"]].task
        (r,) = replay["agents"]
        assert r["state"] == "completed", replay
        assert r["verdict"] == ("reject" if outcome == "fail" else "uncertain")
        assert bool(reviewed) == (outcome == "no-probe")
        if outcome == "fail":
            item, _ = feedback.evidence(lab.root / replay["id"], r)
            assert "failed case" in item["failures"]

    asyncio.run(test())


@pytest.mark.parametrize("repair,changed", [(True, False), (True, True), (False, False)])
def test_one_developer_and_one_independent_reviewer_per_version(
    configuration, tmp_path, monkeypatch, repair, changed
):
    fake_pods(configuration, tmp_path, monkeypatch)
    configuration.projects["x"].pod_check = PodCheck(
        command="check",
        image="tools",
        parallel_review=True,
        suites={"numbered": "test-suite"},
        lane_suites=["numbered"],
    )
    scopes = []
    suite_lanes = []
    replayed = []
    active = {}
    peers = {}
    counts = {"r1": 1, "r1v2": 1, "r2": 1} if repair else {"r1": 1, "r2": 1}
    if changed:
        original = continuation.attachments

        def attachments(self, row, history):
            files = original(self, row, history)
            if row.get("integrated"):
                files["extra.txt"] = b"new material"
            return files

        monkeypatch.setattr(continuation, "attachments", attachments)

    @asynccontextmanager
    async def allocate(settings, ttl, volumes, *, role):
        assert ttl is None
        assert role == "review" and all(v["readOnly"] for v in volumes)
        uid = uuid4().hex
        root = next(v["subPath"] for v in volumes if v["mountPath"] == "/tests")
        active[uid] = tmp_path / root.removeprefix("inputs/")
        try:
            yield SimpleNamespace(info=dict(pod=uid, sandbox=uid, uid=uid))
        finally:
            del active[uid]

    async def execute(executor, pod, cmd, *args, **kwargs):
        if "KL_TEST_SCOPE=" in cmd:
            if cmd.endswith("\ncheck\n"):
                scopes.append(cmd.split("KL_TEST_SCOPE=")[1].splitlines()[0])
            elif cmd.endswith("\ntest-suite\n"):
                suite_lanes.append(cmd.split("LAB_CANDIDATE=")[1].split()[0])
            else:
                assert cmd.endswith("\ngrep fixed version\n")
        elif "results.json" in cmd:
            result = json.loads((active[pod] / "results.json").read_bytes())
            assert result["executor"]["pod"] not in active
        return dict(exit=0, output="ok")

    async def collect(executor, pod, output, reproduction):
        assert reproduction == "run-" + peers[pod]
        output.mkdir()
        (output / "repro.cpp").write_text(peers[pod])

    @asynccontextmanager
    async def reviewer(executor, pod):
        yield pod, SimpleNamespace(wait=asyncio.Event().wait), "token"

    async def judge(name, pod, token, model, prompt, event, *, schema):
        assert pod not in peers and pod in active
        peers[pod] = name
        group = name.split("-")[0]
        assert "/tests/results.json" in prompt
        assert "/tests/samples.json" in prompt
        assert json.loads((active[pod] / "samples.json").read_bytes()) == manifest
        coverage = active[pod] / "coverage.json"
        if group == "r2" and not changed and not replayed:
            assert "/tests/coverage.json" in prompt
            data = json.loads(coverage.read_bytes())
            assert set(data["receipts"]) == {"targeted", "full"}
            for scope, receipt in data["receipts"].items():
                raw = (active[pod] / receipt["path"].removeprefix("/tests/")).read_bytes()
                assert hashlib.sha256(raw).hexdigest() == receipt["sha256"]
                assert json.loads(raw)["scope"] == scope
            assert len(data["probes"]) == 1
            assert data["probes"][0]["scenarios"] == ["boundary"]
            assert data["probes"][0]["files"] == ["repro.cpp"]
            assert not any(k in coverage.read_text() for k in ("verdict", "summary", "run-r1-"))
        else:
            assert not coverage.exists()
        if group == "r2" and not changed:
            if replayed:
                assert agent.INTEGRATION_FOCUS in prompt
            else:
                assert agent.SINGLE_SOURCE_FOCUS in prompt
            if repair:
                assert "run-r1-p1" in prompt
                file = active[pod] / "prior" / "review1-p1-repro.cpp"
                assert file.read_text() == "r1-p1"
        else:
            assert agent.REVIEW_FOCUS in prompt
        event("thread", "thread-" + name)
        event("usage", dict(input_tokens=2, output_tokens=1))
        event("item/started", dict(id="cmd", command=name))
        event("item/completed", dict(id="cmd", command=name, exitCode=0))
        return json.dumps(
            dict(
                verdict="reject" if repair and group == "r1" else "pass",
                summary=name,
                reproduction="run-" + name,
                scenarios=["boundary"],
            )
        )

    @asynccontextmanager
    async def connect(directory):
        yield SimpleNamespace(process=SimpleNamespace(pid=1), develop=judge)

    manifest = [dict(resource="data", path="sample", purpose="trigger", options={}, sha256="a" * 64)]

    async def develop(run, row):
        directory = run.directory / row["id"]
        work = directory / "work"
        repo.branch(run.parents[row["id"]], work)
        if row["attempt"] == 2:
            assert row["samples"] == manifest
            assert row["resume"] == "dev-thread"
            assert len(row["feedback"]) == 1 and len(peers) == 1 and not active
            history = run.history[row["lane"]]
            assert "run-r1-p1" in feedback.message(history)
            assert feedback.attachments(history)["review1-p1-repro.cpp"] == b"r1-p1"
        (work / "version").write_text(row["id"])
        candidate = repo.freeze(work, row["base"], directory / "change.patch", "change")
        row.update(candidate=candidate, thread="dev-thread", samples=manifest)

    async def lead(settings, directory, prompt, review, handle, event, **kw):
        event("thread", "lead")
        if ready := (await handle(dict(kind="list")))["deliverable"]:
            result = await handle(dict(kind="deliver", task=ready[0]))
            assert result["task"] == ready[0]
            return "wait"
        if directory.name == "l1":
            assert "error" in await handle(dict(kind="dispatch", goal="fix", reviewers=2))
            await handle(dict(kind="dispatch", goal="fix"))
        elif repair and directory.name == "l2":
            assert "error" in await handle(dict(kind="retry", task="d1", reviewers=2))
            assert (await handle(dict(kind="retry", task="d1")))["next"] == "d1v2"
        else:
            integrated = await handle(dict(kind="integrate", tasks=["d1v2" if repair else "d1"]))
            assert "error" in await handle(dict(kind="verify", task=integrated["id"], reviewers=3))
            await handle(dict(kind="verify", task=integrated["id"]))
        return "wait"

    monkeypatch.setattr(verification.pods, "allocate", allocate)
    monkeypatch.setattr(verification, "execute", execute)
    monkeypatch.setattr(verification, "reviewer", reviewer)
    monkeypatch.setattr(verification, "collect", collect)
    monkeypatch.setattr(appserver, "connect", connect)
    monkeypatch.setattr(development, "develop_in_pod", develop)

    async def check():
        lab = Lab(configuration, tmp_path / "runs", execute=lead)
        record = lab.start(
            request(
                developers=3, reviewers=3, coordinated=True, slots=3, per_agent=1, check_suite="numbered"
            )
        )
        await asyncio.wait_for(lab.active[record["id"]].task, 20)
        agents = {r["id"]: r for r in record["agents"]}
        assert record.get("integration") == "d2", [
            (r["id"], r.get("error"), r.get("answer")) for r in record["agents"]
        ]
        assert record["settings"]["separate_review_pod"]
        assert {a["lane"] for a in agents.values() if a["role"] == "dev"} == {"d1"}
        assert not active and len(peers) == sum(counts.values())
        assert suite_lanes == ["d1"] * (4 if repair else 3)
        if repair:
            assert scopes == ["full", "targeted", "targeted", "full"]
            assert agents["r1"]["verdict"] == "reject"
            assert len(agents["d1v2"]["feedback"]) == 1
            if changed:
                assert "reused_review" not in agents["r2"]
            else:
                assert agents["r2"]["reused_review"] == "r1v2"
                assert reviews.valid_team(record, agents["r2"])
                check = next(c for c in agents["r2"]["commands"] if c.get("results_sha256"))
                hashes = check["executor"]["input_sha256"]
                path = "/tests/prior/review1-p1-repro.cpp"
                saved = hashes.pop(path)
                assert not reviews.valid_team(record, agents["r2"])
                hashes[path] = saved
        else:
            assert scopes == ["full", "targeted", "full"]
            assert agents["r2"]["reused_review"] == "r1"
            assert reviews.valid_team(record, agents["r2"])
            check_reuse_evidence(record)
        for key, n in counts.items():
            row = agents[key]
            assert len(row["peers"]) == n and row["usage"]["input_tokens"] == n * 2
            assert all(peer["samples_rechecked"] for peer in row["peers"])
            for peer in row["peers"]:
                folder = lab.root / record["id"] / key / f"p{peer['index']}" / "out"
                assert (folder / "repro.cpp").read_text() == peer["id"]
                assert peer["archive"]["files"].keys() == {"repro.cpp"}
            if row["verdict"] == "pass":
                assert not feedback.evidence(lab.root / record["id"], row)[1]
            checks = [c for c in row["commands"] if c["kind"] == "verify"]
            digest = checks[-1]["results_sha256"]
            assert all(
                p["executor"]["input_sha256"]["/tests/results.json"] == digest for p in row["peers"]
            )
            for c in row["commands"]:
                if c["kind"] == "pod":
                    log = lab.root / record["id"] / key / f"cmd-{c['id']}.json"
                    assert json.loads(log.read_text())["command"] == c["peer"]
        if repair and not changed:
            for target in ("delivery", "d2"):
                replayed.append(target)
                replay = lab.start(
                    request(slots=3, reviewers=1, check_suite="numbered"),
                    {"run": record["id"], "agent": target},
                )
                await asyncio.wait_for(lab.active[replay["id"]].task, 15)
                integrated = next(a for a in replay["agents"] if a.get("integrated"))
                assert "reused_review" not in integrated and len(integrated["peers"]) == 1
                assert integrated["verdict"] == "pass", integrated.get("answer")

    asyncio.run(check())


def check_reuse_evidence(record):
    from copy import deepcopy

    def controlled(review):
        return next(c for c in review["commands"] if c.get("results_sha256"))

    def successful(review):
        return next(c for c in review["commands"] if c.get("peer"))

    for change in (
        lambda r: r["d2"].update(sources=["d1", "d3"]),
        lambda r: r["d1"]["candidate"].update(sha="different"),
        lambda r: r["r1"].update(base="another"),
        lambda r: r["r1"].update(verdict="uncertain"),
        lambda r: r["r1"]["peers"].pop(),
        lambda r: r["r1"]["peers"][0].update(verdict="reject"),
        lambda r: r["r1"]["peers"][0].update(state="skipped"),
        lambda r: r["r1"]["peers"].append(r["r1"]["peers"][0]),
        lambda r: successful(r["r1"]).update(exit=1),
        lambda r: controlled(r["r1"]).update(results_sha256="other"),
        lambda r: controlled(r["r2"]).update(scope="targeted"),
        lambda r: controlled(r["r2"]).update(test_lanes=["d2"]),
        lambda r: controlled(r["r2"])["stages"].pop(),
        lambda r: controlled(r["r2"]).update(exit=1),
        lambda r: controlled(r["r2"])["executor"]["input_sha256"].update({"/tests/change.patch": "new"}),
        lambda r: controlled(r["r2"]).update(build_snapshot={"mode": "restored"}),
    ):
        data = deepcopy(record)
        rows = {a["id"]: a for a in data["agents"]}
        change(rows)
        assert not reviews.reusable(data, rows["r2"])
        assert not reviews.valid_team(data, rows["r2"])

    final = next(a for a in record["agents"] if a["id"] == "r2")
    assert not reviews.reusable(record | {"replay": {"run": "old"}}, final)
    assert not reviews.valid_team(record, final | {"reused_review": "unknown"})
    assert not reviews.valid_team(record, final | {"peers": []})
    assert not reviews.valid_team(record, final | {"peers": [final["peers"][0] | {"verdict": "reject"}]})
    assert not reviews.valid_team(record, final | {"commands": [controlled(final)]})
    prior = next(a for a in record["agents"] if a["id"] == "r1")
    assert not reviews.valid_team(record, final | {"peers": prior["peers"][:1]})


@pytest.mark.parametrize(
    "first,second,expected",
    [
        ("pass", "reject", "reject"),
        ("uncertain", "reject", "reject"),
        ("pass", "uncertain", "uncertain"),
        ("pass", "pass", "pass"),
    ],
)
def test_no_majority_vote(first, second, expected):
    peers = [
        dict(id=str(i), verdict=v, answer=v, reproduction=f"probe{i}")
        for i, v in enumerate((first, second))
    ]
    combined = feedback.combine(peers)
    assert combined["verdict"] == expected
    if expected == "reject":
        assert "probe1" in combined["reproduction"] and "probe0" not in combined["reproduction"]


@pytest.mark.parametrize("problem", ["same-pod", "unavailable", "no-test", "failed-test", "bad-format"])
def test_single_reviewer_cannot_pass_without_independent_evidence(
    configuration, tmp_path, monkeypatch, problem
):
    fake_pods(configuration, tmp_path, monkeypatch)
    configuration.projects["x"].pod_check = PodCheck(
        image="tools", command="check", parallel_review=True
    )
    seen = []
    builder = {}

    async def run(settings, check, projection, volumes, candidate, **kwargs):
        info = started(kwargs["on_start"])
        builder.update(info)
        return dict(exit=0, executor=info, output="ok")

    @asynccontextmanager
    async def member(self, ttl, started):
        uid = uuid4().hex if problem != "same-pod" else builder["uid"]
        started(dict(uid=uid, sandbox=uid, pod=uid))
        yield

    async def judge(self, row, result, member):
        seen.append(member["index"])
        event = pod_events(self.run, row, self.run.directory / row["id"], member)
        event("thread", member["id"])
        if problem == "unavailable":
            raise RuntimeError("lost connection")
        if problem == "bad-format":
            return {}
        if problem == "failed-test":
            event("item/completed", dict(command="probe", id="1", exitCode=1))
        return dict(verdict="pass", summary="ok", reproduction="done")

    monkeypatch.setattr(verification, "run", run)
    monkeypatch.setattr(verification.ReviewTeam, "member", member)
    monkeypatch.setattr(Acceptance, "pod_review", judge)

    async def check():
        lab = Lab(configuration, tmp_path / "runs", execute=exercise)
        record = lab.start(request(developers=1, reviewers=1))
        await lab.active[record["id"]].task
        row = record["agents"][-1]
        assert row["verdict"] == "uncertain"
        assert [p["verdict"] for p in row["peers"]] == ["uncertain"]
        assert seen == ([] if problem == "same-pod" else [1])

    asyncio.run(check())
