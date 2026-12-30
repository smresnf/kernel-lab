"""Publish immutable Pod input layers. Only kubelet chooses a local copy."""

import asyncio
import hashlib
import json
import os
import re
import time
from dataclasses import dataclass
from uuid import uuid4

from . import node_ccache

VOLUME = "kernel-lab-snapshot"
CHECKOUT = "kernel-lab-checkout"
BUILD = "oci-build-baseline"
BUILD_MOUNT = dict(name=BUILD, mountPath="/kl-baseline", readOnly=True)
DIGEST = re.compile("sha256:[0-9a-f]{64}")


def layout(projection):
    release = projection.inputs.image_inputs
    cache = projection.cache
    if cache.sha256 != release.cache_sha256:
        raise ValueError("验收镜像和节点缓存的依赖不一致")
    # Image volume subPaths in containerd 2.2 must be directories. The fixed
    # layer includes file aliases beneath source/ and mount points for shared inputs.
    paths = {"/work": "source"}
    for key in cache.resources:
        alias = projection.inputs.aliases.get(key)
        if projection.project.resources[key].is_dir():
            paths[projection.project.target(key)] = f"refs/{key}"
        if alias and projection.project.resources[key].is_dir():
            paths[alias] = f"refs/{key}"
        elif alias and not alias.startswith("/work/"):
            raise ValueError("验收镜像的文件别名必须位于 /work 下")
    for path in projection.roots:
        if not (projection.base / path).is_dir():
            raise ValueError(f"验收镜像卷子路径必须是目录，不能单独挂载 {path}")
        paths[f"/work/{path}"] = f"deps/{path}"
    mounts = [
        dict(name=VOLUME, subPath=sub, mountPath=dest, readOnly=True)
        for dest, sub in sorted(paths.items())
    ]
    value = json.dumps([release.reader, release.base, mounts], sort_keys=True)
    return hashlib.sha256(value.encode()).hexdigest()[:32], mounts


@dataclass(frozen=True)
class BuildArtifact:
    reference: str
    revision: str
    profile: str


@dataclass(frozen=True)
class ImageInputs:
    shared: list
    mounts: list
    layout_id: str
    reference: str
    revision: str = ""
    node: str | None = None
    baseline: str = ""
    build: BuildArtifact | None = None
    # Development unpacks a private delta on top of the pinned source image.
    checkout_revision: str = ""
    compiler: node_ccache.Cache | None = None

    def labels(self):
        digest = self.reference.split("@sha256:")[1]
        # A Kubernetes label value can contain at most 63 characters.
        labels = {"kl-layout": self.layout_id, "kl-digest-a": digest[:32], "kl-digest-b": digest[32:]}
        if self.revision:
            labels.update({"kl-rev-a": self.revision[:32], "kl-rev-b": self.revision[32:]})
        if self.baseline:
            labels.update({"kl-base-a": self.baseline[:32], "kl-base-b": self.baseline[32:]})
        if self.node:
            labels["kl-node"] = self.node
        if self.compiler:
            labels["kl-compiler"] = self.compiler.role
        if self.build:
            digest = self.build.reference.split("@sha256:")[1]
            labels.update({"kl-build-a": digest[:32], "kl-build-b": digest[32:]})
        return labels

    def verify(self, spec, private=()):
        from .pods import verify_volumes

        verify_volumes(
            spec,
            self.shared,
            private,
            initialize=bool(self.revision and not self.baseline),
            snapshot_times=bool(self.revision and self.baseline),
        )
        node_ccache.verify(spec, bool(self.compiler))
        images = {VOLUME: self.reference}
        if self.build:
            target = self.revision if self.baseline else (self.checkout_revision or self.revision)
            if self.build.revision not in (self.baseline or self.revision, target):
                raise RuntimeError("构建基线与源码基线不符")
            images[BUILD] = self.build.reference
        expected = [
            dict(name=k, image=dict(reference=v, pullPolicy="IfNotPresent")) for k, v in images.items()
        ]
        if [v for v in spec["volumes"] if v.get("image")] != expected:
            raise RuntimeError("验收镜像卷与输入摘要不符")
        if self.revision:
            if self.node and self.node != spec["nodeName"]:
                raise RuntimeError("源码验证节点不匹配")
            if not any(v["name"] == CHECKOUT and "emptyDir" in v for v in spec["volumes"]):
                raise RuntimeError("缺少独立检出卷")
            helpers = [c for c in spec.get("initContainers", []) if c["name"] == CHECKOUT]
            revisions = [self.revision] + ([self.baseline] if self.baseline else [])
            if len(helpers) != 1 or helpers[0]["args"][1:] != revisions:
                raise RuntimeError("检出提交与指定版本不符")
        for c in spec["containers"] + spec.get("initContainers", []):
            build = [m for m in c.get("volumeMounts", []) if m["name"] == BUILD]
            uses_build = self.build and (
                c["name"] == "sandbox" or c["name"] == CHECKOUT and self.baseline
            )
            if build != ([BUILD_MOUNT] if uses_build else []):
                raise RuntimeError("构建基线挂载位置或权限不符")
            actual = [m for m in c.get("volumeMounts", []) if m["name"] in (VOLUME, CHECKOUT)]
            wanted = self.mounts if c["name"] == "sandbox" else []
            if self.revision and c["name"] == CHECKOUT:
                wanted = init_mounts()
            if actual != wanted:
                raise RuntimeError("验收只读挂载与发布清单不符")


def init_mounts():
    return [
        dict(name=VOLUME, mountPath="/snapshot", readOnly=True),
        dict(name=CHECKOUT, mountPath="/stage"),
    ]


async def crane(channel, *args, missing=False):
    proc = await asyncio.create_subprocess_exec(
        str(channel.crane),
        *args,
        env={"DOCKER_CONFIG": str(channel.auth), "PATH": os.environ["PATH"]},
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        async with asyncio.timeout(180):
            out, err = await proc.communicate()
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    if proc.returncode:
        if missing and b"MANIFEST_UNKNOWN" in err:
            return None
        raise RuntimeError("验收镜像操作失败 " + err.decode(errors="replace")[-400:])
    if args[0] == "ls":
        return out.decode().splitlines()
    if args[0] == "manifest":
        return json.loads(out)
    value = out.decode().strip().split("@")[-1]
    if not DIGEST.fullmatch(value):
        raise ValueError("镜像仓库未返回有效摘要")
    return value


def shared_volumes(projection, volumes):
    shared = []
    for v in volumes:
        if v["pvc"]["claimName"] != projection.inputs.claim:
            shared.append(v)
            continue
        if (
            v["mountPath"] != "/kl-ccache"
            and not v["subPath"].startswith("refs/")
            and v["subPath"] not in projection.staged_paths
        ):
            continue
        key = v["subPath"].removeprefix("refs/")
        if key in projection.cache.resources and (
            projection.project.resources[key].is_dir()
            or v["mountPath"] in projection.inputs.aliases.values()
        ):
            continue
        shared.append(v)
    return shared


async def snapshot(projection, volumes, label, receipt, archive):
    start = time.monotonic()
    channel = projection.inputs.image_inputs
    name, mounts = layout(projection)
    if projection.snapshot_roots[label] != projection.roots:
        raise ValueError("验收挂载目录已变化，请重新发布依赖")
    shared = shared_volumes(projection, volumes)
    key = projection.source_key(label)
    tag = f"{channel.publisher}:snapshot-{name}-{key}"
    digest = await crane(channel, "digest", tag, missing=True)
    size = 0
    if not digest:
        bundle = projection.root / (uuid4().hex + ".tar.gz")
        try:
            await asyncio.to_thread(
                archive,
                bundle,
                [("source", projection.root / label)],
                {"source/" + str(p) for p in projection.roots},
                image_uid=projection.project.pod_check.run_uid or 0,
                omit={
                    "source/" + dest.removeprefix("/work/")
                    for key, dest in projection.inputs.aliases.items()
                    if key in projection.cache.resources and projection.project.resources[key].is_file()
                },
            )
            size = bundle.stat().st_size
            digest = await crane(
                channel,
                "append",
                "-b",
                f"{channel.publisher}@{channel.base}",
                "-f",
                str(bundle),
                "-t",
                tag,
            )
        finally:
            bundle.unlink(missing_ok=True)
    data = ImageInputs(shared, mounts, name, f"{channel.reader}@{digest}")
    if receipt is not None:
        receipt["local_inputs"] = dict(
            image=data.reference,
            source_key=key,
            cache_sha256=channel.cache_sha256,
            cache_hit=not size,
            bytes=size,
            seconds=round(time.monotonic() - start, 3),
        )
    return data
