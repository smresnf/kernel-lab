import asyncio
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from kernel_lab import git_checkout, local_inputs, oci, pods, verification, workspaces
from kernel_lab.config import PodCheck


def test_round_reuses_only_successfully_released_isolated_workspaces(tmp_path, monkeypatch):
    executor = SimpleNamespace(workspace_class="local-path")
    owner = workspaces.Round(executor, tmp_path)
    calls = []

    async def kubectl(executor, *args, body=None):
        calls.append((args, body))

    monkeypatch.setattr(local_inputs, "kubectl", kubectl)

    async def run():
        async with owner.lease("dev", "d1", restore=False) as first:
            assert not first.prior
            first.result = dict(tree="tree", pod="pod1")
            async with owner.lease("dev", "d2", restore=True) as other:
                assert other.claim != first.claim
            assert calls[0][1]["spec"]["accessModes"] == ["ReadWriteOnce"]
            assert owner.marker.read_text() == owner.owner
        async with owner.lease("dev", "d1", restore=True) as second:
            assert second.claim == first.claim and second.prior == first.result
            assert calls[-1][0][:3] == ("wait", "--for=delete", "pod/pod1")
            assert [m["mountPath"] for m in second.volumes("developer")] == ["/work", "/out"]
            with pytest.raises(ValueError):
                second.volumes("review")
            # A failed session cannot supply a later Pod.
        async with owner.lease("dev", "d1", restore=True) as third:
            assert third.claim != first.claim and not third.prior
        async with owner.lease("build", "sha", restore=True, create=False) as miss:
            assert miss is None
        async with owner.lease("build", "sha", restore=False) as producer:
            assert not producer.volumes("review")[0]["readOnly"]
            producer.result = dict(sha256="f" * 64, pod="producer")
        async with owner.lease("build", "sha", restore=True, create=False) as consumer:
            assert consumer.volumes("review")[0]["readOnly"]
            assert consumer.claim == producer.claim
            with pytest.raises(ValueError):
                consumer.volumes("developer")
            consumer.result = dict(sha256="f" * 64, pod="consumer")
        await owner.discard_build("sha", producer.claim)
        assert calls[-1][0][:3] == ("delete", "pvc", producer.claim)
        async with owner.lease("build", "sha", restore=True, create=False) as miss:
            assert miss is None
        await owner.close()
        assert calls[-1][0][:4] == ("delete", "pvc", "-l", f"{workspaces.OWNER}={owner.owner}")
        assert not owner.marker.exists()

    asyncio.run(run())


def test_legacy_layout_and_disabled_storage_do_not_create_claims(tmp_path):
    executor = SimpleNamespace(workspace_class="local-path")
    owner = workspaces.Round(executor, tmp_path)

    async def run():
        row = dict(lane="d1")
        async with owner.development(row, [dict(mountPath="/work/vendor")]) as legacy:
            assert legacy is None
        executor.workspace_class = ""
        async with owner.development(row, []) as disabled:
            assert disabled is None
        assert not owner.marker.exists()

    asyncio.run(run())


def test_interrupted_cleanup_is_scoped_and_retriable(tmp_path, monkeypatch):
    marker = tmp_path / workspaces.MARKER
    marker.write_text("f" * 32)
    calls = []

    async def kubectl(executor, *args):
        calls.append(args)
        if len(calls) == 1:
            raise RuntimeError("Unavailable")

    monkeypatch.setattr(local_inputs, "kubectl", kubectl)
    asyncio.run(workspaces.release(None, marker))
    assert marker.exists()
    asyncio.run(workspaces.release(None, marker))
    assert not marker.exists() and calls[0] == calls[1]
    marker.write_text("bad")
    asyncio.run(workspaces.release(None, marker))
    assert marker.exists() and len(calls) == 2


def test_private_mount_is_the_only_writable_claim_and_only_for_its_owner():
    dev = workspaces.Mount("development", "dev").volumes("developer")

    def mount(v):
        return dict(name="private", mountPath=v["mountPath"], subPath=v["subPath"])

    init = dict(name=oci.CHECKOUT, volumeMounts=[dict(name="private", mountPath="/kl-private")])
    spec = dict(
        volumes=[dict(name="private", persistentVolumeClaim=dict(claimName="development"))],
        containers=[dict(name="sandbox", volumeMounts=[mount(v) for v in dev])],
        initContainers=[init],
    )
    pods.verify_volumes(spec, [], dev, initialize=True)
    with pytest.raises(RuntimeError):
        pods.verify_volumes(spec, [], dev)
    with pytest.raises(RuntimeError):
        pods.verify_volumes(spec, [])
    init["name"] = "sidecar"
    with pytest.raises(RuntimeError):
        pods.verify_volumes(spec, [], dev, initialize=True)


def test_initialize_once_before_the_read_only_mounts(tmp_path):
    git_checkout.initialize(tmp_path, ["nested/deps"])
    assert (tmp_path / "work/nested/deps").is_dir()
    (tmp_path / "out/repro").write_text("ok")
    git_checkout.initialize(tmp_path, ["new"])
    assert (tmp_path / "out/repro").read_text() == "ok" and not (tmp_path / "work/new").exists()
    root = tmp_path / "another"
    root.mkdir()
    with pytest.raises(RuntimeError):
        git_checkout.initialize(root, ["../outside"])


def test_snapshot_key_and_receipt_require_the_same_frozen_inputs():
    check = PodCheck(image="example", command="check", verifier=Path("/check"), build_snapshot=True)
    image = oci.ImageInputs([], [], "layout", "frozen")
    files = {"/tests/verify.py": "digest", "/tests/changes.json": "c", "/tests/base/lib": "a"}
    key = verification.build_key(check, image, files, "base", "head")
    history = {"/tests/costs.json": "new", "/tests/prior.zip": "x", "/tests/prior/repro": "probe"}
    assert verification.build_key(check, image, files | history, "base", "head") == key
    for path in files:
        assert verification.build_key(check, image, files | {path: "other"}, "base", "head") != key
    assert verification.build_key(check, image, files, "base", "merge") != key
    assert verification.build_key(check, replace(image, reference="new"), files, "base", "head") != key
    digest = "f" * 64
    restored = workspaces.Mount("test", "build", dict(sha256=digest))
    output = "KL_BUILD_RESTORED " + digest
    assert verification.snapshot_receipt(restored, key, output)["sha256"] == digest
    for bad in ("", output + "\n" + output, output[:-1] + "0", "KL_BUILD_SAVED " + digest):
        with pytest.raises(RuntimeError):
            verification.snapshot_receipt(restored, key, bad)


@pytest.mark.parametrize("image", [False, True])
def test_development_places_legacy_source_with_existing_work_volume(tmp_path, monkeypatch, image):
    from contextlib import asynccontextmanager

    owner = workspaces.Round(SimpleNamespace(workspace_class="local-path"), tmp_path)
    projection = SimpleNamespace(git_cache=image)
    observed = []

    async def kubectl(*args, **kwargs):
        pass

    @asynccontextmanager
    async def localize(executor, pr, volumes, **options):
        observed.append(options)
        yield volumes

    monkeypatch.setattr(local_inputs, "kubectl", kubectl)
    monkeypatch.setattr(local_inputs, "localize", localize)

    async def run():
        row = dict(lane="d1", base="candidate")
        async with owner.development_inputs(row, projection, [], tmp_path) as (_, first):
            first.result = dict(pod="pod1", node="worker-a", tree="tree")
        async with owner.development_inputs(dict(row, resume="thread"), projection, [], tmp_path) as (
            _,
            again,
        ):
            assert again.claim == first.claim
        async with owner.development_inputs(
            dict(row, port=dict(conflicts=["a.h"])), projection, [], tmp_path
        ):
            pass
        assert observed[0]["node"] is None
        assert observed[1]["node"] == (None if image else "worker-a")
        assert observed[0]["checkout"] == (tmp_path, "candidate")
        assert [o["allow_build"] for o in observed] == [True, False, False]
        await owner.close()

    asyncio.run(run())
