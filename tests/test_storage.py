"""A storage peer owns its data. Neither staging nor a local cache can impersonate it."""

import asyncio
import json
import runpy
import subprocess
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from kernel_lab import local_inputs, oci, repo
from kernel_lab.config import PodInputs, Project
from kernel_lab.inputs import Projection

DEPLOY = Path(__file__).parents[1] / "deploy"
render = runpy.run_path(str(DEPLOY / "k3s/project_mounts.py"))["render"]
manifests = runpy.run_path(str(DEPLOY / "k3s/storage.py"))["manifests"]


def test_directory_publishes_only_peer_routes(monkeypatch):
    directory = runpy.run_path(str(DEPLOY / "mesh_directory.py"))["directory"]
    fields = {
        "allowed-ips": ["one\t10.85.35.2/32", "two\t10.85.35.4/32"],
        "endpoints": ["one\t[2001:db8::3]:50430", "two\t(none)"],
    }

    def read(args, **kwargs):
        assert args[:-1] == ["/usr/bin/wg", "show", "klwg"]
        return "\n".join(fields[args[-1]])

    monkeypatch.setattr(subprocess, "check_output", read)
    assert directory() == b"one\t10.85.35.2\t[2001:db8::3]:50430\ntwo\t10.85.35.4\t-\n"
    fields["allowed-ips"][0] = "one\t10.85.35.0/24"
    with pytest.raises(ValueError):
        directory()


@pytest.mark.parametrize("node", ["10.85.35.1", "10.85.35.3", "10.85.35.254"])
def test_native_readonly_storage(node):
    pv, pvc = manifests(node, "Models", "shared-data")
    spec = pv["spec"]
    assert spec["claimRef"] == {"name": "shared-data", "namespace": "opensandbox"}
    assert spec["persistentVolumeReclaimPolicy"] == "Retain"
    assert spec["accessModes"] == pvc["spec"]["accessModes"] == ["ReadOnlyMany"]
    assert spec["csi"]["readOnly"]
    assert spec["csi"]["driver"] == "smb.csi.k8s.io"
    assert spec["csi"]["volumeAttributes"] == {"source": f"//{node}/Models"}
    assert set(spec["mountOptions"]) >= {"ro", "seal", "nodev", "noexec", "nosuid", "vers=3.1.1"}
    assert (
        spec["csi"]["nodeStageSecretRef"]["name"] == pvc["spec"]["volumeName"] == pv["metadata"]["name"]
    )
    assert "password" not in json.dumps(pv)


def test_invalid_storage_binding(tmp_path):
    for ip in ["10.85.35.0", "10.85.35.255", "127.0.0.1", "example.test"]:
        with pytest.raises(ValueError):
            manifests(ip, "Data", "models")
    with pytest.raises(ValueError):
        manifests("10.85.35.4", "../other", "models")
    for exports, claims in [
        ({}, {"assets": "data"}),
        ({"assets": tmp_path}, {"assets": "inputs"}),
        ({"assets": tmp_path, "other": tmp_path}, {}),
        ({"assets": tmp_path}, {"assets": "other/claim"}),
        ({"assets": tmp_path / ".."}, {"assets": "data"}),
    ]:
        with pytest.raises(ValueError):
            PodInputs(staging=tmp_path, claim="inputs", exports=exports, export_claims=claims)


def test_direct_exports_are_absent_from_staging(tmp_path):
    config = tmp_path / "lab.toml"
    folder = tmp_path / "generated"
    config.write_text(f"""
[repositories.proj.resources]
testdata = "{tmp_path}/elsewhere/nested"
tool = "{tmp_path}"
[repositories.proj.inputs]
staging = "{tmp_path}"
claim = "staging"
image = "test"
exports = {{ files = "{tmp_path}/elsewhere" }}
export_claims = {{ files = "direct" }}
""")
    render(config, "proj", "Assets", "/srv/files", folder, storage_ip="10.85.35.9")
    assert "//10.85.35.9/Assets" in (folder / "inputs.yaml").read_text()
    assert "10.85.35.9/24" in (folder / "smb.conf").read_text()
    volumes = json.loads((folder / "refs.yaml").read_text())["services"]["shares"]["volumes"]
    assert {v["target"] for v in volumes} == {"/srv/files/inputs", "/srv/files/refs/tool"}


def test_direct_exports_survive_both_cache_modes_and_roles(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    repo.git(src, "init", "-q")
    (src / "test").write_text("source")
    repo.git(src, "add", "test")
    repo.git(src, "commit", "-qm", "example")
    staging = tmp_path / "staging"
    staging.mkdir()
    data = tmp_path / "data"
    resources = {"root": data, "subset": data / "inputs/run/baseline", "extra": data / "more" / "sub"}
    opts = PodInputs(
        staging=staging,
        claim="staging",
        aliases={"root": "/work/.extra/data"},
        exports={"library": data, "nested": data / "more"},
        export_claims={"library": "office", "nested": "another"},
    )
    project = Project(
        name="proj",
        brief="test",
        repo=src,
        pod_development=True,
        resources=resources,
        inputs=opts,
        external=list(resources),
    )
    folder = tmp_path / "run"
    folder.mkdir()
    pack = folder / "base.pack"
    repo.export_pack(src, repo.revision(src), pack)
    with closing(Projection(project, folder, src, {})) as projection:
        projection.cache = SimpleNamespace(resources=[])
        for vols in (projection.development(pack), projection.verification(src, "baseline")):
            local = local_inputs.mounts(projection, vols, [], "source", "digest", "worker")
            shared = oci.shared_volumes(projection, vols)
            assert len(shared) == 4
            assert {v["mountPath"] for v in local if v["pvc"]["claimName"] == "source"} == (
                {"/work"} if vols[0]["mountPath"] == "/work" else {"/tmp/base.pack"}
            )
            for mounts in (vols, local, shared):
                assert {
                    v["mountPath"]: (v["pvc"]["claimName"], v["subPath"])
                    for v in mounts
                    if v["mountPath"] not in ("/work", "/tmp/base.pack")
                } == {
                    "/refs/root": ("office", ""),
                    "/work/.extra/data": ("office", ""),
                    "/refs/subset": ("office", "inputs/run/baseline"),
                    "/refs/extra": ("another", "sub"),
                }
                assert all(v["readOnly"] and not v["pvc"]["createIfNotExists"] for v in mounts)
        assert not (projection.root / "mounts").exists()


def registered_pair():
    pv, pvc = manifests("10.85.35.4", "Models", "lab-models", node_label="machine", directory="D:\\data")
    pvc["metadata"]["uid"] = UID
    pv["spec"]["claimRef"]["uid"] = UID
    pv["status"] = pvc["status"] = {"phase": "Bound"}
    pv["metadata"]["annotations"]["other"] = "not-for-browser"
    return pv, pvc


UID = "9d207cd5-a6bc-4e2b-bbde-3d7308333d58"


def test_only_registered_pairs_can_be_browsed():
    from kernel_lab import storage

    pv, pvc = registered_pair()
    assert storage.registered([pv, pvc], "opensandbox") == {
        "lab-models": dict(
            claim="lab-models",
            uid=UID,
            node="machine",
            directory="D:\\data",
            address="10.85.35.4",
            share="Models",
        )
    }
    assert not storage.registered([pv, pvc], "other")
    for change in (
        lambda pv, pvc: pv["spec"]["csi"].update(readOnly=False),
        lambda pv, pvc: pv["spec"]["csi"].update(driver="other"),
        lambda pv, pvc: pv["spec"]["claimRef"].update(uid="wrong"),
        lambda pv, pvc: pv["metadata"].pop("labels"),
        lambda pv, pvc: pvc["metadata"].pop("labels"),
        lambda pv, pvc: pv["spec"]["mountOptions"].remove("ro"),
        lambda pv, pvc: pvc["status"].update(phase="Pending"),
        lambda pv, pvc: pv["spec"]["csi"]["volumeAttributes"].update(source="//example.com/Models"),
        lambda pv, pvc: pvc["metadata"].update(deletionTimestamp="now"),
    ):
        pv, pvc = registered_pair()
        change(pv, pvc)
        assert not storage.registered([pv, pvc], "opensandbox")
    item = storage.reader_job("browse", "trusted", "lab-models")["spec"]
    assert item["ttlSecondsAfterFinished"] == 0 and item["activeDeadlineSeconds"] <= 180
    spec = item["template"]["spec"]
    c = spec["containers"][0]
    assert spec["volumes"] == [
        dict(name="data", persistentVolumeClaim=dict(claimName="lab-models", readOnly=True))
    ]
    assert not spec["automountServiceAccountToken"]
    assert c["volumeMounts"][0]["readOnly"] and c["securityContext"]["readOnlyRootFilesystem"]
    assert c["securityContext"]["runAsNonRoot"] and not c["securityContext"]["allowPrivilegeEscalation"]


def test_directory_reads_only_share_startup_for_same_volume(monkeypatch):
    from kernel_lab import storage

    async def run():
        browser = storage.Browser(SimpleNamespace(image="reader"))
        entered, release = asyncio.Event(), asyncio.Event()
        jobs = []

        async def kubectl(_, verb, *args, body=None):
            if verb == "create":
                jobs.append(body["metadata"]["name"])
                await asyncio.sleep(0)

        async def read(_, name, request):
            if request["path"] == "slow":
                entered.set()
                await release.wait()
            return {"children": [name]}

        monkeypatch.setattr(local_inputs, "kubectl", kubectl)
        monkeypatch.setattr(storage, "read", read)
        first = SimpleNamespace(uid="a", claim="one", subpath="slow")
        other = SimpleNamespace(uid="b", claim="two", subpath="")
        sibling = SimpleNamespace(uid="a", claim="one", subpath="fast")
        async with asyncio.timeout(2):
            slow = asyncio.create_task(browser.query(first))
            await entered.wait()
            result, shared, again = await asyncio.gather(
                browser.query(other), browser.query(sibling), browser.query(other)
            )
            assert not slow.done() and len(jobs) == 2
            release.set()
            assert await slow == shared and result == again and shared != result
        await browser.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "path",
    [
        "..",
        "./folder",
        "/root",
        "x//a",
        "a/../x",
        "/",
        "a/",
        "a\\.\\b",
        "D:\\data",
        "a/.git",
        "x\nz",
        "\0",
    ],
)
def test_invalid_share_directory(path):
    from kernel_lab.config import SharedDirectory

    with pytest.raises(ValueError):
        SharedDirectory(claim="lab-models", uid=UID, subpath=path)


def test_reader_lists_only_real_directories_and_pages(tmp_path):
    import shutil
    import sys

    from kernel_lab import storage

    if not shutil.which("bwrap"):
        pytest.skip("Needs a read-only bind mount")

    (tmp_path / "sub dir").mkdir()
    (tmp_path / "note").write_text("never list file contents")
    (tmp_path / ".git").mkdir()
    (tmp_path / "outside").symlink_to(tmp_path.parent)
    for n in range(102):
        (tmp_path / "sub dir" / f"文件 {n:03}").mkdir()

    def read(path, after="", readonly=True):
        payload = json.dumps(dict(path=path, list=True, after=after))
        args = [
            "bwrap",
            "--ro-bind",
            "/",
            "/",
            "--dev",
            "/dev",
            "--ro-bind" if readonly else "--bind",
            str(tmp_path),
            str(tmp_path),
            sys.executable,
            "-I",
            "-c",
            storage.LIST.replace("'/share'", repr(str(tmp_path))),
            payload,
        ]
        return json.loads(subprocess.check_output(args))

    assert read("", readonly=False) == {"error": True}
    assert read("") == dict(children=["sub dir"], more=False)
    assert read("note") == read("outside") == read("absent") == {"error": True}
    first = read("sub dir")
    assert len(first["children"]) == 100 and first["more"]
    assert read("sub dir", first["children"][-1]) == dict(children=["文件 100", "文件 101"], more=False)
