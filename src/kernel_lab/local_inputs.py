"""Stage compressed snapshots on K3s local-path PVCs. Only trusted Jobs can write them."""

import asyncio
import gzip
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import tarfile
import time
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from datetime import datetime
from uuid import uuid4

from . import git_cache, oci, pods, sandbox
from .config import POD_START_SECONDS

SNAPSHOT = "kernel-lab.dev/snapshot"
SHA = "kernel-lab.dev/sha256"
PLACED = "volume.kubernetes.io/selected-node"
STAGING = "kernel-lab.dev/staging"
OWNER = "kernel-lab.dev/run"
RUN = ContextVar("run", default=None)

# The Job sees one archive and one new PVC, never a credential or the rest of the share.
# Check the bytes before extracting. Do not run any code from the archive.
EXTRACT = """import hashlib, os, shutil, sys, tarfile
expected = sys.argv[1]
os.chdir('/target')
os.umask(0o022)
source = sys.stdin.buffer if sys.argv[2:] == ['--stdin'] else open('/bundle', 'rb')
with source as src, open('incoming', 'xb') as dst:
    shutil.copyfileobj(src, dst, 1024 * 1024)
with open('incoming', 'rb') as f:
    if hashlib.file_digest(f, 'sha256').hexdigest() != expected:
        raise ValueError('archive digest mismatch')
os.mkdir('staging')
with tarfile.open('incoming') as archive:
    archive.extractall('staging', filter='data')
os.remove('incoming')
os.rename('staging', expected)
print(expected)
"""


@contextmanager
def compressed(out):
    if not shutil.which("pigz"):
        with gzip.GzipFile(filename="", fileobj=out, mode="wb", compresslevel=1, mtime=0) as stream:
            yield stream
        return
    with subprocess.Popen(["pigz", "-n", "-1", "-p", "4"], stdin=subprocess.PIPE, stdout=out) as proc:
        with proc.stdin:
            yield proc.stdin
        if proc.wait():
            raise RuntimeError("压缩本地输入失败")


def archive(dest, entries, placeholders=(), *, image_uid=None, omit=()):
    """Store trees with POSIX modes and links, omitting the contents of nested mounts."""

    def select(info):
        if info.name in omit:
            return None
        if image_uid is not None and any(p.startswith(".wh.") for p in info.name.split("/")):
            raise ValueError("OCI 层保留文件名不能作为输入")
        # A reference checkout must not publish the operator's Git metadata.
        # Private submodule checkouts in deps/ need their own Git objects.
        if info.name.startswith("refs/") and ".git" in info.name.split("/"):
            return None
        if info.name in placeholders:
            if info.islnk():
                info.type, info.linkname = tarfile.REGTYPE, ""
            if not (info.isdir() or info.isfile()):
                raise ValueError("本地卷挂载点类型异常")
            info.size = 0
        elif any(info.name.startswith(p + "/") for p in placeholders):
            return None
        if not (info.isfile() or info.isdir() or info.issym() or info.islnk()):
            raise ValueError("不能分发设备或特殊文件")
        info.uid = info.gid = image_uid or 0
        info.uname = info.gname = ""
        info.mode &= 0o755
        return info

    with dest.open("xb") as out, compressed(out) as stream:
        with tarfile.open(fileobj=stream, mode="w|", bufsize=1024 * 1024) as tar:
            for name, path in entries:
                tar.add(path, arcname=name, filter=select)
    with dest.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def manifests(name, image, share, bundle, digest, nodes, *, persistent):
    if not nodes and share is not None:
        raise ValueError("共享卷解包需要指定允许的节点")
    if share is None and persistent:
        raise ValueError("临时传输不能用作节点缓存")
    labels = {"kernel-lab.dev/inputs": "cache" if persistent else "source"}
    claim = dict(
        apiVersion="v1",
        kind="PersistentVolumeClaim",
        metadata=dict(name=name, labels=labels, annotations={SHA: digest}),
        spec=dict(
            storageClassName="local-path",
            accessModes=["ReadWriteOnce"],
            resources=dict(requests=dict(storage="8Gi" if persistent else "1Gi")),
        ),
    )
    spec = dict(
        restartPolicy="Never",
        automountServiceAccountToken=False,
        nodeSelector={
            "kernel-lab.dev/worker": "true",
            "kubernetes.io/arch": "amd64",
            "kubernetes.io/os": "linux",
        },
        affinity={},
        securityContext={
            "runAsNonRoot": True,
            "runAsUser": 1000,
            "runAsGroup": 1000,
            "seccompProfile": {"type": "RuntimeDefault"},
        },
        volumes=[dict(name="local", persistentVolumeClaim=dict(claimName=name))],
        containers=[
            dict(
                name="extract",
                image=image,
                imagePullPolicy="IfNotPresent",
                command=["python3", "-I", "-c", EXTRACT, digest],
                securityContext={
                    "allowPrivilegeEscalation": False,
                    "capabilities": {"drop": ["ALL"]},
                    "readOnlyRootFilesystem": True,
                },
                volumeMounts=[dict(name="local", mountPath="/target")],
                resources=dict(
                    requests=dict(cpu="500m", memory="256Mi"), limits=dict(cpu="2", memory="1Gi")
                ),
            )
        ],
    )
    if nodes:
        spec["affinity"]["nodeAffinity"] = dict(
            requiredDuringSchedulingIgnoredDuringExecution=dict(
                nodeSelectorTerms=[
                    dict(matchFields=[dict(key="metadata.name", operator="In", values=[node])])
                    for node in nodes
                ]
            )
        )
    writer = spec["containers"][0]
    if share is None:
        # Plain Git projects need no permanent file share. The Job is the sole writer.
        writer.update(stdin=True, stdinOnce=True)
        writer["command"].append("--stdin")
        spec["priorityClassName"] = "kernel-lab-review"
    else:
        spec["volumes"].insert(
            0, dict(name="input", persistentVolumeClaim=dict(claimName=share, readOnly=True))
        )
        writer["volumeMounts"].insert(
            0, dict(name="input", mountPath="/bundle", subPath=bundle, readOnly=True)
        )
    if not persistent:
        spec["topologySpreadConstraints"] = [
            dict(
                maxSkew=1,
                topologyKey="kubernetes.io/hostname",
                whenUnsatisfiable="DoNotSchedule",
                nodeTaintsPolicy="Honor",
                labelSelector=dict(matchLabels=labels),
            )
        ]
        spec["affinity"]["podAntiAffinity"] = dict(
            preferredDuringSchedulingIgnoredDuringExecution=[
                dict(
                    weight=100,
                    podAffinityTerm=dict(
                        topologyKey="kubernetes.io/hostname",
                        labelSelector=dict(
                            matchExpressions=[dict(key="opensandbox.io/id", operator="Exists")]
                        ),
                    ),
                )
            ]
        )
    job = dict(
        apiVersion="batch/v1",
        kind="Job",
        metadata=dict(name=name, labels=labels),
        spec=dict(
            suspend=True,
            backoffLimit=0,
            activeDeadlineSeconds=600 if persistent else 120,
            ttlSecondsAfterFinished=86400,
            template=dict(metadata=dict(labels=labels), spec=spec),
        ),
    )
    return claim, job


async def kubectl(executor, *args, body=None):
    proc = await asyncio.create_subprocess_exec(
        *pods.kubectl(executor, "--request-timeout=20s", *args),
        stdin=asyncio.subprocess.PIPE if body else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env={"PATH": os.environ["PATH"], "HOME": os.environ["HOME"]},
    )
    operation = asyncio.create_task(proc.communicate(json.dumps(body).encode() if body else None))
    try:
        stdout, stderr = await asyncio.shield(operation)
    except asyncio.CancelledError:
        # Let the bounded API request settle before its caller deletes the resources.
        await operation
        raise
    if proc.returncode:
        raise RuntimeError("K3s 输入卷操作失败 " + stderr.decode(errors="replace")[-500:])
    return json.loads(stdout) if stdout and "-o" in args else None


async def remove(executor, kind, name):
    await kubectl(executor, "delete", kind, name, "--ignore-not-found", "--wait=false")


async def discard_stage(executor, kind, owner):
    # A lost create response gives us no UID. Match our unique label in the API,
    # never delete a same-named object owned by another request.
    await kubectl(
        executor, "delete", kind, "-l", f"{STAGING}={owner}", "--ignore-not-found", "--wait=false"
    )


async def reap_suspended(executor, *, run=None):
    """A suspended Job never reaches the TTL controller after a process crash."""
    try:
        selector = f"{STAGING},{OWNER}={run}" if run else STAGING
        result = await kubectl(executor, "get", "jobs", "-l", selector, "-o", "json")
        for job in result["items"]:
            meta = job["metadata"]
            owner = meta["labels"].get(STAGING, "")
            if (
                job["spec"].get("suspend") is not True
                or not re.fullmatch("[0-9a-f]{32}", owner)
                or meta["name"] not in ("kl-source-" + owner, "kl-cache-" + owner)
                or meta["labels"].get(OWNER) != run
                or (
                    not run
                    and time.time() - datetime.fromisoformat(meta["creationTimestamp"]).timestamp() < 300
                )
            ):
                continue
            await discard_stage(executor, "job,pvc", owner)
    except (KeyError, ValueError, RuntimeError, OSError):
        logging.getLogger(__name__).exception("暂停的输入任务清理失败")


async def upload(executor, name, bundle):
    """Send a single verified archive over Kubernetes stdin, never via a host mount."""
    with bundle.open("rb") as stream:
        process = await asyncio.create_subprocess_exec(
            *pods.kubectl(
                executor, "attach", "-i", "--pod-running-timeout=90s", "job/" + name, "-c", "extract"
            ),
            stdin=stream,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            env={"PATH": os.environ["PATH"], "HOME": os.environ["HOME"]},
            start_new_session=True,
        )
        try:
            _, err = await process.communicate()
            if process.returncode:
                raise RuntimeError("K3s 验收快照传输失败 " + err.decode(errors="replace")[-400:])
        finally:
            await sandbox.terminate(process)


@asynccontextmanager
async def stage(executor, inputs, bundle, digest, nodes, *, persistent=False, key=None):
    """The scheduler places the unpack Job. Its local PVC then constrains OpenSandbox to that node."""
    owner = uuid4().hex
    name = ("kl-cache-" if persistent else "kl-source-") + owner
    claim, job = manifests(
        name,
        inputs.image if inputs else executor.image,
        inputs.claim if inputs else None,
        "inputs/" + bundle.relative_to(inputs.staging).as_posix() if inputs else None,
        digest,
        nodes,
        persistent=persistent,
    )
    for resource in (claim, job):
        resource["metadata"]["labels"][STAGING] = owner
        if run := RUN.get():
            resource["metadata"]["labels"][OWNER] = run
    if key:
        # The Job is the publication record. Its TTL also collects the dependent PVC.
        for resource in (claim, job):
            meta = resource["metadata"]
            meta["labels"] = {**meta["labels"], SNAPSHOT: key[:40]}
            meta["annotations"] = {SNAPSHOT: key, SHA: digest}
    keep = False
    try:
        created = await kubectl(executor, "create", "-f", "-", "-o", "json", body=job)
        if not persistent:
            claim["metadata"]["ownerReferences"] = [
                dict(apiVersion="batch/v1", kind="Job", name=name, uid=created["metadata"]["uid"])
            ]
        await kubectl(executor, "create", "-f", "-", body=claim)
        await kubectl(executor, "patch", "job", name, "--type=merge", "-p", '{"spec":{"suspend":false}}')
        async with asyncio.timeout(job["spec"]["activeDeadlineSeconds"] + 30):
            if not inputs:
                await kubectl(
                    executor,
                    "wait",
                    "job/" + name,
                    "--for=jsonpath={.status.ready}=1",
                    "--request-timeout=100s",
                    "--timeout=90s",
                )
                await upload(executor, name, bundle)
            while True:
                state = (await kubectl(executor, "get", "job", name, "-o", "json")).get("status", {})
                if state.get("succeeded"):
                    break
                if state.get("failed") or any(
                    c["type"] == "Failed" for c in state.get("conditions", [])
                ):
                    raise RuntimeError(f"节点解包失败 {name}，请核对卷、摘要和文件类型")
                await asyncio.sleep(1)
        pvc = await kubectl(executor, "get", "pvc", name, "-o", "json")
        node = pvc["metadata"]["annotations"][PLACED]
        if (nodes and node not in nodes) or pvc["status"]["phase"] != "Bound":
            raise RuntimeError("本地卷未绑定到允许的节点")
        yield name, node
        keep = persistent or bool(key)
    finally:
        if not (keep and key):
            try:
                await discard_stage(executor, "job", owner)
            finally:
                if not keep:
                    await discard_stage(executor, "pvc", owner)


def mounts(projection, volumes, roots, source, digest, node):
    cache = projection.cache
    result = []

    def add(template, path, claim):
        result.append(
            template
            | dict(
                name=f"input-{len(result)}",
                subPath=path,
                readOnly=True,
                pvc=dict(claimName=claim, createIfNotExists=False),
            )
        )

    for item in volumes:
        sub = item["subPath"]
        if item["pvc"]["claimName"] != projection.inputs.claim:
            add(item, sub, item["pvc"]["claimName"])
        elif (
            item["mountPath"] == "/kl-ccache"
            or sub in projection.staged_paths
            and not sub.startswith("refs/")
        ):
            add(item, sub, projection.inputs.claim)
        elif sub.startswith("refs/"):
            if sub.removeprefix("refs/") in cache.resources:
                add(item, f"{cache.sha256}/{sub}", cache.claims[node])
            else:
                add(item, sub, projection.inputs.claim)
        elif item["mountPath"] in ("/work", "/tmp/base.pack"):
            add(item, f"{digest}/source", source)
    for root in roots:
        add(dict(mountPath="/work/" + str(root)), f"{cache.sha256}/deps/{root}", cache.claims[node])
    return result


def replicas(items, key, now):
    """Return just the published volumes. Creating a PVC does not publish a snapshot."""
    jobs = {}
    for item in items:
        meta = item["metadata"]
        if item["kind"] != "Job" or meta.get("deletionTimestamp"):
            continue
        status = item.get("status", {})
        finish = status.get("completionTime")
        if not finish or status.get("succeeded") != 1 or status.get("failed"):
            continue
        # A queued Pod must be able to finish scheduling before TTL collection.
        if (
            datetime.fromisoformat(finish).timestamp() + item["spec"]["ttlSecondsAfterFinished"]
            <= now + POD_START_SECONDS
        ):
            continue
        jobs[meta["name"]] = meta

    ready = {}
    for item in items:
        meta = item["metadata"]
        name = meta["name"]
        job = jobs.get(name)
        if not job or item["kind"] != "PersistentVolumeClaim" or meta.get("deletionTimestamp"):
            continue
        tags = meta["annotations"]
        digest = tags[SHA]
        if (
            not re.fullmatch(r"kl-source-[0-9a-f]{32}", name)
            or not re.fullmatch(r"[a-f0-9]{64}", digest)
            or tags[SNAPSHOT] != key
            or job["annotations"][SNAPSHOT] != key
            or job["annotations"][SHA] != digest
            or not any(
                ref["kind"] == "Job" and ref["uid"] == job["uid"]
                for ref in meta.get("ownerReferences", [])
            )
            or item["spec"]["storageClassName"] != "local-path"
            or item["status"]["phase"] != "Bound"
        ):
            raise RuntimeError("源码缓存与已完成的 K3s Job 不一致")
        ready[tags[PLACED]] = (name, digest)
    return ready


def reuse_candidates(nodes, items, ready, load, uploading=0):
    # WaitForFirstConsumer has already placed an unpack Job on each bound disk.
    # A concurrent reader can use a finished replica while others are still filling.
    assigned = {
        item["metadata"].get("annotations", {}).get(PLACED)
        for item in items
        if item["kind"] == "PersistentVolumeClaim" and not item["metadata"].get("deletionTimestamp")
    }
    candidates = [n for n in nodes if n in ready or n not in assigned] or nodes
    # While archiving, no PVC exists yet. Once uploads cover all cold workers,
    # a concurrent checkout can immediately use an already published replica.
    warm = [n for n in nodes if n in ready]
    if warm and len(warm) + uploading >= len(nodes):
        candidates = warm
    least = min(load[n] for n in candidates)
    return [n for n in candidates if load[n] == least]


async def source_volume(executor, projection, label, key, nodes):
    records, workers = await asyncio.gather(
        kubectl(executor, "get", "jobs,pvc", "-l", f"{SNAPSHOT}={key[:40]}", "-o", "json"),
        kubectl(executor, "get", "nodes", "-l", "kernel-lab.dev/worker=true", "-o", "json"),
    )
    available = {
        n["metadata"]["name"]
        for n in workers["items"]
        if not n["spec"].get("unschedulable")
        and not n["metadata"].get("deletionTimestamp")
        and any(c["type"] == "Ready" and c["status"] == "True" for c in n["status"]["conditions"])
    }
    nodes = [n for n in nodes if n in available]
    if not nodes:
        raise RuntimeError("没有就绪的缓存节点")
    ready = replicas(records["items"], key, time.time())
    # Do not pin every parallel checkout to the same warm disk. Kubernetes places
    # cache misses via the unpack Job and WaitForFirstConsumer.
    nodes = reuse_candidates(
        nodes, records["items"], ready, projection.active_nodes, projection.source_uploads[key]
    )
    for n in nodes:
        if n in ready:
            name, digest = ready[n]
            return name, n, digest, 0

    source = projection.root / (label or "base.pack")
    roots = projection.snapshot_roots[label or "baseline"]
    bundle = projection.root / (uuid4().hex + ".tar.gz")
    projection.source_uploads[key] += 1
    try:
        digest = await asyncio.to_thread(
            archive, bundle, [("source", source)], {"source/" + str(p) for p in roots}
        )
        async with stage(executor, projection.inputs, bundle, digest, nodes, key=key) as (name, n):
            return name, n, digest, bundle.stat().st_size
    finally:
        projection.source_uploads[key] -= 1
        bundle.unlink(missing_ok=True)


@asynccontextmanager
async def localize(
    executor, projection, volumes, *, node=None, receipt=None, checkout=None, allow_build=True
):
    if not projection or not projection.cache:
        yield volumes
        return
    t0 = time.monotonic()
    cache = projection.cache
    if node is not None and node not in cache.claims:
        raise ValueError("该节点没有预置缓存")
    nodes = [node] if node is not None else list(cache.claims)
    snapshot = next((v for v in volumes if v["mountPath"] == "/work"), None)
    label = snapshot["subPath"].split("/")[-1] if snapshot else None
    if projection.git_cache:
        yield await git_cache.snapshot(
            projection,
            volumes,
            label,
            receipt,
            archive,
            node,
            checkout=checkout,
            allow_build=allow_build,
        )
        return
    if label and projection.inputs.image_inputs and node is None:
        # The kubelet resolves the immutable image *after* scheduling. No local
        # PVC, unpack Job, or node choice is needed before submitting Pod.
        yield await oci.snapshot(projection, volumes, label, receipt, archive)
        return
    key = projection.source_key(label)
    # Limit concurrent publications of one input; never hold this slot for the sandbox lifetime.
    slots = projection.source_slots.setdefault((key, node), asyncio.Semaphore(len(nodes)))
    async with slots:
        claim, placed, digest, size = await source_volume(executor, projection, label, key, nodes)
        projection.active_nodes[placed] += 1
    try:
        current = await kubectl(executor, "get", "pvc", cache.claims[placed], "-o", "json")
        tags = current["metadata"]["annotations"]
        if (
            current["metadata"].get("deletionTimestamp")
            or current["status"]["phase"] != "Bound"
            or current["spec"]["storageClassName"] != "local-path"
            or tags[SHA] != cache.sha256
            or tags[PLACED] != placed
        ):
            raise RuntimeError("节点缓存与发布清单不符")
        if receipt is not None:
            receipt["local_inputs"] = dict(
                node=placed,
                cache_sha256=cache.sha256,
                source_sha256=digest,
                source_key=key,
                source_claim=claim,
                cache_hit=size == 0,
                bytes=size,
                seconds=round(time.monotonic() - t0, 3),
            )
        roots = projection.snapshot_roots[label or "baseline"]
        yield mounts(projection, volumes, roots, claim, digest, placed)
    finally:
        projection.active_nodes[placed] -= 1
