"""Private, round-scoped K3s volumes. A sandbox never chooses a claim."""

import asyncio
import logging
import re
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from . import local_inputs
from .oci import ImageInputs

OWNER = "kernel-lab.dev/workspaces"
MARKER = ".workspace-owner"
MAX_SNAPSHOTS = 3
MAX_SNAPSHOT_BYTES = 2 * 1024**3


@dataclass
class Mount:
    claim: str
    kind: str
    prior: dict | None = None
    result: dict | None = None

    def volumes(self, role):
        if self.kind == "dev" and role == "developer":
            paths = (("work", "/work"), ("out", "/out"))
        elif self.kind == "build" and role == "review":
            paths = (("", "/kl-build"),)
        else:
            raise ValueError("工作卷与 Pod 角色不符")
        return [
            dict(
                name="workspace-" + (folder or "build"),
                pvc=dict(claimName=self.claim, createIfNotExists=False),
                mountPath=dest,
                **({"subPath": folder} if folder else {}),
                readOnly=self.kind == "build" and self.prior is not None,
            )
            for folder, dest in paths
        ]


async def release(executor, marker: Path):
    """Retry interrupted cleanup under the service's exclusive data-directory lock."""
    if not marker.exists():
        return
    try:
        owner = marker.read_text()
        if not re.fullmatch("[0-9a-f]{32}", owner):
            raise ValueError("无效的工作卷归属记录")
        await local_inputs.kubectl(
            executor, "delete", "pvc", "-l", f"{OWNER}={owner}", "--wait=false", "--ignore-not-found"
        )
        marker.unlink()
    except Exception:
        logging.getLogger(__name__).exception("工作卷回收失败，启动时重试 %s", marker)


class Round:
    def __init__(self, executor, directory):
        self.executor = executor
        self.marker = directory / MARKER
        self.owner = uuid4().hex
        self.saved = {}
        self.locks = {}

    async def close(self):
        await release(self.executor, self.marker)

    def development(self, row, volumes, *, image=False):
        # Plain checkouts need no helper. The legacy PVC layout has no Git
        # init container to create writable parents under nested mount points.
        if (
            not image
            and not isinstance(volumes, ImageInputs)
            and any(v["mountPath"].startswith("/work/") for v in volumes)
        ):
            return nullcontext(None)
        return self.lease("dev", row["lane"], restore=bool(row.get("resume")))

    @asynccontextmanager
    async def development_inputs(self, row, projection, volumes, parent):
        """Resolve local source claims only after the existing workspace is known."""
        image = bool(projection and projection.git_cache)
        async with self.development(row, volumes, image=image) as workspace:
            prior = workspace and workspace.prior
            node = None
            if prior and not image and self.executor.workspace_class == "local-path":
                node = prior["node"]
            async with local_inputs.localize(
                self.executor,
                projection,
                volumes,
                node=node,
                receipt=row,
                checkout=(parent, row["base"]),
                allow_build=not (prior or row.get("port", {}).get("conflicts")),
            ) as localized:
                yield localized, workspace

    async def _remove(self, claim):
        try:
            await local_inputs.remove(self.executor, "pvc", claim)
        except Exception:
            logging.getLogger(__name__).exception("回收 %s 失败，本轮结束时重试", claim)

    async def discard_build(self, key, claim):
        scope = "build", key
        async with self.locks[scope]:
            if scope in self.saved and self.saved[scope][0] == claim:
                self.saved.pop(scope)
                await self._remove(claim)

    async def _trim_builds(self):
        # Entries are reinserted on release. Never evict a development
        # workspace or a claim being reattached to a Pod.
        count = used = 0
        for scope in reversed(list(self.saved)):
            if scope[0] != "build" or self.locks[scope].locked() or scope not in self.saved:
                continue
            claim, receipt = self.saved[scope]
            size = receipt.get("bytes", 0)
            if count >= MAX_SNAPSHOTS or used + size > MAX_SNAPSHOT_BYTES:
                await self.discard_build(scope[1], claim)
            else:
                count += 1
                used += size

    async def create(self, kind):
        if not self.marker.exists():
            self.marker.write_text(self.owner)
        name = f"kl-{kind}-{uuid4().hex}"
        claim = dict(
            apiVersion="v1",
            kind="PersistentVolumeClaim",
            metadata=dict(name=name, labels={OWNER: self.owner}),
            spec=dict(
                storageClassName=self.executor.workspace_class,
                accessModes=["ReadWriteOnce"],
                resources=dict(requests=dict(storage="8Gi")),
            ),
        )
        await local_inputs.kubectl(self.executor, "create", "-f", "-", body=claim)
        return name

    @asynccontextmanager
    async def lease(self, kind, key, *, restore, create=True):
        """Only a successfully released producer can supply a later sandbox."""
        if not self.executor.workspace_class:
            yield None
            return
        scope = kind, key
        async with self.locks.setdefault(scope, asyncio.Lock()):
            previous = self.saved.get(scope) if restore else None
            if previous:
                name, prior = previous
                # ReadWriteOnce permits multiple users on one node. Wait for the
                # old Pod to disappear before reattaching, even on the same node.
                await local_inputs.kubectl(
                    self.executor, "wait", "--for=delete", "pod/" + prior["pod"], "--timeout=15s"
                )
                mount = Mount(name, kind, prior)
            elif create:
                mount = Mount(await self.create(kind), kind)
            else:
                yield None
                return
            old = self.saved.pop(scope, None)
            if old and old[0] != mount.claim:
                await self._remove(old[0])
            try:
                yield mount
                if mount.result:
                    self.saved[scope] = mount.claim, mount.result
            finally:
                if scope not in self.saved:
                    await self._remove(mount.claim)
        if kind == "build":
            await self._trim_builds()
