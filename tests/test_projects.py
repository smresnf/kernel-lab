"""A saved project can only narrow its registered repository's capabilities."""

import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from kernel_lab import repo
from kernel_lab.config import Settings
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


def test_server_catalog_refresh_without_restart(config, tmp_path):
    root = tmp_path / "runs"
    catalog = tmp_path / "repositories"
    catalog.mkdir()
    upstream = config.projects["old"].repo
    (catalog / "link").symlink_to(upstream, target_is_directory=True)
    (catalog / "not-git").mkdir()
    refs = tmp_path / "resources" / "demo"
    refs.mkdir(parents=True)
    (refs / "private").symlink_to(upstream)
    (refs / "examples").mkdir()
    with TestClient(create_app(config, root), base_url=LOCAL) as client:
        path = "/api/project-options"
        assert set(client.get(path).json()["repositories"]) == {"old", "core"}
        repo.git(catalog, "clone", "--no-local", upstream, "demo")
        source = client.get(path).json()["repositories"]["demo"]
        assert list(source["resources"]) == ["examples"]
        assert source["environments"] == ["local"]
        payload = source["defaults"] | dict(id="demo")
        assert (
            client.post(URL, json=payload | dict(resources=["private"]), headers=POST).status_code == 400
        )
        assert client.post(URL, json=payload, headers=POST).status_code == 201
        assert client.app.state.lab.settings.projects["demo"].resources == {
            "examples": refs / "examples"
        }
    with TestClient(create_app(config, root), base_url=LOCAL) as client:
        assert client.get(URL).json()["projects"][-1]["id"] == "demo"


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
