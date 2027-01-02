"""Private, round-scoped K3s volumes. A sandbox never chooses a claim."""

import asyncio
import logging
import re
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass, replace
from pathlib import Path
from uuid import uuid4

from . import baseline, local_inputs, pods, task_pod
from .oci import ImageInputs

OWNER = task_pod.OWNER
MARKER = ".workspace-owner"
# Keep /tmp for an immediate retry. Pausing only returns compute to K3s.
IDLE_SECONDS = 120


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
            paths = (("", "/out"),)
        elif self.kind == "tests" and role == "review":
            paths = (("build", "/kl-build"),)
        else:
            raise ValueError("工作卷与 Pod 角色不符")
        return [
            dict(
                name="workspace-" + (folder or "build"),
                pvc=dict(claimName=self.claim, createIfNotExists=False),
                mountPath=dest,
                **({"subPath": folder} if folder else {}),
                readOnly=self.kind == "tests",
            )
            for folder, dest in paths
        ]


async def release(executor, marker: Path):
    """Release only this run's volumes, including on systemd post-stop cleanup."""
    if not marker.exists():
        return
    try:
        raw = marker.read_text()
        owner = raw.removeprefix("tasks:")
        if not re.fullmatch("[0-9a-f]{32}", owner):
            raise ValueError("无效的工作卷归属记录")
        if raw.startswith("tasks:"):
            await task_pod.remove_group(executor, f"{OWNER}={owner}")
        await local_inputs.kubectl(
            executor, "delete", "pvc", "-l", f"{OWNER}={owner}", "--wait=false", "--ignore-not-found"
        )
        marker.unlink()
    except Exception:
        logging.getLogger(__name__).exception("工作卷回收失败，保留本轮归属记录 %s", marker)


class Round:
    def __init__(self, executor, directory):
        self.executor = executor
        self.marker = directory / MARKER
        self.owner = uuid4().hex
        self.saved = {}
        self.locks = {}
        self.tasks = {}
        self.idle = {}

    async def close(self):
        # An expiry may already be removing a Pod. Do not race it with group cleanup.
        for lane in list(self.tasks):
            async with self.lock(lane):
                self.wake(lane)
        if self.tasks:
            await asyncio.gather(*(task.stop_renewal() for task in self.tasks.values()))
        await release(self.executor, self.marker)
        if not self.marker.exists():
            for task in self.tasks.values():
                task.released()
        self.tasks.clear()

    def wake(self, lane):
        pending = self.idle.pop(lane, None)
        if pending and pending[1] is not asyncio.current_task():
            pending[1].cancel()

    def standby(self, lane, revision):
        """An undecided or rejected task is still resumable, even without a running Pod."""
        self.wake(lane)
        if lane not in self.tasks:
            return

        async def expire():
            await asyncio.sleep(IDLE_SECONDS)
            await self.park(lane, revision)

        self.idle[lane] = revision, asyncio.create_task(expire())

    async def park(self, lane, revision=None):
        """Retire this version only. A failed developer without a commit has no resumable checkout."""
        async with self.lock(lane):
            pending = self.idle.get(lane)
            if revision and (not pending or pending[0] != revision):
                return
            try:
                await self.finish(lane, parked=revision)
            except (OSError, RuntimeError):
                logging.getLogger(__name__).exception("暂停任务失败，本轮结束时回收 %s", lane)

    async def finish(self, lane, *, accepted=None, parked=None):
        self.wake(lane)
        if not (task := self.tasks.get(lane)):
            return
        keep = False
        if revision := accepted or parked:
            try:
                keep = await task.preserve_build(revision)
            except (RuntimeError, OSError, TimeoutError):
                logging.getLogger(__name__).exception("无法保留验收构建，下次重新构建")
        keep_dev = bool(parked and task.dev_prior and task.dev_prior.get("draft", parked) == parked)
        if keep_dev and task.published_revision != parked:
            task.published_revision = None
        try:
            await task.close(keep_build=keep, keep_dev=keep_dev)
        finally:
            # close() revokes the executor tokens first. A failed deletion must
            # never return this Pod or its claims to service. The owner marker remains.
            del self.tasks[lane]
        if keep_dev:
            self.saved["dev", lane] = task.dev_claim, dict(task.dev_prior, revision=parked)
        if keep:
            scope = "build", lane
            async with self.locks.setdefault(scope, asyncio.Lock()):
                old = self.saved.get(scope)
                self.saved[scope] = task.build_claim, task.build_prior
                if old and old[0] != task.build_claim:
                    await self._remove(old[0])

    def lock(self, lane):
        return self.locks.setdefault(("task", lane), asyncio.Lock())

    async def start_task(self, run, row, settings, resume):
        """A new Pod may only attach private claims belonging to this exact lane and revision."""
        lane = row["lane"]
        async with local_inputs.localize(
            self.executor,
            run.projection,
            run.volumes,
            receipt=row,
            allow_build=not row.get("port", {}).get("conflicts"),
        ) as frozen:
            task = task_pod.TaskPod(settings, run.projection, frozen, self.owner)
        self.marker.write_text("tasks:" + self.owner)
        dev = build = None
        try:
            if resume:
                dev = await self.take("dev", lane, resume)
                if run.projection.project.pod_check.build_workspace:
                    node = (
                        dev.prior["node"]
                        if dev and self.executor.workspace_class == "local-path"
                        else None
                    )
                    build = await self.take("build", lane, resume, node=node)
            await task.start(self, dev=dev, build=build)
            run.check_pod(task.identity)
        except BaseException:
            # No developer or builder has run. Only this attempt's fresh volumes
            # are disposable. Never offer a claim if Pod deletion is unconfirmed.
            await task.close(keep_dev=bool(dev), keep_build=bool(build))
            for mount in (dev, build):
                if mount:
                    scope = mount.kind, lane
                    async with self.locks.setdefault(scope, asyncio.Lock()):
                        # A concurrent integration may have produced a newer build.
                        self.saved.setdefault(scope, (mount.claim, mount.prior))
            raise
        self.tasks[lane] = task
        return task

    @asynccontextmanager
    async def review(self, run, row):
        lane = row["lane"]
        saved = self.saved.get(("dev", lane))
        parked = saved and saved[1].get("revision")
        if row.get("integrated") or (lane not in self.tasks and not parked):
            yield
            return
        async with self.lock(lane):
            self.wake(lane)
            revision = row.get("sha") or run.candidate(row["candidate_of"])["candidate"]["sha"]
            if lane not in self.tasks:
                # A deferred check or recheck can outlive the original Pod.
                settings = run.lab.settings.development_settings(run.project)
                await self.start_task(run, row, settings, revision)
            try:
                yield
            finally:
                if row.get("verdict") != "pass":
                    self.standby(lane, revision)
            if row.get("verdict") == "pass":
                await self.finish(lane, accepted=row["sha"])

    @asynccontextmanager
    async def developer(self, run, row, parent, settings):
        """The developer owns the lane lock until the private checkout is released."""
        pr = run.projection
        if not (run.spec.reviewers and pr and pr.git_cache and self.executor.workspace_class):
            async with (
                self.development_inputs(row, pr, run.volumes, parent) as (volumes, mount),
                pods.allocate(settings, run.remaining_seconds, volumes, workspace=mount) as box,
            ):
                run.check_pod(box.info)
                yield box, volumes, mount, None
            return
        lane = row["lane"]
        async with self.lock(lane):
            self.wake(lane)
            task = self.tasks.get(lane)
            if task and not (row.get("resume") and task.dev_prior):
                # A deliberate restart or redesign never inherits an unrelated working tree.
                await self.finish(lane)
                task = None
            if not task:
                resume = row["base"] if row.get("resume") and not row.get("continued_task") else None
                task = await self.start_task(run, row, settings, resume)
            else:
                row["local_inputs"] = dict(
                    image=task.frozen.reference, revision=row["base"], resumed=True
                )
            volumes = task.frozen
            if (
                volumes.build
                and row["base"] != volumes.revision
                and not task.dev_prior
                and not await asyncio.to_thread(
                    baseline.incremental,
                    parent,
                    volumes.revision,
                    row["base"],
                    pr.inputs.baseline.new_sources,
                )
            ):
                volumes = replace(volumes, build=None)
            try:
                async with task.development(row["base"]) as (box, mount):
                    yield box, volumes, mount, task.tokens["developer"]
            finally:
                if not task.dev_prior:
                    await self.finish(lane)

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

    async def wait_release(self, pod):
        # ReadWriteOnce is a node constraint, not a Pod mutex.
        await local_inputs.kubectl(self.executor, "wait", "--for=delete", "pod/" + pod, "--timeout=15s")

    async def available(self, name, prior):
        claim = await local_inputs.kubectl(
            self.executor, "get", "pvc", name, "--ignore-not-found", "-o", "json"
        )
        if not claim or claim["metadata"].get("deletionTimestamp"):
            return False
        if claim["metadata"].get("labels", {}).get(OWNER) != self.owner:
            raise RuntimeError("工作卷归属与本轮不符")
        if claim["status"]["phase"] != "Bound":
            return False
        if self.executor.workspace_class != "local-path":
            return True
        node = await local_inputs.kubectl(
            self.executor, "get", "node", prior["node"], "--ignore-not-found", "-o", "json"
        )
        return bool(
            node
            and not node["spec"].get("unschedulable")
            and any(c["type"] == "Ready" and c["status"] == "True" for c in node["status"]["conditions"])
        )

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

    async def _restore(self, scope, *, added=None, revision=None, node=None):
        """Transfer exclusive ownership while the caller holds the volume lock."""
        if not (previous := self.saved.get(scope)):
            return None
        name, prior = previous
        if node and prior["node"] != node:
            return None
        if revision is not None:
            origin = prior.get("build", {}) if scope[0] == "build" else prior
            if origin.get("revision") != revision or (
                scope[0] == "build" and origin.get("claim") != name
            ):
                return None
        if added is not None and not set(prior["added"]).issubset(added):
            return None
        if not await self.available(name, prior):
            return None
        await self.wait_release(prior["pod"])
        del self.saved[scope]
        return Mount(name, scope[0], prior)

    async def take(self, kind, lane, revision, *, node=None):
        scope = kind, lane
        async with self.locks.setdefault(scope, asyncio.Lock()):
            return await self._restore(scope, revision=revision, node=node)

    @asynccontextmanager
    async def lease(self, kind, key, *, restore, added=None):
        """Only a successfully released producer can supply a later sandbox."""
        if not self.executor.workspace_class:
            yield None
            return
        scope = kind, key
        async with self.locks.setdefault(scope, asyncio.Lock()):
            mount = await self._restore(scope, added=added) if restore else None
            if not mount:
                mount = Mount(await self.create(kind), kind)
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
