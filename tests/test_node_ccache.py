"""K3s places the builder. Neither agent gets write access to a reusable PVC."""

import asyncio
from copy import deepcopy
from types import SimpleNamespace

import pytest

from kernel_lab import cache_files, local_inputs, node_ccache, pods, verification

HEAD = "a" * 40
DEV = node_ccache.Cache("project", "developer", 1000)
REVIEW = node_ccache.Cache("project", "review", 1000, HEAD)
INFO = dict(node="worker", pod="fresh", uid="uid", image="image")


def test_node_project_and_role_boundaries():
    second = node_ccache.Cache("another", "developer", 1000)
    assert (
        len({DEV.claim("worker"), DEV.claim("other"), REVIEW.claim("worker"), second.claim("worker")})
        == 4
    )
    for action in ["load", "save"]:
        helper = REVIEW.helper(INFO, action)
        assert helper["metadata"]["ownerReferences"][0]["uid"] == INFO["uid"]
        spec = helper["spec"]
        assert not spec["automountServiceAccountToken"] and "nodeName" not in spec
        assert [v["persistentVolumeClaim"]["claimName"] for v in spec["volumes"]] == [
            REVIEW.claim("worker"),
            "fresh-kl-compiler",
        ]
        assert [v["persistentVolumeClaim"]["readOnly"] for v in spec["volumes"]] == [
            action == "load",
            action == "save",
        ]
        agent = spec["containers"][0]
        assert agent["args"] == [action, HEAD]
        assert agent["securityContext"]["runAsNonRoot"]
        assert DEV.helper(INFO, action)["spec"]["containers"][0]["args"] == [action, "dev"]
    assert "CCACHE_REMOTE_STORAGE" not in pods.executor_command("value")
    assert node_ccache.STORAGE in pods.executor_command("value", compiler=True)


def test_only_ephemeral_volume_visible_to_compiler():
    spec = dict(
        volumes=[deepcopy(node_ccache.VOLUME)],
        containers=[dict(name="sandbox", volumeMounts=[node_ccache.MOUNT])],
    )
    node_ccache.verify(spec, True)
    with pytest.raises(RuntimeError):
        node_ccache.verify(spec, False)
    spec["initContainers"] = [dict(name="another", volumeMounts=[node_ccache.MOUNT])]
    with pytest.raises(RuntimeError):
        node_ccache.verify(spec, True)
    del spec["initContainers"]
    spec["volumes"][0]["ephemeral"]["volumeClaimTemplate"]["spec"]["dataSource"] = {"name": "private"}
    with pytest.raises(RuntimeError):
        node_ccache.verify(spec, True)


def test_only_flat_regular_cache_files_cross_pods(tmp_path):
    source = tmp_path / "pod"
    source.mkdir()
    store = tmp_path / "persistent"
    item = source / ("a" * 33)
    item.write_bytes(b"\xcc\xacobject")
    (source / "ccache.conf").write_bytes(item.read_bytes())
    (source / ("b" * 33)).symlink_to(item)
    (source / ("c" * 33)).mkdir()
    (source / ("d" * 33)).write_bytes(b"not an object")
    assert cache_files.copy_entries(source, store) == (1, 8)
    assert [x.name for x in store.iterdir()] == [item.name]
    assert cache_files.copy_entries(source, store) == (0, 0)
    item.write_bytes(b"mutated")
    assert (store / item.name).read_bytes() == b"\xcc\xacobject"
    with pytest.raises(ValueError):
        cache_files.sync("load", "../other")


def test_reject_wrong_claim_and_degrade_to_a_miss(monkeypatch):
    async def get(*args, **kwargs):
        assert args[1] == "get"
        return dict(metadata=dict(labels={node_ccache.LABEL: "developer"}), spec=node_ccache.CLAIM)

    monkeypatch.setattr(local_inputs, "kubectl", get)
    info = dict(INFO)
    asyncio.run(REVIEW.sync(None, info, "load"))
    assert "error" in info["node_ccache"]["load"]


def test_controlled_command_only_not_live_or_review(monkeypatch):
    calls = []

    async def execute(executor, pod, command, seconds):
        calls.append(command)
        return dict(exit=0, timeout=False, output="")

    monkeypatch.setattr(verification, "execute", execute)

    async def run():
        for use in (True, False):
            await verification.run_checks(
                None,
                "pod",
                SimpleNamespace(seconds=20, command="build"),
                (),
                "dev",
                (),
                "targeted",
                None,
                compiler=use,
            )

    asyncio.run(run())
    assert node_ccache.STORAGE in calls[0] and node_ccache.STORAGE not in calls[1]


def test_empty_worker_has_no_provisioning_on_read(monkeypatch):
    calls = []

    async def api(executor, *args, body=None):
        calls.append(args[0])
        if args[0] == "create":
            return body

    monkeypatch.setattr(local_inputs, "kubectl", api)
    info = dict(INFO)
    asyncio.run(DEV.sync(None, info, "load"))
    assert calls == ["get"] and info["node_ccache"]["load"]["entries"] == 0
    assert asyncio.run(DEV.volume(None, info["node"], "save"))
    assert calls == ["get", "get", "create"]


def test_team_members_receive_no_compiler_volume(tmp_path):
    from kernel_lab import oci

    data = oci.ImageInputs([], [], "layout", "image@sha256:" + "c" * 64, compiler=REVIEW)
    result = dict(
        executor=dict(revision=HEAD, baseline="b" * 40, input_sha256={}), results_sha256="c" * 64
    )
    team = verification.ReviewTeam()
    team.stage_result(None, None, data, tmp_path, result, b"{}")
    assert data.compiler and not team.volumes.compiler
    assert "kl-compiler" not in team.volumes.labels()


def test_concurrent_first_publication_checks_winning_binding(monkeypatch):
    reads = iter(
        [
            None,
            dict(
                metadata=dict(
                    labels={node_ccache.LABEL: "review"},
                    annotations={"volume.kubernetes.io/selected-node": "other-node"},
                ),
                spec=node_ccache.CLAIM,
            ),
        ]
    )

    async def race(executor, verb, *args, body=None):
        if verb == "create":
            raise RuntimeError("AlreadyExists")
        return next(reads)

    monkeypatch.setattr(local_inputs, "kubectl", race)
    with pytest.raises(RuntimeError, match="节点"):
        asyncio.run(REVIEW.volume(None, "worker", "save"))


def test_no_backend_write_for_unchanged_hits(tmp_path):
    first = tmp_path / "first"
    store = tmp_path / "cache"
    second = tmp_path / "second"
    first.mkdir()
    (first / ("d" * 33)).write_bytes(b"\xcc\xacfirst")
    assert cache_files.copy_entries(first, store)[0] == 1
    assert cache_files.copy_entries(store, second)[0] == 1
    assert cache_files.copy_entries(second, store) == (0, 0)
    (second / ("e" * 33)).write_bytes(b"\xcc\xacsecond")
    assert cache_files.copy_entries(second, store)[0] == 1
    assert len(list(store.iterdir())) == 2
