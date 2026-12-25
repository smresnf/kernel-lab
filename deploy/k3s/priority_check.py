"""Test the K3s queue with real project checkouts and an independent Pod run. No model calls."""

import asyncio
import json
import os
import secrets
import sys
import time
from collections import Counter
from contextlib import closing
from pathlib import Path

import benchmark

from kernel_lab import local_inputs, pods, repo
from kernel_lab.config import Settings
from kernel_lab.inputs import Projection
from kernel_lab.runtime import Lab


def inspect_pod(pod, claims):
    spec, meta, status = pod["spec"], pod["metadata"], pod["status"]
    container = next(c for c in spec["containers"] if c["name"] == "sandbox")
    resources = container["resources"]
    assert resources["requests"]["cpu"] == resources["limits"]["cpu"] == "4"
    pinned = [
        v["persistentVolumeClaim"]["claimName"]
        for v in spec["volumes"]
        if v.get("persistentVolumeClaim", {}).get("claimName") in claims
    ]
    image_inputs = [v["image"]["reference"] for v in spec["volumes"] if "image" in v]
    if meta["labels"]["role"] == "review":
        assert not pinned and len(image_inputs) == 1
        assert not spec.get("affinity", {}).get("nodeAffinity")
        assert "kubernetes.io/hostname" not in spec["nodeSelector"]
        node = None
    elif image_inputs:
        assert not pinned and len(image_inputs) == 1
        node = spec["nodeSelector"].get("kubernetes.io/hostname")
        if node:
            assert node in claims.values() and spec.get("nodeName", node) == node
    else:
        (claim,) = pinned
        node = claims[claim]
        assert spec.get("nodeName", node) == node
    scheduled = next((c for c in status.get("conditions", []) if c["type"] == "PodScheduled"), {})
    return dict(
        pod=meta["name"],
        uid=meta["uid"],
        role=meta["labels"]["role"],
        target=node,
        images=image_inputs,
        node=spec.get("nodeName"),
        phase=status["phase"],
        priority=spec["priority"],
        priority_class=spec.get("priorityClassName"),
        grace=spec["terminationGracePeriodSeconds"],
        policy=spec.get("preemptionPolicy"),
        reason=scheduled.get("reason"),
        deleting=bool(meta.get("deletionTimestamp")),
        resources=resources,
        restarts=sum(c["restartCount"] for c in status.get("containerStatuses", [])),
    )


async def test(settings, projection, pack, sha, folder):
    lab = Lab(settings, folder / "runs")
    claims = {claim: node for node, claim in projection.cache.claims.items()}
    count = 3 * len(claims)
    node = os.environ.get("KERNEL_LAB_RELEASE_NODE", "lab-server")
    if node not in claims.values() or not projection.inputs.image_inputs:
        raise ValueError("需要验收镜像卷和指定的开发节点")
    assert len(claims) == 3 and settings.pod_cpu == projection.project.pod_check.cpu == 4
    assert settings.pool.capacity >= count + len(claims)
    assert min(settings.max_agents, settings.max_slots) > count + len(claims)
    assert not await benchmark.sandbox_pods(settings.executor), "Run on an idle pool"
    attachments = projection.development(pack)
    live = {}
    started = time.monotonic()
    previous = None

    def record(event, **data):
        entry = dict(event=event, t=round(time.monotonic() - started, 3), utc=time.time(), **data)
        with (folder / "priority.jsonl").open("a") as f:
            f.write(json.dumps(entry) + "\n")
        if event != "pods":
            print(entry, flush=True)

    async def poll():
        nonlocal previous
        rows = [inspect_pod(p, claims) for p in await benchmark.sandbox_pods(settings.executor)]
        rows.sort(key=lambda r: r["uid"])
        if previous != rows:
            previous = rows
            record("pods", pods=rows)
        return {r["uid"]: r for r in rows}

    async def wait_for(predicate, seconds=130):
        async with asyncio.timeout(seconds):
            while True:
                state = await poll()
                if predicate(state):
                    return state
                await asyncio.sleep(0.5)

    async def developer(i, ready, release):
        receipt = {}
        # The three queue probes target one node each. Ordinary developers stay unpinned.
        target = list(claims.values())[i - count] if projection.git_cache and i >= count else None
        async with (
            lab.agents,
            lab.pool,
            lab.slots,
            local_inputs.localize(
                settings.executor, projection, attachments, receipt=receipt, node=target
            ) as volumes,
            pods.allocate(settings, 600, volumes) as box,
        ):
            info = box.info
            await pods.prepare(box, info, sha, pack, secrets.token_hex(32), projection, volumes)
            if projection.git_cache:
                assert target is None or info["node"] == target
                assert info["revision"] == receipt["local_inputs"]["revision"]
            else:
                assert info["node"] == receipt["local_inputs"]["node"]
            uid = info["uid"]
            live[uid] = (i, box)
            record(
                "ready", i=i, node=info["node"], uid=uid, pod=info["pod"], input=receipt["local_inputs"]
            )
            ready.set()
            await release.wait()
            del live[uid]
        record("released", i=i, uid=uid)

    async def verify():
        async with lab.agents, lab.slots:
            return await benchmark.run(
                settings, projection, projection.project.pod_check, folder / "verify"
            )

    def waiting(rows, role):
        return [
            r
            for r in rows.values()
            if r["role"] == role and r["reason"] == "Unschedulable" and not r["node"]
        ]

    # Only the test decides which developer finishes first. The Pod request
    # has already reached the scheduler and carries no node preference.
    async with asyncio.timeout(540), asyncio.TaskGroup() as group:
        ready, release = ([asyncio.Event() for _ in range(count + len(claims))] for _ in range(2))

        def launch(ids):
            for i in ids:
                group.create_task(developer(i, ready[i], release[i]))

        launch(range(count))
        await asyncio.gather(*(e.wait() for e in ready[:count]))
        original = await poll()
        assert set(original) == set(live) and len(original) == count
        assert Counter(r["node"] for r in original.values()) == Counter({n: 3 for n in claims.values()})
        assert all(
            r["phase"] == "Running" and r["role"] == "developer" and r["priority"] == 0
            for r in original.values()
        )
        record("saturated", count=count)
        launch(range(count, len(ready)))
        rows = await wait_for(lambda s: len(waiting(s, "developer")) == len(claims))
        older = {r["target"]: r["uid"] for r in waiting(rows, "developer")}
        assert set(older) == set(claims.values())
        record("developers_queued", uids=older)
        check = group.create_task(verify())
        rows = await wait_for(lambda s: bool(waiting(s, "review")))
        (order,) = waiting(rows, "review")
        assert order["priority_class"] == "kernel-lab-review"
        assert order["priority"] > 0 and order["policy"] == "Never"
        assert order["target"] is None and order["grace"] == 30
        check_uid = order["uid"]
        record("verification_queued", uid=check_uid)
        # Cross the previous 45 s and 60 s cutoffs before yielding any CPU.
        await asyncio.sleep(float(os.environ.get("KERNEL_LAB_HOLD_SECONDS", "70")))
        assert await poll() == rows
        assert set(original) == set(live)
        leaving = next(u for u, r in original.items() if r["node"] == node)
        record("release_one", uid=leaving, node=node)
        release[live[leaving][0]].set()
        rows = await wait_for(lambda s: any(s[uid]["node"] for uid in (check_uid, older[node])))
        # Drain the queued requests even when scheduling order is wrong.
        verification_first = rows[check_uid]["node"] == node
        if not verification_first:
            record("developer_first", node=node)
            await wait_for(lambda s: older[node] in live)
            release[live[older[node]][0]].set()
        else:
            record("verification_first", node=node)
        rows = await wait_for(lambda s: s.get(check_uid, {}).get("phase") == "Running")
        record("verification_running", uid=check_uid)
        remaining = set(original) - {leaving}
        assert all(original[u] == rows[u] for u in remaining)
        result = await check
        assert result["uid"] == check_uid and result["node"] == node and not result["timeout"]
        record("verification_finished", exit=result["exit"], pod=result["pod"])
        if verification_first:
            rows = await wait_for(lambda s: s[older[node]]["node"] == node)
            record("developer_scheduled", uid=older[node])
        else:
            rows = await poll()
        assert all(original[u] == rows[u] for u in remaining)
        assert await asyncio.gather(
            *(pods.run(live[u][1], "git rev-parse HEAD") for u in remaining)
        ) == [sha] * len(remaining)
        record("survived", uids=sorted(remaining))
        for event in release:
            event.set()
        await asyncio.gather(*(e.wait() for e in ready))
        assert verification_first, "Developer scheduled first"
    await wait_for(lambda s: not s)
    record("complete")


async def main():
    cfg = Path(os.environ["KERNEL_LAB_PODS"])
    settings = Settings.load(cfg)
    project = settings.source(os.environ["KERNEL_LAB_PROJECT"])
    settings.executor.image = project.inputs.image
    if suite := os.getenv("KERNEL_LAB_SUITE"):
        project.pod_check.command += "\n" + project.pod_check.suites[suite]
    sha = repo.revision(project.repo, sys.argv[1])
    root = cfg.parent
    base = root / "base"
    mounts = repo.prepare(project.repo, base, sha)
    repo.verify_inputs(base, mounts)
    pack = root / "base.pack"
    with closing(Projection(project, root, base, mounts)) as projection:
        if not projection.git_cache:
            repo.export_pack(base, sha, pack)
        await test(settings, projection, pack, sha, root)


if __name__ == "__main__":
    asyncio.run(main())
