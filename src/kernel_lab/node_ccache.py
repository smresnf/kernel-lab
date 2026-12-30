"""A node's compiler cache stays outside the sandbox and never dictates Pod placement."""

import asyncio
import hashlib
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from . import cache_files

NAME = "kl-compiler"
PATH = "/kl-compiler"
# Preserve the imported timestamps on reads. Only files actually written by
# ccache should be copied back into the persistent store.
STORAGE = f"file://{PATH}|layout=flat|update-mtime=false"
LABEL = "kernel-lab.dev/compiler"
CLAIM = dict(
    storageClassName="local-path",
    accessModes=["ReadWriteOnce"],
    resources=dict(requests=dict(storage="512Mi")),
)
# The kubelet owns this Pod's exchange directory. The long-lived PVC is never
# part of the sandbox template. Both are local-path, WaitForFirstConsumer.
VOLUME = dict(name=NAME, ephemeral=dict(volumeClaimTemplate=dict(spec=CLAIM)))
MOUNT = dict(name=NAME, mountPath=PATH)


def verify(spec, enabled):
    volumes = [v for v in spec["volumes"] if v["name"] == NAME or "ephemeral" in v]
    mounts = [
        (c["name"], m)
        for c in spec["containers"] + spec.get("initContainers", [])
        for m in c.get("volumeMounts", [])
        if m["name"] == NAME or m["mountPath"] == PATH
    ]
    if mounts != ([("sandbox", MOUNT)] if enabled else []) or len(volumes) != int(enabled):
        raise RuntimeError("编译缓存临时卷挂载异常")
    if enabled:
        template = volumes[0].get("ephemeral", {}).get("volumeClaimTemplate", {})
        claim = template.get("spec", {})
        if (
            volumes[0]["name"] != NAME
            or any(claim.get(k) != v for k, v in CLAIM.items())
            or any(k in claim for k in ("dataSource", "dataSourceRef", "volumeName", "selector"))
        ):
            raise RuntimeError("编译缓存需要空白本地临时卷")


@dataclass(frozen=True)
class Cache:
    scope: str
    role: str
    uid: int
    # A candidate can execute its own build code. It must never populate the
    # trusted base, a different candidate or a developer's cache.
    revision: str = ""

    def claim(self, node):
        key = hashlib.sha256(f"{self.scope}/{self.role}/{node}".encode()).hexdigest()[:32]
        return f"kl-ccache-{self.role}-{key}"

    def helper(self, info, action):
        name = "kl-cc-" + uuid4().hex
        saving = action == "save"
        labels = {"kernel-lab.dev/inputs": "cache", LABEL: self.role}
        owner = dict(apiVersion="v1", kind="Pod", name=info["pod"], uid=info["uid"])
        worker = dict(
            name="entries",
            image=info["image"],
            imagePullPolicy="IfNotPresent",
            command=["python3", "-I", "-c", Path(cache_files.__file__).read_text()],
            args=[action, self.revision or "dev"],
            securityContext=dict(
                runAsNonRoot=True,
                runAsUser=self.uid,
                runAsGroup=self.uid,
                readOnlyRootFilesystem=True,
                allowPrivilegeEscalation=False,
                capabilities=dict(drop=["ALL"]),
                seccompProfile=dict(type="RuntimeDefault"),
            ),
            resources=dict(
                requests=dict(cpu="10m", memory="32Mi"), limits=dict(cpu="1", memory="128Mi")
            ),
            volumeMounts=[
                dict(name="cache", mountPath="/cache", readOnly=not saving),
                dict(name="exchange", mountPath="/exchange", readOnly=saving),
            ],
        )
        # The already-bound ephemeral claim enforces node affinity for this
        # short-lived helper and the first binding of the persistent claim.
        return dict(
            apiVersion="v1",
            kind="Pod",
            metadata=dict(name=name, labels=labels, ownerReferences=[owner]),
            spec=dict(
                automountServiceAccountToken=False,
                restartPolicy="Never",
                activeDeadlineSeconds=45,
                containers=[worker],
                volumes=[
                    dict(
                        name="cache",
                        persistentVolumeClaim=dict(
                            claimName=self.claim(info["node"]), readOnly=not saving
                        ),
                    ),
                    dict(
                        name="exchange",
                        persistentVolumeClaim=dict(claimName=info["pod"] + "-" + NAME, readOnly=saving),
                    ),
                ],
            ),
        )

    async def volume(self, executor, node, action):
        from .local_inputs import kubectl

        claim = self.claim(node)
        labels = {LABEL: self.role}

        async def read():
            return await kubectl(executor, "get", "pvc", claim, "--ignore-not-found", "-o", "json")

        data = await read()
        if not data:
            if action == "load":
                return False
            body = dict(
                apiVersion="v1",
                kind="PersistentVolumeClaim",
                metadata=dict(name=claim, labels=labels),
                spec=CLAIM,
            )
            try:
                data = await kubectl(executor, "create", "-f", "-", "-o", "json", body=body)
            except RuntimeError:
                data = await read()
                if not data:
                    raise
        meta = data["metadata"]
        spec = data["spec"]
        if (
            meta.get("labels", {}).get(LABEL) != self.role
            or meta.get("deletionTimestamp")
            or meta.get("annotations", {}).get("volume.kubernetes.io/selected-node", node) != node
            or spec["storageClassName"] != "local-path"
            or spec["accessModes"] != ["ReadWriteOnce"]
        ):
            raise RuntimeError("编译缓存卷与节点或角色不符")
        return True

    async def transfer(self, executor, info, action):
        from .local_inputs import kubectl, remove

        if not await self.volume(executor, info["node"], action):
            return dict(entries=0, bytes=0)
        pod = self.helper(info, action)
        name = pod["metadata"]["name"]
        await kubectl(executor, "create", "-f", "-", body=pod)
        try:
            while True:
                item = await kubectl(executor, "get", "pod", name, "-o", "json")
                status = item["status"]
                if status["phase"] == "Failed":
                    raise RuntimeError("缓存传输失败")
                if status["phase"] == "Succeeded":
                    if item["spec"]["nodeName"] != info["node"]:
                        raise RuntimeError("编译缓存节点不匹配")
                    result = status["containerStatuses"][0]["state"]["terminated"]
                    count, size = map(int, result["message"].split())
                    return dict(entries=count, bytes=size)
                await asyncio.sleep(0.3)
        finally:
            await remove(executor, "pod", name)

    async def sync(self, executor, info, action):
        """A cache miss or an unavailable cache never changes a test verdict."""
        start = time.monotonic()
        state = info.setdefault("node_ccache", dict(claim=self.claim(info["node"]), role=self.role))
        try:
            async with asyncio.timeout(55):
                stats = await self.transfer(executor, info, action)
        except (RuntimeError, ValueError, KeyError, TimeoutError, OSError) as exc:
            logging.getLogger(__name__).warning("ccache %s: %s", action, exc)
            stats = dict(error=str(exc)[:200] or type(exc).__name__)
        state[action] = dict(**stats, seconds=round(time.monotonic() - start, 3))
