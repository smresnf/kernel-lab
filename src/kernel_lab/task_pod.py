"""One OpenSandbox BatchSandbox per task. Kubernetes owns placement and the shared budget."""

import asyncio
import json
import logging
import os
import re
import secrets
import shlex
import shutil
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from . import git_cache, git_checkout, local_inputs, oci, pods, sandbox, task_review
from .config import POD_START_SECONDS
from .records import now

TASK = "kernel-lab.dev/task"
OWNER = "kernel-lab.dev/workspaces"
PORTS = {"developer": pods.PORT, "reviewer": pods.PORT + 1}


def expiry():
    return (datetime.now(UTC) + pods.LEASE).isoformat()


def mount(name, path, sub="", *, write=False):
    return dict(name=name, mountPath=path, readOnly=not write, **({"subPath": sub} if sub else {}))


def template(task):
    """Construct all mounts up front. Only the trusted Git container can update review sources."""
    pr, frozen = task.projection, task.frozen
    check = pr.project.pod_check
    uid = check.run_uid
    storage = [
        dict(name=oci.VOLUME, image=dict(reference=frozen.reference, pullPolicy="IfNotPresent")),
        dict(name=oci.CHECKOUT, emptyDir={}),
        dict(name="review-source", emptyDir={}),
    ]
    seed = []
    if frozen.build:
        if frozen.build.revision != frozen.revision:
            raise ValueError("任务只能从固定基线构建启动")
        storage.append(
            dict(name=oci.BUILD, image=dict(reference=frozen.build.reference, pullPolicy="IfNotPresent"))
        )
        seed = [oci.BUILD_MOUNT]

    def claim(name, pvc, read_only=False):
        storage.append(
            dict(
                name=name,
                persistentVolumeClaim=dict(claimName=pvc, **({"readOnly": True} if read_only else {})),
            )
        )

    claim("development", task.dev_claim)
    if task.build_claim:
        claim("artifacts", task.build_claim)
    shared = []
    tests = []
    by_claim = {}
    dirs = [(f"inputs/{pr.root.name}/{folder.name}", "/tests") for folder in (task.root, task.published)]
    for v in [*frozen.shared, *pr._volumes(dirs)]:
        if not v["readOnly"]:
            raise ValueError("任务输入必须只读")
        pvc = v["pvc"]["claimName"]
        if pvc not in by_claim:
            by_claim[pvc] = f"input-{len(by_claim)}"
            claim(by_claim[pvc], pvc, True)
        item = mount(by_claim[pvc], v["mountPath"], v.get("subPath", ""))
        (tests if v["mountPath"] == "/tests" else shared).append(item)

    def container(name, mounts, command=None, *, init=False):
        if command is None and name in PORTS:
            command = ["bash", "-ec", pods.executor_command(task.tokens[name], port=PORTS[name])]
        return dict(
            name=name,
            image=task.executor.image if name == "developer" or init else check.image,
            imagePullPolicy="IfNotPresent",
            command=command or ["sleep", "infinity"],
            **({"workingDir": "/work"} if name in PORTS else {}),
            securityContext=dict(
                allowPrivilegeEscalation=False,
                capabilities=dict(drop=["ALL"]),
                readOnlyRootFilesystem=init,
            ),
            volumeMounts=mounts,
        )

    initial = []
    for developer in (True, False):
        _, layout, options = git_cache.layout(pr, developer)
        commands = [
            "python3",
            "-I",
            "-c",
            Path(git_checkout.__file__).read_text(),
            json.dumps(options),
            frozen.revision,
        ]
        if developer:
            mounts = oci.init_mounts() + [mount("development", "/kl-private", write=True)]
        else:
            commands.append(frozen.revision)
            mounts = [
                mount(oci.VOLUME, "/snapshot"),
                mount("review-source", "/stage", write=True),
                *seed,
            ]
        initial.append(
            container("prepare-dev" if developer else "prepare-review", mounts, commands, init=True)
        )
    review = [dict(v, name="review-source") if v["name"] == oci.CHECKOUT else v for v in layout] + shared
    dev = [
        mount("development", "/work", "work", write=True),
        mount("development", "/out", "out", write=True),
        *frozen.mounts,
        *shared,
    ]
    # The controlled runner owns the only build tree. The developer sees only the
    # exported result, never the writable build, verifier inputs or peer's scratch.
    dev.extend([tests[1]] if check.parallel_review else seed)
    source = [
        mount("review-source", "/stage", write=True),
        mount(oci.CHECKOUT, "/base.pack", "base.pack"),
    ]
    if task.build_prior:
        source.append(mount("artifacts", "/kl-source-times.json", ".kl-source-times.json"))
    containers = [container("developer", dev), container("source", source)]
    compiled = []
    if task.build_claim:
        containers.append(
            container("builder", [*review, tests[0], mount("artifacts", "/out", write=True), *seed])
        )
        compiled.append(mount("artifacts", "/kl-build", "build"))
    if check.parallel_review:
        containers.append(container("tests", [*review, tests[0], *compiled, *seed]))
        containers.append(container("reviewer", [*review, tests[0]]))
    else:
        containers.append(container("reviewer", [*review, tests[0], *seed]))
    selector = {
        "kubernetes.io/arch": "amd64",
        "kubernetes.io/os": "linux",
        "kernel-lab.dev/worker": "true",
    }
    if frozen.node:
        selector["kubernetes.io/hostname"] = frozen.node
    mb = max(task.settings.pod_memory_mb, check.memory_mb)
    budget = dict(cpu=str(task.settings.pod_cpu), memory=f"{mb}Mi" if mb % 1024 else f"{mb // 1024}Gi")
    labels = {TASK: task.name, OWNER: task.owner}
    spec = dict(
        restartPolicy="Never",
        terminationGracePeriodSeconds=3,
        automountServiceAccountToken=False,
        enableServiceLinks=False,
        nodeSelector=selector,
        imagePullSecrets=[dict(name=oci.PULL_SECRET)],
        topologySpreadConstraints=[
            dict(
                maxSkew=1,
                topologyKey="kubernetes.io/hostname",
                whenUnsatisfiable="ScheduleAnyway",
                labelSelector=dict(matchExpressions=[dict(key=TASK, operator="Exists")]),
            )
        ],
        resources=dict(requests=budget, limits=budget),
        securityContext=dict(
            runAsNonRoot=True,
            runAsUser=uid,
            runAsGroup=uid,
            fsGroup=uid,
            seccompProfile=dict(type="RuntimeDefault"),
        ),
        volumes=storage,
        initContainers=initial,
        containers=containers,
    )
    return dict(
        apiVersion="sandbox.opensandbox.io/v1alpha1",
        kind="BatchSandbox",
        metadata=dict(name=task.name, labels=labels),
        spec=dict(
            replicas=1, expireTime=expiry(), template=dict(metadata=dict(labels=labels), spec=spec)
        ),
    )


def validate_pod(pod, expected, owner_uid):
    spec = pod["spec"]
    meta = pod["metadata"]
    if not any(r["uid"] == owner_uid and r.get("controller") for r in meta.get("ownerReferences", ())):
        raise RuntimeError("Pod 不属于本任务的 BatchSandbox")
    if (
        meta.get("deletionTimestamp")
        or any(spec.get(k) for k in ("hostPID", "hostNetwork", "hostIPC", "shareProcessNamespace"))
        or spec.get("automountServiceAccountToken") is not False
        or spec.get("resources") != expected["resources"]
        or spec.get("nodeSelector") != expected["nodeSelector"]
        or spec.get("securityContext") != expected["securityContext"]
        or spec.get("ephemeralContainers")
    ):
        raise RuntimeError("任务 Pod 的隔离或资源配置不符")

    def volumes(items):
        return {v["name"]: v for v in items}

    if volumes(spec["volumes"]) != volumes(expected["volumes"]):
        raise RuntimeError("任务 Pod 挂载来源不符")
    for category in ("containers", "initContainers"):
        observed = spec[category]
        if len(observed) != len(expected[category]):
            raise RuntimeError("任务容器数量不符")
        for real, want in zip(observed, expected[category], strict=True):
            if any(real.get(k) != want[k] for k in ("name", "image", "command", "securityContext")):
                raise RuntimeError("任务容器身份或权限不符 " + want["name"])
            if (
                real.get("workingDir") != want.get("workingDir")
                or real.get("resources", {}).get("limits")
                or any(real.get(key) for key in ("args", "envFrom", "env", "lifecycle", "volumeDevices"))
            ):
                raise RuntimeError("任务容器附加配置异常")

            def mounts(c):
                return [dict(m, readOnly=m.get("readOnly", False)) for m in c["volumeMounts"]]

            if mounts(real) != mounts(want):
                raise RuntimeError("任务容器挂载权限不符 " + want["name"])


class Container:
    """Kubernetes exec transport. The destination always comes from the verified Pod spec."""

    def __init__(self, task, role, revision):
        self.task = task
        self.info = dict(
            task.identity,
            container=role,
            container_id=task.ids[role],
            execution=uuid4().hex,
            revision=revision,
            baseline=task.frozen.revision,
            image=task.images[role],
        )
        self.files = self
        self.role = role
        self.target = pods.target(self.info)

    async def command(self, cmd, seconds=60, data=None):
        process = await asyncio.create_subprocess_exec(
            *pods.kubectl(
                self.task.executor,
                "exec",
                "-i",
                self.info["pod"],
                "-c",
                self.role,
                "--",
                "bash",
                "-ec",
                cmd,
            ),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
            env={"PATH": os.environ["PATH"], "HOME": os.environ["HOME"]},
        )
        try:
            async with asyncio.timeout(seconds):
                out, err = await process.communicate(data or b"")
            if process.returncode:
                raise RuntimeError(
                    f"{self.role} 执行失败 {process.returncode} "
                    + (out + err)[-650:].decode(errors="replace")
                )
            return out
        finally:
            await sandbox.terminate(process)

    async def run(self, cmd, seconds):
        return (await self.command("cd /work\n" + cmd, seconds)).decode(errors="replace").strip()

    async def write_file(self, path, data, mode):
        await self.command(
            f"umask 077; cat > {shlex.quote(path)}; chmod {mode} {shlex.quote(path)}", data=data
        )

    async def read_bytes(self, path, *, range_header):
        from .verification import read

        end = int(re.fullmatch("bytes=0-([0-9]+)", range_header)[1])
        return await read(self.task.executor, self.target, path, end)


class TaskPod:
    def __init__(self, settings, projection, frozen, owner):
        self.settings = settings
        self.executor = settings.executor
        self.projection = projection
        self.frozen = frozen
        self.owner = owner
        self.name = "kl-task-" + uuid4().hex
        self.root = projection.root / self.name
        self.published = projection.root / (self.name + "-results")
        self.published_revision = None
        self.tokens = {name: secrets.token_hex(32) for name in PORTS}
        self.revision = frozen.revision
        self.dev_prior = self.build_prior = None
        self._recorded_build = None
        self.renewal = None
        self.identity = None

    async def api(self, *args, body=None):
        return await local_inputs.kubectl(self.executor, *args, body=body)

    async def start(self, workspaces, *, dev=None, build=None):
        self.dev_claim = dev.claim if dev else await workspaces.create("dev")
        self.dev_prior = dev.prior if dev else None
        self.build_claim = None
        if self.projection.project.pod_check.build_workspace:
            self.build_claim = build.claim if build else await workspaces.create("build")
            self.build_prior = build.prior if build else None
        self.root.mkdir()
        saved = self.projection.root / (self.dev_claim + "-results")
        if dev and saved.is_dir():
            saved.rename(self.published)
            self.published_revision = dev.prior["revision"]
        else:
            self.published.mkdir()
        manifest = template(self)
        self.spec = manifest["spec"]["template"]["spec"]
        await self.api(
            "create",
            "-f",
            "-",
            body=dict(
                apiVersion="networking.k8s.io/v1",
                kind="NetworkPolicy",
                metadata=manifest["metadata"],
                spec=dict(
                    podSelector=dict(matchLabels={TASK: self.name}), policyTypes=["Ingress", "Egress"]
                ),
            ),
        )
        batch = await self.api("create", "-f", "-", "-o", "json", body=manifest)
        self.uid = batch["metadata"]["uid"]
        self.renewal = asyncio.create_task(self.renew())
        async with asyncio.timeout(POD_START_SECONDS):
            while True:
                pod = await self.current()
                if (
                    pod
                    and pod["status"]["phase"] == "Running"
                    and len(pod["status"].get("containerStatuses", ())) == len(self.spec["containers"])
                    and all(c["ready"] for c in pod["status"]["containerStatuses"])
                ):
                    break
                if pod and pod["status"]["phase"] in ("Failed", "Succeeded"):
                    raise RuntimeError(f"任务 Pod 启动失败 {pod['metadata']['name']}")
                await asyncio.sleep(1)
        validate_pod(pod, self.spec, self.uid)
        self.identity = dict(
            lifetime=dict(created=now()),
            sandbox=self.name,
            pod=pod["metadata"]["name"],
            uid=pod["metadata"]["uid"],
            node=pod["spec"]["nodeName"],
            resources=pod["spec"]["resources"],
        )
        self.ids = {c["name"]: c["containerID"] for c in pod["status"]["containerStatuses"]}
        self.images = {c["name"]: c["image"] for c in self.spec["containers"]}
        if len(set(self.ids.values())) != len(self.spec["containers"]):
            raise RuntimeError("任务容器身份异常")
        return self

    def identify(self, info, roles):
        role = info.get("container")
        if (
            role not in roles
            or self.ids.get(role) != info.get("container_id")
            or any(info.get(k) != self.identity[k] for k in ("uid", "pod", "sandbox"))
            or not info.get("execution")
        ):
            raise RuntimeError("会话容器与分配的任务不符")

    @asynccontextmanager
    async def reviewer(self, info):
        self.identify(info, ("reviewer",))
        async with pods.tunnel(self.executor, info["pod"], PORTS["reviewer"]) as (url, forward):
            yield url, forward, self.tokens["reviewer"]

    async def current(self):
        rows = (await self.api("get", "pods", "-l", f"{TASK}={self.name}", "-o", "json"))["items"]
        if len(rows) > 1:
            raise RuntimeError("同一任务存在多个 Pod")
        return rows[0] if rows else None

    async def check(self):
        if self.renewal.done():
            self.renewal.result()
            raise RuntimeError("任务 Pod 租约已终止")
        pod = await self.current()
        if (
            not pod
            or pod["metadata"]["uid"] != self.identity["uid"]
            or pod["status"]["phase"] != "Running"
        ):
            raise RuntimeError("任务 Pod 已被替换或停止")
        validate_pod(pod, self.spec, self.uid)
        if {
            c["name"]: c["containerID"] for c in pod["status"]["containerStatuses"] if c["ready"]
        } != self.ids:
            raise RuntimeError("任务容器现场已变化")

    async def renew(self):
        delay = pods.RENEW_SECONDS
        while True:
            await asyncio.sleep(delay)
            try:
                await self.api(
                    "patch",
                    "batchsandbox",
                    self.name,
                    "--type=merge",
                    "-p",
                    json.dumps(dict(spec=dict(expireTime=expiry()))),
                )
                delay = pods.RENEW_SECONDS
            except (RuntimeError, OSError):
                logging.getLogger(__name__).warning("任务 %s 续期失败，稍后重试", self.name)
                delay = 30

    def released(self):
        if self.identity:
            self.identity["lifetime"]["released"] = now()

    async def stop_renewal(self):
        self.tokens.clear()
        if self.renewal:
            self.renewal.cancel()
            await asyncio.gather(self.renewal, return_exceptions=True)

    async def preserve_build(self, revision):
        """Keep a trusted build available to the next check, including after a Pod change."""
        if not self.build_prior or self.build_prior["build"]["revision"] != revision:
            return False
        # A diagnostic can switch /work to the baseline while the builder
        # still owns the candidate. Only the recorded build can survive it.
        # A reattached volume already has its producer's times. An interrupted
        # developer or a cache hit may never have run a new builder.
        if self._recorded_build is self.build_prior or self.build_prior["pod"] != self.identity["pod"]:
            return True
        if self.revision != revision:
            return False
        async with self.use("source") as source:
            index = await source.command(
                "GIT_INDEX_FILE=/stage/index git --git-dir=/stage/repo --work-tree=/stage/work ls-files --stage -z"
            )
        async with self.use("builder") as builder:
            await builder.command(
                shlex.join(
                    [
                        "python3",
                        "-I",
                        "-c",
                        Path(git_checkout.__file__).read_text(),
                        "--record-times",
                        revision,
                    ]
                ),
                data=index,
            )
        self._recorded_build = self.build_prior
        return True

    async def resume_times(self, revision):
        # The new review tree starts at the round baseline. Apply the previous
        # build's times only after the source container has selected the new tree.
        align = shlex.join(
            ["python3", "-I", "-c", Path(git_checkout.__file__).read_text(), "--resume-times", revision]
        )
        async with self.use("source") as source:
            await source.command(
                "set -o pipefail\n"
                "GIT_INDEX_FILE=/stage/index git --git-dir=/stage/repo --work-tree=/stage/work "
                "ls-files --stage -z | " + align
            )

    async def close(self, *, keep_build=False, keep_dev=False):
        await self.stop_renewal()
        await remove_group(self.executor, f"{TASK}={self.name}")
        self.released()
        for name, keep in (("dev_claim", keep_dev), ("build_claim", keep_build)):
            if not keep and (claim := getattr(self, name, None)):
                await local_inputs.remove(self.executor, "pvc", claim)
        # The owner already matched the receipt to the parked developer commit.
        # A failed start may still have the baseline in the review container.
        if keep_dev and self.published_revision:
            self.published.rename(self.projection.root / (self.dev_claim + "-results"))
        for path in self.root, self.published:
            shutil.rmtree(path, ignore_errors=True)

    @asynccontextmanager
    async def use(self, role, workspace=None):
        await self.check()
        box = Container(self, role, self.revision)
        if workspace:
            box.info["workspace"] = dict(
                kind=workspace.kind, claim=workspace.claim, resumed=bool(workspace.prior)
            )
            if workspace.prior:
                box.info["workspace"]["previous"] = workspace.prior
        yield box
        await self.check()

    @asynccontextmanager
    async def development(self, revision=None):
        from .workspaces import Mount

        mount = Mount(self.dev_claim, "dev", self.dev_prior)
        self.dev_prior = None
        try:
            async with self.use("developer", mount) as box:
                if self.projection.project.pod_check.parallel_review:
                    box.info["shared_check"] = True
                    if self.published_revision and self.published_revision != revision:
                        task_review.withdraw(self)
                    if self.published_revision:
                        box.info["prior_check"] = self.published_revision
                yield box, mount
        finally:
            self.dev_prior = mount.result


async def remove_group(executor, selector):
    """Keep network isolation until the last matching Pod is gone."""
    await local_inputs.kubectl(
        executor, "delete", "batchsandbox", "-l", selector, "--ignore-not-found", "--wait=false"
    )
    await local_inputs.kubectl(executor, "wait", "--for=delete", "pod", "-l", selector, "--timeout=15s")
    await local_inputs.kubectl(
        executor, "delete", "networkpolicy", "-l", selector, "--ignore-not-found", "--wait=false"
    )
