"""Control plane defaults, read-only cluster observations and conversation views."""

import asyncio
import json
import subprocess
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from kernel_lab import nodes, repo
from kernel_lab.config import Settings
from kernel_lab.web import create_app

LOCAL = "http://127.0.0.1"
POST = {"X-Kernel-Lab": "1"}


@pytest.fixture
def config(tmp_path):
    project = tmp_path / "repo"
    project.mkdir()
    repo.git(project, "init", "-qb", "main")
    repo.git(project, "commit", "--allow-empty", "-qm", "source")
    return Settings(
        projects={key: dict(repo=project, name=key, brief=key) for key in ["one", "two"]},
        max_slots=4,
        max_agents=3,
    )


def test_project_harness_defaults_and_launch_snapshot(config, tmp_path):
    root = tmp_path / "runs"
    path = "/api/projects/one/harness"
    saved = dict(
        coordinated=True, developers=3, reviewers=1, slots=4, per_agent=2, minutes=15, check_suite=None
    )

    async def local(settings, directory, prompt, review, handle, event, **kwargs):
        event("thread", uuid4().hex)
        return "finished"

    with TestClient(create_app(config, root, execute=local), base_url=LOCAL) as client:
        assert client.post(path, json=saved).status_code == 403
        for change in [
            {"per_agent": 5},
            {"slots": 8},
            {"developers": 4},
            {"reviewers": 0},
            {"minutes": 0},
            {"check_suite": "other"},
            {"command": "whoami"},
            {"kind": "claude"},
        ]:
            assert client.post(path, json=saved | change, headers=POST).status_code in (400, 422)
        for dev, review in [(2, 1), (1, 2), (2, 0)]:
            invalid = dict(developers=dev, reviewers=review)
            assert client.post(path, json=invalid, headers=POST).status_code == 400
            spec = invalid | dict(request_id=str(uuid4()), project="one", goal="test")
            assert client.post("/api/runs", json=spec, headers=POST).status_code == 400
        assert client.get("/api/runs").json() == []
        assert client.post(path, json=saved, headers=POST).json() == saved
        assert client.post("/api/projects/unknown/harness", json=saved, headers=POST).status_code == 400
        assert client.get("/api/nodes").json() == dict(state="unconfigured", nodes=[])

    with TestClient(create_app(config, root, execute=local), base_url=LOCAL) as client:
        first, second = client.get("/api/projects").json()["projects"]
        assert first["harness"] == saved
        assert second["harness"]["developers"] == second["harness"]["reviewers"] == 1
        assert second["harness"]["minutes"] is None
        spec = saved | dict(request_id=str(uuid4()), project="one", goal="goal")
        run = client.post("/api/runs", json=spec, headers=POST).json()
        solo = dict(coordinated=False, developers=1, reviewers=0)
        client.post(path, json=solo, headers=POST).raise_for_status()
        detail = client.get(f"/api/runs/{run['id']}?compact=true").json()
        assert detail["spec"]["developers"] == 3 and detail["spec"]["coordinated"]
        assert detail["spec"]["minutes"] == 15
        assert client.get("/api/projects").json()["projects"][0]["harness"]["reviewers"] == 0


def test_compact_session_leaves_receipts_intact(tmp_path, config):
    root = tmp_path / "runs"
    uid = uuid4().hex
    folder = root / uid / "d1"
    folder.mkdir(parents=True)
    meta = dict(id=1, state="completed", command="test", exit=0, kind="pod")
    actor = dict(
        id="d1",
        role="dev",
        name="one",
        state="completed",
        answer="done",
        commands=[meta],
        executor=dict(node="node", pod="pod", input_sha256={"a": "digest"}),
        candidate=dict(sha="a" * 40),
        attachment_sha256={"a": "digest"},
    )
    reviewer = dict(id="r1", role="review", name="review", state="completed", commands=[])
    record = dict(
        id=uid,
        spec=dict(project="one", goal="test", reviewers=0),
        agents=[actor, reviewer],
        created=1,
        ended=2,
        state="completed",
        base="b" * 40,
    )
    (folder.parent / "record.json").write_text(json.dumps(record))
    (folder / "cmd-1.json").write_text(json.dumps(dict(output="job output")))
    with TestClient(create_app(config, root), base_url=LOCAL) as client:
        title = client.get("/api/runs?compact=true").json()[0]
        assert title["commits"] == ["a" * 40] and "agents" not in title
        assert "agents" in client.get("/api/runs").json()[0]
        url = "/api/runs/" + uid
        message = client.get(url + "?compact=true").json()["agents"][0]
        assert message["answer"] == "done" and message["commands"] == [meta]
        assert message["executor"] == {"node": "node", "pod": "pod"}
        early, last = client.get(url + "?compact=true&tail=1").json()["agents"]
        assert early["deferred"] and "commands" not in early and last == reviewer
        assert client.get(url + "?compact=true&tail=1&focus=d1").json()["agents"][0] == message
        assert client.get(url + "?compact=true&tail=0").status_code == 422
        assert client.get(url).json()["agents"] == [actor, reviewer]
        assert client.get(url + "/d1/commands/1").json()["output"] == "job output"


def test_round_durations_distinguish_saved_totals_and_current_activity(tmp_path, config):
    root = tmp_path / "runs"
    prior = None
    for dev, review in [(12292, 8512), (14984, 11850)]:
        key = uuid4().hex
        (root / key).mkdir(parents=True)
        record = dict(
            id=key,
            state="completed",
            agents=[],
            spec=dict(project="one", reviewers=0),
            spent=dict(dev=dev, review=review),
            continued_from=prior,
        )
        (root / key / "record.json").write_text(json.dumps(record))
        prior = key
    with TestClient(create_app(config, root), base_url=LOCAL) as client:
        for query in ("", "?compact=true&tail=1"):
            data = client.get("/api/runs/" + key + query).json()
            assert data["round_spent"] == dict(dev=2692, review=3338)
            assert data["spent"] == record["spent"]
    assert json.loads((root / key / "record.json").read_bytes()) == record


def test_native_cluster_read_only_and_metrics_optional(tmp_path, config, monkeypatch):
    kubectl = tmp_path / "server/bin/kubectl"
    kubectl.parent.mkdir(parents=True)
    kubectl.touch()
    (tmp_path / "k3s").touch()
    monkeypatch.setattr("kernel_lab.config.state_dir", lambda: tmp_path)
    config = Settings.model_validate(
        config.model_dump()
        | dict(pool=dict(key_file=tmp_path / "pool.key", image="image", domain="127.0.0.1:17829"))
    )
    calls = []
    ready = dict(type="Ready", status="True")
    metadata = dict(name="worker", annotations={"irrelevant": "private"})
    node = dict(
        metadata=metadata, status=dict(conditions=[ready], allocatable=dict(cpu="2500m", memory="2Gi"))
    )

    def query(cmd, **kwargs):
        assert cmd[:5] == [
            str(kubectl),
            "--kubeconfig",
            str(tmp_path / "k3s"),
            "--request-timeout=5s",
            "get",
        ]
        assert kwargs["timeout"] <= 10
        calls.append(cmd[5:])
        if cmd[5] == "nodes":
            values = [node]
        elif cmd[5] == "pods":
            assert cmd[6:8] == ["--namespace", "opensandbox"]
            assert cmd[8:10] == ["-l", "opensandbox.io/id"]
            values = [
                dict(spec=dict(nodeName="worker", image="private"), status=dict(phase="Running")),
                dict(spec={}, status=dict(phase="Pending")),
                dict(spec=dict(nodeName="worker"), status=dict(phase="Succeeded")),
            ]
        else:
            assert cmd[5] == "--raw=/apis/metrics.k8s.io/v1beta1/nodes"
            values = [dict(metadata=metadata, usage=dict(cpu="125000000n", memory="512Ki"))]
        return json.dumps(dict(items=values)).encode()

    async def observe():
        monitor = nodes.Monitor(config)
        first, second = await asyncio.gather(monitor.get(), monitor.get())
        assert first == second and len(calls) == 3
        assert "private" not in json.dumps(first)
        worker = first["nodes"][0]
        assert worker["cpu"] == 2.5 and worker["cpu_used"] == 0.125
        assert worker["memory"] == 2 * 1024**3 and worker["memory_used"] == 512 * 1024
        assert worker["ready"] == "True" and worker["running"] == 1
        assert first["pending"] == 1

    monkeypatch.setattr(subprocess, "check_output", query)
    asyncio.run(observe())
    missing = nodes.snapshot([node], None, None)
    assert missing["nodes"][0]["cpu_used"] is None and missing["pending"] is None

    def fail(*args, **kwargs):
        raise subprocess.TimeoutExpired("private", 7)

    monkeypatch.setattr(subprocess, "check_output", fail)
    assert asyncio.run(nodes.Monitor(config).get()) == {"state": "unavailable", "nodes": []}


def test_pool_only_discovery_does_not_enable_pod_execution(tmp_path, config, monkeypatch):
    binary = tmp_path / "server/bin/kubectl"
    binary.parent.mkdir(parents=True)
    binary.touch()
    (tmp_path / "k3s").touch()
    monkeypatch.setattr("kernel_lab.config.state_dir", lambda: tmp_path)
    config = Settings.model_validate(
        config.model_dump()
        | dict(pool=dict(key_file=tmp_path / "pool.key", image="image", domain="127.0.0.1:17829"))
    )

    async def catalog(cluster):
        assert cluster.kubectl == binary and cluster.kubeconfig == tmp_path / "k3s"
        return {"share": {"node": "office", "directory": "Data"}}

    monkeypatch.setattr("kernel_lab.storage.catalog", catalog)
    with TestClient(create_app(config, tmp_path / "runs"), base_url=LOCAL) as client:
        assert client.get("/api/storage").json() == [{"node": "office", "directory": "Data"}]
        assert "pod" not in client.get("/api/project-options").json()["environments"]


def test_chat_and_sandbox_in_chrome(tmp_path, config):
    """Optional end-to-end check using the real UI, API and isolated command runner."""
    import shutil

    playwright = pytest.importorskip("playwright.sync_api")
    if not shutil.which("google-chrome"):
        pytest.skip("Needs Chrome")

    async def local(settings, directory, prompt, review, handle, event):
        assert not review
        event("thread", uuid4().hex)
        event("model", settings.model)
        event("effort", settings.reasoning_effort)
        result = await handle(dict(kind="bash", command="echo sandbox-ok"))
        assert result["exit"] == 0
        return "Report **complete** <img src=x>"

    with TestClient(create_app(config, tmp_path / "runs", execute=local), base_url=LOCAL) as client:
        with playwright.sync_playwright() as driver:
            browser = driver.chromium.launch(channel="chrome")
            page = browser.new_page(viewport={"width": 1280, "height": 850})
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))

            def serve(route):
                req = route.request
                response = client.request(
                    req.method, req.url, headers=req.headers, content=req.post_data_buffer
                )
                route.fulfill(
                    status=response.status_code, headers=dict(response.headers), body=response.content
                )

            page.route(LOCAL + "/**", serve)
            page.goto(LOCAL)
            timings = page.evaluate(
                """() => testTimings({test_timings: [
                    {suite: "prior", name: "old", seconds: 90, status: "passed", reused: true},
                    {suite: "current", name: "new", seconds: 2, status: "passed"}
                ], reused_tests: {review: "r1", command: 2}})"""
            )
            assert "实跑 1 项，最长 2.00 秒，复用 1 项" in timings and "单项测试来源" in timings
            page.click("#mode")
            dev = page.locator('#panel input[name="developers"]')
            review = page.locator('#panel input[name="reviewers"]')
            assert dev.is_disabled() and review.is_disabled()
            assert dev.input_value() == review.input_value() == "1"
            page.click('input[value="team"]')
            assert dev.is_enabled() and review.is_enabled()
            dev.fill("3")
            review.fill("2")
            page.click('input[value="layers"]')
            assert dev.is_disabled() and review.is_disabled()
            assert dev.input_value() == review.input_value() == "1"
            page.click('input[value="solo"]')
            assert dev.input_value() == "1" and review.input_value() == "0"
            page.click('#panel button[type="submit"]')
            page.click("#choice")
            page.select_option('[data-role="dev"] [data-value="effort"]', "low")
            page.click('#panel button[type="submit"]')
            page.fill("#goal", "Check work")
            page.press("#goal", "Enter")
            page.wait_for_selector("#runActions .good", timeout=15000)
            page.wait_for_selector(".prose strong")
            assert page.locator(".prose img").count() == 0
            assert "低" in page.locator(".identity").inner_text()
            decision = page.evaluate(
                """decisionInfo({request:{kind:'dispatch',redesign_from:'d1v11'},
                   result:{task:'d4',goal:'fresh design'}})"""
            )
            assert decision["title"] == "换人 d1v11 → d4"
            assert decision["summary"] == "fresh design" and decision["target"] == "d4"
            assert (
                page.evaluate(
                    """decisionInfo({request:{kind:'retry',task:'d4'},
                   result:{task:'d4',next:'d4v2'}}).target"""
                )
                == "d4v2"
            )
            page.click('[data-act="workspace"]')
            page.click(".jobs button")
            page.get_by_text("sandbox-ok", exact=True).wait_for()
            page.click('#dockTabs [data-id="nodes"]')
            page.get_by_text("当前服务未配置 Kubernetes 客户端。").wait_for()
            page.click(".newChat")
            page.wait_for_selector("#compose:not([hidden])")
            page.get_by_text("当前服务未配置 Kubernetes 客户端。").wait_for()
            page.fill("#goal", "Draft task")
            page.click("#history button")
            page.wait_for_selector(".reply")
            page.click(".newChat")
            page.wait_for_selector("#compose:not([hidden])")
            assert page.input_value("#goal") == "Draft task"
            page.set_viewport_size({"width": 390, "height": 844})
            page.keyboard.press("Escape")
            page.click("#openRail")
            page.fill("#search", "Check work")
            page.click("#history button")
            assert not page.locator("#rail").is_visible()
            assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
            page.click("#openRail")
            page.click('#rail [data-id="projects"]')
            page.click('[data-act="project-edit"]:not([data-id])')
            page.select_option('[name="repository"]', "two")
            page.fill('[name="key"]', "three")
            page.fill('[name="title"]', "Third")
            page.click('[data-act="project-tab"][data-id="rules"]')
            page.fill('[name="acceptance"]', "Validate a real sample")
            assert page.evaluate("document.querySelector('dialog').scrollWidth <= innerWidth")
            page.click('[data-form="project"] button[type=submit]')
            page.wait_for_selector('#project option[value="three"]', state="attached")
            assert page.input_value("#project") == "three"
            assert page.inner_text("#projectName") == "Third"
            page.click("#openRail")
            page.click('#rail [data-id="projects"]')
            page.click('[data-act="project-edit"][data-id="three"]')
            assert page.input_value('[name="acceptance"]') == "Validate a real sample"
            page.fill('[name="title"]', "Third edited")
            page.click('[data-form="project"] button[type=submit]')
            page.get_by_text("Third edited", exact=True).first.wait_for()
            page.select_option("#project", "one")
            page.wait_for_selector("#history button", state="attached")
            browser.close()
            assert not errors


def test_project_build_reports_are_bounded_read_only_and_project_scoped(config, tmp_path):
    root = tmp_path / "runs"
    folder = root / "insights/one"
    folder.mkdir(parents=True)
    sample = dict(
        project="one",
        base="f" * 40,
        revision="e" * 40,
        profile="abc",
        compile_ms=1234,
        saved_ms=None,
        selected=False,
        objects=100,
        new=0,
        rebuilt=50,
        unknown=0,
        reused=50,
        same_ms=900,
        missing_deps=0,
        same=[f"{i}.o" for i in range(42)],
        changes=[dict(file="api.h", dependent=50, rebuilt=50)],
        fanout=[],
    )
    for name, details in [
        ("1", sample),
        ("2", dict(sample, revision="a" * 40, same=["8.o"])),
        ("wrong", dict(sample, revision="c" * 40, project="two")),
        ("broken", dict(sample, objects="<img>")),
    ]:
        (folder / f"{name}.json").write_text(json.dumps(details))
    with TestClient(create_app(config, root), base_url=LOCAL) as client:
        assert client.get("/api/projects/other/builds").status_code == 404
        assert client.get("/api/projects/two/builds").json() == []
        result = client.get("/api/projects/one/builds").json()
        assert len(result) == 2
        assert all(r["same"][0] == dict(file="8.o", builds=2) for r in result)
        assert max(len(r["same"]) for r in result) == 30
        assert max(r["identical"] for r in result) == 42
        variants = [
            dict(sample, selected=True, targets_sha256="a" * 64),
            dict(sample, selected=True, targets_sha256="b" * 64),
            dict(sample, selected=True, targets_sha256="a" * 64),
            dict(sample, selected=True, targets_sha256="b" * 64, revision="c" * 40),
            dict(sample, selected=True),
            dict(sample, selected=True),
        ]
        for i, item in enumerate(variants):
            (folder / f"selection-{i}.json").write_text(json.dumps(item))
        selected = [r for r in client.get("/api/projects/one/builds").json() if r["selected"]]
        assert len(selected) == 5
        assert sum(r["targets_sha256"] is None for r in selected) == 2
        for item in selected:
            builds = 2 if item["targets_sha256"] == "b" * 64 else 1
            assert all(row["builds"] == builds for row in item["same"])
