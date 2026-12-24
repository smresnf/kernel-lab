"""Reproduce the original triContact baseline on each selected K3s node, sequentially."""

import asyncio
import hashlib
import json
import os
import sys
import time
from contextlib import closing
from pathlib import Path

from kernel_lab import local_inputs, oci, repo, verification
from kernel_lab.config import Settings
from kernel_lab.inputs import Projection


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


async def sandbox_pods(executor):
    listing = await local_inputs.kubectl(
        executor, "get", "pods", "-l", "opensandbox.io/id", "-o", "json"
    )
    return listing["items"]


async def observe(executor, project, volumes, result, previous):
    portable = isinstance(volumes, oci.ImageInputs)
    source = (
        None if portable else next(v["pvc"]["claimName"] for v in volumes if v["mountPath"] == "/work")
    )
    while True:
        for pod in await sandbox_pods(executor):
            if pod["metadata"]["uid"] in previous or pod["metadata"].get("deletionTimestamp"):
                continue
            spec = pod["spec"]
            if portable:
                if not any(
                    v.get("image", {}).get("reference") == volumes.reference for v in spec["volumes"]
                ):
                    continue
            elif not any(
                v.get("persistentVolumeClaim", {}).get("claimName") == source for v in spec["volumes"]
            ):
                continue
            if pod["status"]["phase"] != "Running":
                continue
            if portable:
                result["node"] = spec["nodeName"]
                result["input_mounts"] = len(volumes.mounts)
            else:
                assert source == result["local_inputs"]["source_claim"]
            sandbox = next(c for c in spec["containers"] if c["name"] == "sandbox")
            claims = {
                v["name"]: v["persistentVolumeClaim"]["claimName"]
                for v in spec["volumes"]
                if "persistentVolumeClaim" in v
            }
            shared = [m for m in sandbox["volumeMounts"] if m["name"] in claims]
            status = next(c for c in pod["status"]["containerStatuses"] if c["name"] == "sandbox")
            assert sandbox["image"] == project.pod_check.image and spec["nodeName"] == result["node"]
            result.update(
                uid=pod["metadata"]["uid"],
                pod=pod["metadata"]["name"],
                image=status["imageID"],
                resources=sandbox["resources"],
                mounts=len(shared) + result.get("input_mounts", 0),
                remote_paths=[
                    v["mountPath"] for v in shared if claims[v["name"]] == project.inputs.claim
                ],
                claims=sorted(set(claims.values())),
            )
            print("Running", result["pod"], spec["nodeName"], result["resources"])
            return
        await asyncio.sleep(1)


async def run(settings, projection, check, folder, node=None):
    receipt = {"node": node, "base": repo.revision(projection.base)}
    folder.mkdir()

    # Warm runs can share a source PVC with a still-terminating previous Pod.
    previous = {pod["metadata"]["uid"] for pod in await sandbox_pods(settings.executor)}
    start = time.monotonic()
    async with local_inputs.localize(
        settings.executor,
        projection,
        projection.verification(projection.base, "baseline"),
        node=node,
        receipt=receipt,
    ) as volumes:
        if node is None and not isinstance(volumes, oci.ImageInputs):
            receipt["node"] = node = receipt["local_inputs"]["node"]
        print("Staged", receipt["local_inputs"])
        timer = time.monotonic()
        observer = asyncio.create_task(
            observe(settings.executor, projection.project, volumes, receipt, previous)
        )
        try:
            outcome = await verification.run(settings, check, projection, volumes, "d1")
            end = time.monotonic()
            receipt.update(
                seconds=round(end - start, 3), verification_seconds=round(end - timer, 3), **outcome
            )
            await asyncio.wait_for(observer, 2)
            assert receipt["uid"] == outcome["executor"]["uid"]
        finally:
            observer.cancel()
            await asyncio.gather(observer, return_exceptions=True)
    receipt.update(
        including_cleanup=round(time.monotonic() - start, 3),
        test_sha256=hashlib.sha256(check.command.encode()).hexdigest(),
        verifier_sha256=sha256(check.verifier) if check.verifier else None,
    )
    (folder / "receipt.json").write_text(json.dumps(receipt, indent=2))
    print(json.dumps({k: v for k, v in receipt.items() if k != "output"}))
    print(receipt["output"][:1500])
    if receipt["output"].splitlines()[:1] != [receipt["pod"]]:
        raise RuntimeError(f"{node} 的 Pod 输出缺少 Pod 名或与 Kubernetes 不符")
    if (
        receipt["exit"] != 21
        or "collinearSeparated=1" not in receipt["output"]
        or receipt["output"].count("All tests passed") != 4
    ):
        raise RuntimeError("未复现原版的 triContact 反例")
    return receipt


async def main():
    config = Path(os.environ["KERNEL_LAB_PODS"])
    settings = Settings.load(config)
    project = settings.projects["zm"]
    check = project.pod_check
    check.command += "\n" + check.suites["triangles"]
    nodes = os.environ["KERNEL_LAB_REQUIRED_NODES"].split(",")
    sha = repo.revision(project.repo, sys.argv[1])
    folder = config.parent
    base = folder / "base"
    t = time.monotonic()
    mounts = repo.prepare(project.repo, base, sha)
    repo.verify_inputs(base, mounts)
    with closing(Projection(project, folder, base, mounts)) as projection:
        if not projection.cache:
            raise ValueError("需要配置节点缓存")
        print("Snapshot", sha, "seconds", round(time.monotonic() - t, 3))
        for node in nodes:
            if node not in projection.cache.claims:
                raise ValueError("节点缓存没有准备好")
            await run(settings, projection, check, folder / node, node)


if __name__ == "__main__":
    asyncio.run(main())
