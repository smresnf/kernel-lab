"""Portable Pod snapshots must work before any worker is selected."""

import asyncio
import tarfile
from contextlib import closing

import pytest

from kernel_lab import local_inputs, oci, repo
from kernel_lab.config import CacheRelease, ImageCache, PodCheck, PodInputs, Project
from kernel_lab.inputs import Projection


@pytest.mark.parametrize("ref", [None, "refs/heads/main"])
def test_image_snapshot_is_pinned_and_only_shared_inputs_use_pvc(tmp_path, monkeypatch, ref):
    source = tmp_path / "git"
    source.mkdir()
    repo.git(source, "init", "-q")
    (source / "code").write_text("baseline")
    repo.git(source, "add", ".")
    repo.git(source, "commit", "-qm", "initial")
    build = tmp_path / "build"
    build.write_text("fixed")
    inp = PodInputs(
        ccache_ref=ref,
        claim="share",
        staging=tmp_path,
        image="tools",
        aliases={
            "build": "/work/docs/build",
            "tools": "/usr/local/tools",
        },
    )
    project = Project(
        name="p",
        repo=source,
        brief="b",
        pod_development=True,
        inputs=inp,
        resources={"models": tmp_path, "tools": tmp_path, "build": build},
        pod_check=PodCheck(image="verify", run_uid=1000, command="true"),
    )
    with closing(Projection(project, tmp_path / "prepare", source, {})) as first:
        deps = first.dependency_key()
    cache = CacheRelease(
        sha256="1" * 64,
        dependencies=deps,
        resources=["tools", "build"],
        claims={"node": "kl-cache-" + "a" * 32},
    )
    inp.node_cache = tmp_path / "release.json"
    inp.node_cache.write_text(cache.model_dump_json())
    inp.image_inputs = ImageCache(
        publisher="127.0.0.1:17950/kernel-lab/test",
        reader="127.0.0.1:17951/kernel-lab/test",
        base="sha256:" + "2" * 64,
        cache_sha256=cache.sha256,
        crane=tmp_path / "crane",
        auth=tmp_path,
    )
    images = {}
    uploaded = []

    async def registry(config, action, *args, missing=False):
        if action == "digest":
            assert missing
            return images.get(args[0])
        assert action == "append" and args[:2] == ("-b", f"{config.publisher}@{config.base}")
        with tarfile.open(args[3]) as tf:
            assert tf.getmember("source/code").uid == 1000
            assert "source/docs/build" not in tf.getnames()
            uploaded.append(tf.extractfile("source/code").read())
        digest = "sha256:" + str(len(uploaded) + 2) * 64
        images[args[-1]] = digest
        return digest

    monkeypatch.setattr(oci, "crane", registry)

    async def test():
        with closing(Projection(project, tmp_path / "run", source, {})) as projection:
            baseline = projection.verification(source, "base")
            pack = tmp_path / "base.pack"
            repo.export_pack(source, repo.revision(source), pack)
            development = projection.development(pack)
            for hit in (False, True):
                receipt = {}
                async with local_inputs.localize(None, projection, baseline, receipt=receipt) as batch:
                    paths = ["/refs/models", "/refs/build"]
                    if ref:
                        paths.append("/kl-ccache")
                        cache_mount = batch.shared[-1]
                        assert cache_mount["readOnly"]
                        assert cache_mount["pvc"]["claimName"] == inp.claim
                        assert cache_mount["subPath"] == "inputs/ccache/" + projection.ccache.name
                        dev_mounts = local_inputs.mounts(
                            projection, development, [], "source", "sha", "node"
                        )
                        dev_cache = next(v for v in dev_mounts if v["mountPath"] == "/kl-ccache")
                        assert dev_cache["subPath"] == cache_mount["subPath"]
                        assert dev_cache["readOnly"] and dev_cache["pvc"] == cache_mount["pvc"]
                    assert [v["mountPath"] for v in batch.shared] == paths
                    assert {v["mountPath"] for v in batch.mounts} == {
                        "/work",
                        "/refs/tools",
                        "/usr/local/tools",
                    }
                    assert all(m["readOnly"] for m in batch.mounts)
                    info = receipt["local_inputs"]
                    assert "node" not in info and info["cache_hit"] == hit
                    assert batch.reference == inp.image_inputs.reader + "@sha256:" + "3" * 64
                    assert "".join(batch.labels()[k] for k in ("kl-digest-a", "kl-digest-b")) == "3" * 64
                    assert not list(projection.root.glob("*.tar.gz"))
            candidate = tmp_path / "candidate"
            repo.branch(source, candidate)
            (candidate / "code").write_text("change")
            repo.git(candidate, "commit", "-qam", "candidate")
            volumes = projection.verification(candidate, "c")
            async with local_inputs.localize(None, projection, volumes) as check:
                assert check.reference != batch.reference
                assert check.layout_id == batch.layout_id
            assert uploaded == [b"baseline", b"change"]
            with monkeypatch.context() as patch:
                patch.setattr(projection, "roots", ["code"])
                with pytest.raises(ValueError, match="子路径必须是目录"):
                    oci.layout(projection)
            with monkeypatch.context() as patch:
                patch.setitem(projection.inputs.aliases, "build", "/usr/local/build")
                with pytest.raises(ValueError, match="文件别名"):
                    oci.layout(projection)
            projection.cache.sha256 = "e" * 64
            with pytest.raises(ValueError, match="不一致"):
                async with local_inputs.localize(None, projection, baseline):
                    pytest.fail("cache mismatch")

    asyncio.run(test())


def test_image_mount_scope():
    data = oci.ImageInputs(
        [],
        [dict(name=oci.VOLUME, subPath="source", mountPath="/work", readOnly=True)],
        "a" * 32,
        "127.0.0.1:17951/test@sha256:" + "a" * 64,
    )
    spec = dict(
        volumes=[dict(name=oci.VOLUME, image=dict(reference=data.reference, pullPolicy="IfNotPresent"))],
        containers=[dict(name="sandbox", volumeMounts=list(data.mounts))],
    )
    data.verify(spec)
    spec["initContainers"] = [dict(name="sidecar", volumeMounts=data.mounts)]
    with pytest.raises(RuntimeError, match="挂载"):
        data.verify(spec)
    spec.pop("initContainers")
    spec["volumes"][0]["image"]["reference"] = "other"
    with pytest.raises(RuntimeError, match="摘要"):
        data.verify(spec)


def test_reserved_oci_whiteouts(tmp_path):
    (tmp_path / ".wh.file").touch()
    with pytest.raises(ValueError, match="保留文件名"):
        local_inputs.archive(
            tmp_path / "file.tar.gz", [("source/.wh.file", tmp_path / ".wh.file")], image_uid=1000
        )
