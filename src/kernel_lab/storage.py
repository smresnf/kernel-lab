"""Discover registered read-only CSI shares. Directory browsing never uses a host mount."""

import asyncio
import json
import os
import re
import time
from contextlib import suppress
from uuid import uuid4

from pydantic import Field

from . import local_inputs, pods
from .config import SharedDirectory
from .sandbox import terminate

LABEL = "kernel-lab.dev/storage"


class Browse(SharedDirectory):
    after: str = Field(default="", max_length=255)


def registered(items, namespace):
    """Expose only the PV/PVC pairs managed by install.sh volume. Never publish Secret references."""
    pvs = {}
    claims = []
    for item in items:
        meta = item["metadata"]
        if meta.get("deletionTimestamp") or item.get("status", {}).get("phase") != "Bound":
            continue
        if item["kind"] == "PersistentVolume":
            pvs[meta["name"]] = item
        elif item["kind"] == "PersistentVolumeClaim" and meta["namespace"] == namespace:
            claims.append(item)
    result = {}
    for claim in claims:
        meta = claim["metadata"]
        key = meta["name"]
        volume = claim["spec"].get("volumeName")
        pv = pvs.get(volume)
        if not pv or volume != "kl-share-" + key:
            continue
        spec = pv["spec"]
        ref = spec.get("claimRef", {})
        csi = spec.get("csi", {})
        if (
            meta.get("labels", {}).get(LABEL) != key
            or pv["metadata"].get("labels", {}).get(LABEL) != key
            or ref.get("namespace") != namespace
            or ref.get("name") != key
            or ref.get("uid") != meta["uid"]
            or csi.get("driver") != "smb.csi.k8s.io"
            or csi.get("readOnly") is not True
            or spec.get("accessModes") != ["ReadOnlyMany"]
            or claim["spec"].get("accessModes") != ["ReadOnlyMany"]
            or not {"ro", "seal", "noexec", "nodev", "nosuid"} <= set(spec.get("mountOptions", []))
        ):
            continue
        source = csi.get("volumeAttributes", {}).get("source", "")
        match = re.fullmatch(r"//(10\.85\.35\.[1-9]\d{0,2})/([A-Za-z0-9_-]{1,64})", source)
        if not match or int(match[1].split(".")[-1]) > 254:
            continue
        address, share = match.groups()
        labels = pv["metadata"].get("annotations", {})
        result[key] = dict(
            claim=key,
            uid=meta["uid"],
            address=address,
            share=share,
            node=labels.get("kernel-lab.dev/node") or address,
            directory=labels.get("kernel-lab.dev/directory") or share,
        )
    return result


async def catalog(executor):
    if executor is None:
        return {}
    try:
        data = await local_inputs.kubectl(executor, "get", "pv,pvc", "-l", LABEL, "-o", "json")
    except (OSError, RuntimeError, ValueError) as exc:
        raise RuntimeError("无法从 K3s 读取共享目录，请检查集群连接和卷权限") from exc
    return registered(data["items"], executor.namespace)


async def authorize(executor, refs):
    shares = await catalog(executor)
    for ref in refs:
        if shares.get(ref.claim, {}).get("uid") != ref.uid:
            raise ValueError("共享目录已移除、更换或未就绪，请重新选择")


# Run a fixed program in the trusted reader, with data passed as a single JSON argument.
# Open each component relative to its parent so no symlink can redirect a lookup.
LIST = r"""import heapq, json, os, re, sys
request = json.loads(sys.argv[1])
flags = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW
try:
    fd = os.open('/share', flags)
    if not os.fstatvfs(fd).f_flag & os.ST_RDONLY:
        raise PermissionError()
    for name in request['path'].split('/') if request['path'] else ():
        child = os.open(name, flags, dir_fd=fd)
        os.close(fd)
        fd = child
    with os.scandir(fd) as entries:
        names = heapq.nsmallest(101, (
            e.name for e in entries
            if e.name > request['after'] and e.name not in ('.git','.ssh','.gnupg')
            and not re.search(r'[\\:\x00-\x1f\x7f\ud800-\udfff]', e.name)
            and e.is_dir(follow_symlinks=False)
        )) if request['list'] else []
    print(json.dumps(dict(children=names[:100], more=len(names)>100)))
except OSError:
    print(json.dumps(dict(error=True)))
"""


def reader_job(name, image, claim):
    container = dict(
        name="directories",
        image=image,
        imagePullPolicy="IfNotPresent",
        command=["sleep", "120"],
        resources=dict(requests=dict(cpu="10m", memory="32Mi"), limits=dict(cpu="250m", memory="96Mi")),
        securityContext=dict(
            runAsNonRoot=True,
            runAsUser=1000,
            runAsGroup=1000,
            readOnlyRootFilesystem=True,
            allowPrivilegeEscalation=False,
            capabilities=dict(drop=["ALL"]),
            seccompProfile=dict(type="RuntimeDefault"),
        ),
        volumeMounts=[dict(name="data", mountPath="/share", readOnly=True)],
    )
    spec = dict(
        restartPolicy="Never",
        automountServiceAccountToken=False,
        enableServiceLinks=False,
        terminationGracePeriodSeconds=1,
        containers=[container],
        volumes=[dict(name="data", persistentVolumeClaim=dict(claimName=claim, readOnly=True))],
    )
    return dict(
        apiVersion="batch/v1",
        kind="Job",
        metadata=dict(name=name),
        spec=dict(
            backoffLimit=0,
            activeDeadlineSeconds=150,
            ttlSecondsAfterFinished=0,
            template=dict(metadata=dict(labels={"kernel-lab.dev/browse": "true"}), spec=spec),
        ),
    )


async def read(executor, name, request):
    proc = await asyncio.create_subprocess_exec(
        *pods.kubectl(
            executor,
            "exec",
            "--pod-running-timeout=20s",
            "job/" + name,
            "-c",
            "directories",
            "--",
            "python3",
            "-I",
            "-c",
            LIST,
            json.dumps(request),
        ),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env={"PATH": os.environ["PATH"], "HOME": os.environ["HOME"]},
        start_new_session=True,
    )
    try:
        async with asyncio.timeout(28):
            out, _ = await proc.communicate()
    finally:
        await terminate(proc)
    if proc.returncode:
        raise RuntimeError("无法打开共享目录")
    return json.loads(out)


class Browser:
    """Reuse a short-lived reader for clicks in one share. K3s reaps it even after a crash."""

    def __init__(self, executor):
        self.executor = executor
        self.readers = {}
        self.locks = {}

    async def close(self):
        for name, _ in self.readers.values():
            with suppress(OSError, RuntimeError):
                await local_inputs.remove(self.executor, "job", name)
        self.readers.clear()
        self.locks.clear()

    async def query(self, ref, *, children=False, after=""):
        # Serialize only startup of the same PVC. Reads and unrelated shares are independent.
        lock = self.locks.setdefault(ref.uid, asyncio.Lock())
        name = None
        try:
            async with lock:
                name, expiry = self.readers.get(ref.uid, (None, 0))
                if expiry <= time.monotonic():
                    name = "kl-directories-" + uuid4().hex
                    job = reader_job(name, self.executor.image, ref.claim)
                    await local_inputs.kubectl(self.executor, "create", "-f", "-", body=job)
                    await local_inputs.kubectl(
                        self.executor,
                        "wait",
                        "job/" + name,
                        "--for=jsonpath={.status.ready}=1",
                        "--timeout=18s",
                    )
                    self.readers[ref.uid] = (name, time.monotonic() + 90)
            result = await read(self.executor, name, dict(path=ref.subpath, list=children, after=after))
        except (OSError, RuntimeError, ValueError, TimeoutError) as exc:
            if name and self.readers.get(ref.uid, (None,))[0] == name:
                self.readers.pop(ref.uid)
            # The Job has an active deadline and a TTL. Don't kill an in-flight sibling read.
            raise RuntimeError("共享目录暂时不可用，请检查存储节点和只读卷后重试") from exc
        if result.get("error"):
            raise ValueError("目录不存在、无权读取或路径包含链接，请重新选择")
        return result

    async def browse(self, request):
        if not self.executor:
            raise ValueError("浏览共享目录需要服务端配置独立 Pod 执行器")
        await authorize(self.executor, [request])
        return await self.query(request, children=True, after=request.after)

    async def validate(self, project):
        refs = project.shared.values()
        if refs:
            await authorize(self.executor, refs)
            await asyncio.gather(*(self.query(ref) for ref in refs))
