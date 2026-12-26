"""A saved project can only narrow its registered repository's capabilities."""

import asyncio
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from kernel_lab import agent, repo, sources
from kernel_lab.config import Access, Launch, Mount, PodInputs, Project, Repository, Settings
from kernel_lab.projects import Projects, Selection
from kernel_lab.runtime import Lab
from kernel_lab.web import create_app

LOCAL = "http://127.0.0.1"
POST = {"X-Kernel-Lab": "1"}
URL = "/api/projects"


@pytest.fixture
def config(tmp_path):
    source = tmp_path / "repo"
    source.mkdir()
    repo.git(source, "init", "-qb", "main")
    (source / "file").write_text("committed")
    repo.git(source, "add", "file")
    repo.git(source, "commit", "-qm", "initial")
    (source / "file").write_text("dirty")
    sample = tmp_path / "sample"
    sample.write_text("read-only")
    return Settings(
        projects={"old": dict(repo=source, name="Old", brief="Keep", checks={"test": "true"})},
        repositories={
            "core": dict(
                name="Core",
                repo=source,
                brief="Develop",
                resources={"sdk": sample, "models": tmp_path / "repo"},
                checks={"smoke": "echo private-test", "full": "false"},
                pod_development=True,
                inputs=dict(claim="lab", staging=tmp_path, aliases={"sdk": "/usr/local/sdk"}),
                pod_check=dict(
                    image="review",
                    seconds=600,
                    command="private-verifier",
                    suites={"optional": "private-suite"},
                    parallel_review=True,
                ),
            )
        },
        pool=dict(key_file=tmp_path / "private-key", image="pool", domain="127.0.0.1:1234"),
        executor=dict(
            image="build",
            kubectl=tmp_path / "bin",
            kubeconfig=tmp_path / "private-config",
            cpu=4,
            memory_mb=4096,
        ),
    )


def create(client, **overrides):
    defaults = client.get("/api/project-options").json()["repositories"]["core"]["defaults"]
    return client.post(URL, json=defaults | {"id": "test"} | overrides, headers=POST)


def test_rename_preserves_toml_repository_and_mixed_mounts(config, tmp_path):
    source = config.projects["old"].repo
    repo.git(source, "branch", "release")
    other = tmp_path / "other"
    repo.branch(source, other)
    repo.git(other, "tag", "v1")
    sample = tmp_path / "sample"
    config.projects["old"] = Project(
        repo=source,
        name="Original",
        brief="fixture",
        main=Repository(location=str(source), ref="release", purpose="交付目标"),
        resources={"ref": other, "sample": sample},
        mounts={
            "ref": Mount(
                name="ref",
                location=str(other),
                ref="v1",
                purpose="对照库",
                target="/vendor/engine",
                use_alias=False,
            )
        },
    )
    root = tmp_path / "runs"
    with TestClient(create_app(config, root), base_url=LOCAL) as client:
        options = client.get("/api/project-options").json()
        original = options["projects"]["old"]
        assert original["main"]["ref"] == "release" and original["main"]["purpose"] == "交付目标"
        assert not original["resources"] and len(original["mounts"]) == 2
        declared = options["repositories"]["old"]["resources"]["ref"]
        assert declared["purpose"] == "对照库" and declared["ref"] == "v1" and not declared["use_alias"]
        client.post(URL + "/old", headers=POST, json=original | {"name": "Edited"}).raise_for_status()
    manager = Projects(config, root)
    updated = manager.settings.projects["old"]
    assert updated.main == config.projects["old"].main and updated.name == "Edited"
    assert updated.mounts["ref"] == config.projects["old"].mounts["ref"]
    assert updated.resources["sample"] == sample and updated.target("sample") == "/refs/sample"
    assert updated.external == ["ref"]


def test_picker_requires_a_confirmed_root_and_preserves_replaced_subpath(config, tmp_path, monkeypatch):
    import shutil

    from kernel_lab import storage

    playwright = pytest.importorskip("playwright.sync_api")
    if not shutil.which("google-chrome"):
        pytest.skip("Needs Chrome")
    uid = str(uuid4())
    share = dict(
        claim="models", uid=uid, node="worker", share="samples", directory="Data", address="10.85.35.4"
    )
    ref = dict(claim=share["claim"], uid=str(uuid4()), subpath="NIST")
    project = config.projects["old"]
    project.pod_development = True
    project.mounts = {"cases": Mount(name="cases", shared=ref, target="/samples")}
    reads = []

    async def catalog(_):
        return {"models": share}

    async def query(self, item, **options):
        reads.append(item.subpath)
        return dict(children=["step"] if item.subpath == "NIST" else [], more=False)

    monkeypatch.setattr(storage, "catalog", catalog)
    monkeypatch.setattr(storage.Browser, "query", query)
    with (
        TestClient(create_app(config, tmp_path / "runs"), base_url=LOCAL) as client,
        playwright.sync_playwright() as driver,
    ):
        browser = driver.chromium.launch(channel="chrome")
        page = browser.new_page()
        page.set_default_timeout(5000)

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
        page.click("#rail [data-id=projects]")
        page.click("[data-act=project-edit][data-id=old]")
        page.click("[data-act=project-tab][data-id=directories]")
        row = page.locator(".mountRow")
        path = row.locator("[name=subpath]")
        row.locator("[name=storageNode]").select_option(share["address"])
        assert path.input_value() == "NIST"
        path.fill("")
        submit = page.locator('[data-form="project"] button[type=submit]')
        submit.click()
        assert not reads and not path.evaluate("el => el.validity.valid")
        whole = row.locator("[name=wholeShare]")
        whole.check()
        assert path.evaluate("el => el.validity.valid")
        path.fill("NIST")
        row.locator("[data-browse]").click()
        row.locator(".folderItems button").first.click()
        row.locator("button.primary").wait_for()
        submit.click()
        assert not path.evaluate("el => el.validity.valid") and path.input_value() == "NIST"
        assert reads == ["NIST", "NIST/step"]
        row.locator("button.primary").click()
        assert path.input_value() == "NIST/step"
        with page.expect_response(LOCAL + URL + "/old") as saved:
            submit.click()
        assert saved.value.ok
        actual = client.app.state.lab.settings.projects["old"].shared["cases"]
        assert actual.uid == uid and actual.subpath == "NIST/step"
        browser.close()


def test_project_create_edit_reload_and_launch(config, tmp_path):
    root = tmp_path / "runs"
    with TestClient(create_app(config, root), base_url=LOCAL) as client:
        assert [p["id"] for p in client.get(URL).json()["projects"]] == ["old"]
        options = client.get("/api/project-options")
        assert "private-" not in options.text
        assert options.json()["repositories"]["core"]["resources"]["sdk"]["required"]
        assert client.post(URL, json={}).status_code == 403
        created = create(
            client, id="core", cpu=2, memory_mb=2048, seconds=150, resources=["sdk"], checks=["smoke"]
        )
        assert created.status_code == 201 and created.json() == {"id": "core"}
        data = client.get(URL).json()["projects"][1]
        assert data["pod_development"] and data["pod_cpu"] == 2 and data["pod_memory"] == 2048
        assert data["checks"] == ["smoke", "Pod · 受控测试"]
        assert list(data["resources"]) == ["sdk"]
        assert client.app.state.lab.settings.projects["core"].pod_check.seconds == 150
        assert client.app.state.lab.settings.executor.cpu == 4
        settings = client.app.state.lab.settings
        assert settings.development_settings(settings.projects["core"]).pod_cpu == 2
        assert settings.development_settings(settings.projects["core"]).pod_memory_mb == 2048
        assert settings.pod_memory_mb == 4096
        assert create(client, id="core").status_code == 400
        assert "private-" not in (root / "projects.json").read_text()
        assert client.post(URL + "/core/harness", headers=POST, json=data["harness"]).is_success
    assert list(config.projects) == ["old"] and config.repositories["core"].pod_check.seconds == 600

    async def local(settings, directory, prompt, review, handle, event, **kwargs):
        event("thread", uuid4().hex)
        return "No change"

    with TestClient(create_app(config, root, execute=local), base_url=LOCAL) as client:
        choice = client.get("/api/project-options").json()["projects"]["core"]
        assert choice["cpu"] == 2 and choice["seconds"] == 150
        updated = choice | dict(
            name="Local",
            acceptance="Check edges",
            environment="local",
            resources=["models"],
            cpu=None,
            memory_mb=None,
            seconds=None,
            parallel_review=False,
        )
        assert client.post(URL + "/core", json=updated, headers=POST).is_success
        spec = dict(project="core", goal="inspect", developers=1, reviewers=0, request_id=str(uuid4()))
        run = client.post("/api/runs", json=spec, headers=POST).json()
        assert run["base"] == repo.revision(config.repositories["core"].repo)
        snapshot = root / run["id"] / "project.json"
        saved = json.loads(snapshot.read_text())
        assert "Check edges" in saved["brief"] and list(saved["resources"]) == ["models"]
        assert (
            saved["checks"] == {"smoke": "echo private-test"}
            and not saved["inputs"]
            and not saved["pod_check"]
        )
    with TestClient(create_app(config, root), base_url=LOCAL) as client:
        projects = client.get(URL).json()["projects"]
        assert [p["name"] for p in projects] == ["Old", "Local"]
        assert projects[1]["harness"] == data["harness"]
        assert client.get("/api/runs/" + run["id"]).status_code == 200
        assert client.post(URL + "/core", json=choice, headers=POST).is_success
        assert json.loads(snapshot.read_text()) == saved
        assert (config.repositories["core"].repo / "file").read_text() == "dirty"


@pytest.mark.parametrize(
    "override",
    [
        dict(id="../bad"),
        dict(id="old"),
        dict(repository="unknown"),
        dict(repo="/etc"),
        dict(inputs={}),
        dict(command="whoami"),
        dict(checks=["smoke", "smoke"]),
        dict(checks=["other"]),
        dict(resources=["models"]),
        dict(resources=["sdk", "other"]),
        dict(cpu=5),
        dict(memory_mb=4097),
        dict(seconds=601),
        dict(environment="local"),
        dict(environment="custom"),
        dict(brief=" "),
        dict(brief="a" * 4000, acceptance="b"),
    ],
)
def test_reject_invalid_project(config, tmp_path, override):
    root = tmp_path / "runs"
    with TestClient(create_app(config, root), base_url=LOCAL) as client:
        assert create(client, **override).status_code in [400, 422]
        assert list(client.app.state.lab.settings.projects) == ["old"]
        assert not (root / "projects.json").exists()


def test_preserve_active_project_and_delivery_identity(config, tmp_path):
    root = tmp_path / "runs"
    with TestClient(create_app(config, root), base_url=LOCAL) as client:
        assert create(client).is_success
        lab = client.app.state.lab
        choices = client.get("/api/project-options").json()["projects"]
        saved = (root / "projects.json").read_bytes()
        lab.active["busy"] = SimpleNamespace(spec=SimpleNamespace(project="test"))
        try:
            assert client.post(URL + "/test", json=choices["test"], headers=POST).status_code == 400
        finally:
            lab.active.pop("busy")
        assert client.post(URL + "/test", json=choices["old"], headers=POST).status_code == 400
        assert (root / "projects.json").read_bytes() == saved
        assert client.post(URL + "/old", json=choices["old"] | {"checks": []}, headers=POST).is_success
        assert lab.settings.projects["old"].checks == {}
        assert config.projects["old"].checks == {"test": "true"}
    del config.repositories["core"]
    with TestClient(create_app(config, root), base_url=LOCAL) as client:
        assert [p["id"] for p in client.get(URL).json()["projects"]] == ["old"]
        assert "test" in client.get("/api/project-options").json()["unavailable"]
        assert "test" in json.loads((root / "projects.json").read_text())


def test_missing_authorized_input_and_stale_harness(config, tmp_path):
    root = tmp_path / "runs"
    with TestClient(create_app(config, root), base_url=LOCAL) as client:
        assert create(client).is_success
        options = client.get("/api/project-options").json()
        choice = options["projects"]["test"]
        harness = client.get(URL).json()["projects"][-1]["harness"]
        assert client.post(
            URL + "/test/harness", json=harness | dict(check_suite="optional"), headers=POST
        ).is_success
        local = choice | dict(environment="local", seconds=None, parallel_review=False)
        assert client.post(URL + "/test", json=local, headers=POST).status_code == 400
        config.repositories["core"].resources["sdk"].unlink()
        assert create(client, id="other").status_code == 400
        assert not client.get("/api/project-options").json()["repositories"]["core"]["resources"]["sdk"][
            "exists"
        ]


def test_explicit_sources_reload_and_run(config, tmp_path):
    root = tmp_path / "runs"
    upstream = config.projects["old"].repo
    directory = tmp_path / "any authorized folder"
    directory.mkdir()
    config.access = Access(roots=[directory])
    primary, other, docs = directory / "app", directory / "lib", directory / "docs"
    docs.mkdir()
    (docs / "sample").write_text("note")
    payload = dict(
        id="demo",
        name="Demo",
        brief="Shared",
        environment="local",
        main=dict(location=str(primary), ref="release", purpose="交付这里"),
        mounts=[
            dict(
                name="library", location=str(other), ref="main", target="/vendor/lib", purpose="实现对照"
            ),
            dict(name="manual", location=str(docs), target="/example data", purpose="读取案例"),
        ],
    )
    with TestClient(create_app(config, root), base_url=LOCAL) as client:
        for target in (primary, other):
            repo.git(directory, "clone", "--no-local", upstream, target)
        sha = repo.revision(primary)
        repo.git(primary, "tag", "release", sha)
        repo.git(primary, "commit", "--allow-empty", "-qm", "new")
        (other / "file").write_text("dirty")
        (other / "extra").write_text("private")
        options = client.get("/api/project-options").json()
        assert options["roots"] == [str(directory)] and set(options["repositories"]) == {"old", "core"}
        assert client.post(URL, json=payload, headers=POST).status_code == 201
    manager = Projects(config, root)
    project = manager.settings.projects["demo"]
    assert project.resources == {"library": other, "manual": docs}
    assert project.target("manual") == "/example data"
    assert repo.revision(primary) != sha
    results = []

    async def local(settings, directory, prompt, review, handle, event, **kw):
        event("thread", uuid4().hex)
        results.append(
            (
                prompt,
                await handle(
                    dict(
                        kind="bash",
                        command="""
set -e
test "$(cat file)" = committed
test "$(cat '/example data/sample')" = note
test ! -w '/example data/sample'
test ! -w /vendor/lib/file
test ! -e /vendor/lib/extra
test ! -e /refs/library
git -C /vendor/lib rev-parse HEAD
cat /vendor/lib/file""",
                    )
                ),
            )
        )
        return "No change"

    async def run():
        lab = Lab(manager.settings, root, execute=local)
        rec = lab.start(
            Launch(request_id=uuid4(), project="demo", goal="read", developers=1, reviewers=0)
        )
        assert rec["base"] == sha
        await lab.active[rec["id"]].task
        return json.loads((root / rec["id"] / "project.json").read_text())

    snapshot = asyncio.run(run())
    assert len(results) == 1
    prompt, result = results[0]
    assert result["exit"] == 0 and sha in result["output"] and "committed" in result["output"]
    assert snapshot["revisions"] == {"library": sha}
    pinned = Project.model_validate(snapshot)
    row = dict(name="dev", base=sha, sha=sha, checks=[])
    spec = SimpleNamespace(goal="test", reviewers=1)
    for message in [
        prompt,
        agent.pod_prompt(pinned, spec, row),
        agent.pod_review_prompt(pinned, spec, row, {"output": ""}),
    ]:
        assert all(
            text in message
            for text in (
                "交付这里",
                "实现对照",
                "读取案例",
                "/vendor/lib",
                "/example data",
                "release",
                sha,
            )
        )
        assert str(directory) not in message
    repo.git(other, "commit", "-qam", "move")
    next_version = sources.pin(project, root / "next")
    assert next_version.revisions == {"library": repo.revision(other)}
    assert next_version.revisions != pinned.revisions
    assert (pinned.resources["library"] / "file").read_text() == "committed"
    assert (next_version.resources["library"] / "file").read_text() == "dirty"
    with TestClient(create_app(config, root), base_url=LOCAL) as client:
        assert client.get(URL).json()["projects"][-1]["id"] == "demo"


def test_mount_boundaries_and_removed_presets(config, tmp_path):
    directory = tmp_path / "inputs"
    directory.mkdir()
    (directory / "link").symlink_to(tmp_path / "repo")
    config.access = Access(roots=[directory], git_hosts=["github.com"])
    allowed = dict(name="assets", location=str(directory), target="/assets")
    with TestClient(create_app(config, tmp_path / "runs"), base_url=LOCAL) as client:
        for bad in (
            dict(location=str(directory / "link")),
            dict(location=str(tmp_path)),
            dict(location=str(directory / ".ssh")),
            dict(location=str(directory / "../repo")),
            dict(target="/work/sub"),
            dict(target="/"),
            dict(target="/usr"),
            dict(target="/dev/test"),
            dict(target="/var/run"),
            dict(target="/a/../b"),
            dict(target="relative"),
            dict(target="/a//b"),
            dict(ref="main~1"),
            dict(ref="main", location="https://user@github.com/org/project"),
            dict(ref="HEAD", location="https://other.invalid/org/project"),
        ):
            assert create(client, resources=[], mounts=[allowed | bad]).status_code == 400, bad
        for extra in [dict(target="/another"), dict(name="more", target="/assets/sub")]:
            assert create(client, resources=[], mounts=[allowed, allowed | extra]).status_code == 400
        assert create(client, resources=[], mounts=[allowed]).status_code == 201
        p = client.app.state.lab.settings.projects["test"]
        assert p.inputs.aliases == {} and p.excluded == ["models", "sdk"]
        assert p.resources == {"assets": directory} and p.external == ["assets"]
        assert "/usr/local/sdk" not in p.instructions()


def test_https_source_uses_private_mirror(config, tmp_path):
    access = Access(git_hosts=["github.com"])
    url = "https://github.com/example/repo.git"
    path = sources.source_path(access, Repository(location=url), tmp_path)
    assert path.parent == tmp_path / "git" and len(path.name) == 64
    for invalid in (
        "http://github.com/example/repo",
        "https://github.com:444/org/repo",
        url + "?auth=secret",
        url + "#test",
        "https://github.com/a/../b",
    ):
        with pytest.raises(ValueError):
            sources.remote_id(invalid, access)


def test_catalog_only_and_volume_bundle(config, tmp_path):
    config.projects = {}
    source = config.repositories["core"]
    source.inputs.node_cache = tmp_path / "cache.json"
    source.inputs.image = "dev"
    with TestClient(
        create_app(Settings.model_validate(config.model_dump()), tmp_path / "runs"), base_url=LOCAL
    ) as client:
        assert not client.get(URL).json()["projects"]
        assert create(client, resources=["sdk"]).status_code == 400
        assert create(client).is_success
        assert client.get(URL).json()["projects"][0]["id"] == "test"


def test_pod_mounts_use_subpaths_and_validate_the_pinned_commit(config, tmp_path):
    import hashlib
    from contextlib import closing

    from kernel_lab.inputs import Projection

    data = tmp_path / "datasets"
    data.mkdir()
    subset = data / "subset"
    subset.mkdir()
    local = tmp_path / "manual"
    local.write_text("notes")
    root = tmp_path / "runs"
    root.mkdir()
    config.default_inputs = PodInputs(claim="pvc", staging=tmp_path, exports={"samples": data})
    config.access = Access(roots=[tmp_path])
    ref = tmp_path / "comparison"
    source = config.projects["old"].repo
    repo.git(tmp_path, "clone", "--no-local", source, ref)
    request = Selection(
        name="test",
        brief="read",
        environment="pod",
        main={"location": str(source)},
        mounts=[
            dict(name="lib", location=str(ref), ref="main", target="/vendor/lib"),
            dict(name="manual", location=str(local), target="/guides/help"),
            dict(name="cases", location=str(subset), target="/datasets/selected"),
        ],
    )
    project = Projects(config, root).prepare(request)
    with closing(Projection(project, root / "case", source, {})) as proj:
        local.write_text("updated")
        assert (proj.root / "mounts" / "manual").read_text() == "notes"
        mounts = proj.verification(source, "baseline")
        by_path = {v["mountPath"]: v["subPath"] for v in mounts}
        assert by_path["/vendor/lib"].startswith("inputs/references/")
        assert by_path["/guides/help"] == "inputs/case/mounts/manual"
        assert by_path["/datasets/selected"] == "refs/samples/subset"
        assert all(v["readOnly"] for v in mounts)
        digest = hashlib.sha256((repo.revision(ref) + "\n").encode()).hexdigest()
        assert proj.pinned_paths() == {"/vendor/lib/.git/HEAD": digest}
        assert json.loads(proj.manifest(mounts))["refs"] == proj.pinned_paths()
    assert not (tmp_path / "case").exists() and local.read_text() == "updated"


def test_registered_subdirectory_browse_save_and_reload(config, tmp_path, monkeypatch):
    from contextlib import closing

    from kernel_lab import storage, verification
    from kernel_lab.inputs import Projection, shared_volumes

    root = tmp_path / "runs"
    ref = dict(claim="kl-models", uid=str(uuid4()), subpath="fixtures/STEP data")
    share = dict(
        node="files",
        share="models",
        directory="D:\\models",
        address="10.85.35.7",
        claim=ref["claim"],
        uid=ref["uid"],
    )
    selected = dict(name="cases", shared=ref, target="/samples/step", purpose="reproduce STEP cases")
    reads = []

    async def catalog(executor):
        return {ref["claim"]: share}

    async def query(self, item, **options):
        reads.append((item.subpath, options))
        if item.subpath == "gone":
            raise ValueError("目录不存在")
        return dict(children=["next"], more=False)

    monkeypatch.setattr(storage, "catalog", catalog)
    monkeypatch.setattr(storage.Browser, "query", query)
    with TestClient(create_app(config, root), base_url=LOCAL) as client:
        assert client.get("/api/storage").json() == [share]
        assert client.post("/api/storage/directories", json=ref).status_code == 403
        assert (
            client.post(
                "/api/storage/directories", headers=POST, json=ref | {"claim": "lab"}
            ).status_code
            == 400
        )
        assert not reads
        assert client.post("/api/storage/directories", headers=POST, json=ref).json()["children"] == [
            "next"
        ]
        for bad in (
            {"location": "/mnt/host"},
            {"ref": "HEAD"},
            {"target": "/work/hide"},
            {"shared": ref | {"subpath": "gone"}},
            {"shared": ref | {"claim": "lab"}},
            {"shared": ref | {"claim": "not-registered"}},
            {"shared": ref | {"uid": str(uuid4())}},
        ):
            assert create(client, resources=[], mounts=[selected | bad]).status_code in {400, 422}
        assert (
            create(
                client,
                resources=[],
                mounts=[selected],
                environment="local",
                cpu=None,
                memory_mb=None,
                seconds=None,
                parallel_review=False,
            ).status_code
            == 400
        )
        assert create(client, resources=[], mounts=[selected]).status_code == 201
        assert reads[-1] == (ref["subpath"], {})
        assert "D:\\\\" not in (root / "projects.json").read_text()
    with TestClient(create_app(config, root), base_url=LOCAL) as client:
        project = client.app.state.lab.settings.projects["test"]
        saved = client.get("/api/project-options").json()["projects"]["test"]["mounts"][0]
        assert (
            saved["location"] is None
            and saved["shared"] == ref
            and saved["purpose"] == selected["purpose"]
        )
        assert not project.resources and project.resource_names == ["cases"]
        assert (
            "/samples/step" in project.instructions() and selected["purpose"] in project.instructions()
        )
        assert not sources.pin(project, tmp_path).resources
        (volume,) = shared_volumes(project)
        assert volume["pvc"] == {"claimName": ref["claim"], "createIfNotExists": False}
        assert (
            volume["readOnly"]
            and volume["mountPath"] == "/samples/step"
            and volume["subPath"] == "fixtures/STEP data"
        )
        folder = root / "private"
        folder.mkdir()
        base = folder / "base"
        mounts = repo.prepare(project.repo, base, repo.revision(project.repo))
        with closing(Projection(project, folder, base, mounts)) as proj:
            volumes = proj.verification(base, "baseline")
            assert volumes[-1] == volume
            assert "shared" not in json.loads(proj.manifest([]))
            expected = dict(
                cases=dict(target="/samples/step", subpath=ref["subpath"], claim=ref["claim"])
            )
            assert json.loads(proj.manifest(volumes))["shared"] == expected
            tests, _, hashes = verification.stage(proj, volumes, project.pod_check, {}, b"", None, None)
            assert json.loads((tests / "shared.json").read_bytes()) == expected
            assert "/tests/shared.json" in hashes
        assert client.get("/api/projects").json()["projects"][-1]["resources"]["cases"]["shared"] == ref
        share["uid"] = str(uuid4())
        with pytest.raises(ValueError, match="共享目录"):
            asyncio.run(storage.authorize(config.executor, project.shared.values()))
