"""Execute a single requested development turn and optionally submit its immutable revision."""

import asyncio
import json
import secrets

from . import (
    agent,
    context,
    continuation,
    delivery,
    feedback,
    pods,
    repo,
    samples,
    sessions,
    verification,
)
from .records import now


def prepare(
    run,
    lane,
    dev=None,
    *,
    goal=None,
    sources=(),
    direction="",
    covers=(),
    reviewers=None,
):
    index = int(lane[1:])
    attempt = feedback.last_attempt(feedback.rounds(run.data, run.lab.records), lane) + 1 if dev else 1
    row = run.new("dev", index, attempt=attempt)
    if goal:
        row.update(goal=goal, sources=list(sources))
    if covers:
        row["covers"] = list(covers)
    if direction:
        row["direction"] = direction
    if reviewers is not None:
        row["reviewers"] = reviewers
    return row


async def submit(run, row, dev=None, review=None, *, previous=None, redesign=None):
    run.history[row["lane"]] = []
    try:
        continuation.prepare_development(run, row, dev, review, previous, redesign=redesign)
    except (KeyError, OSError, RuntimeError, ValueError) as exc:
        row.update(state="failed", error=run.error(exc), ended=now())
        run.save()
        return row, None
    if redesign and redesign[0] is run.data:
        prior = redesign[1]
        await run.workspaces.park(prior["lane"], prior["candidate"]["sha"])
    await run.run_one(row)
    if row["state"] != "completed" or not row.get("candidate"):
        if row["state"] == "failed" or row.get("redispatchable"):
            await run.workspaces.park(row["lane"])
        else:
            # An empty or interrupted turn has no review to start the idle timer.
            run.workspaces.standby(row["lane"], row["base"])
        return row, None
    reviewers = row.get("reviewers")
    if reviewers == 0:
        run.workspaces.standby(row["lane"], row["candidate"]["sha"])
    if run.draining or not run.spec.reviewers or reviewers == 0:
        return row, None
    check = run.new("review", int(row["lane"][1:]), row["id"], row["attempt"], reviewers=reviewers)
    await run.run_one(check)
    return row, check


async def develop(run, row):
    if row.get("continued_task"):
        await asyncio.to_thread(continuation.prepare_port, run, row)
    if run.project.pod_development:
        async with run.lab.pool, run.slots, run.lab.slots:
            if not run.draining:
                await develop_in_pod(run, row)
    else:
        await develop_locally(run, row)
    if row.get("candidate") and row.get("port", {}).get("conflicts"):
        candidate = row.pop("candidate")
        await asyncio.to_thread(
            delivery.check_resolution, run.directory / row["id"] / "work", row["base"]
        )
        row["candidate"] = candidate
    if row.get("candidate") and row["base"] != run.data["base"]:
        path = run.directory / row["id"]
        (path / "change.patch").rename(path / "step.patch")
        row["candidate"] = await asyncio.to_thread(
            repo.describe,
            path / "work",
            run.data["base"],
            row["candidate"]["sha"],
            path / "change.patch",
        )
    work = run.directory / row["id"] / "work"
    if work.is_dir() and not run.draining:
        sha = (row.get("candidate") or {}).get("sha", row["base"])
        row["compacted"] = await asyncio.to_thread(repo.compact, work, sha, run.base)


async def develop_locally(run, row):
    directory = run.directory / row["id"]
    work = directory / "work"
    await asyncio.to_thread(repo.branch, run.parents[row["id"]], work)
    if run.draining:
        return
    if row.get("port", {}).get("conflicts"):
        await asyncio.to_thread(delivery.apply_preview, work, directory / "carry")
    row["answer"] = await sessions.local(run, row, work)
    if run.draining and not row["commands"]:
        return
    if not row.get("thread") or not row["commands"]:
        raise RuntimeError("会话没有使用受控工作区")
    row["candidate"] = await asyncio.to_thread(
        repo.freeze,
        work,
        row["base"],
        directory / "change.patch",
        "Kernel Lab · " + run.spec.goal.splitlines()[0][:100],
    )


async def develop_in_pod(run, row):
    settings = run.lab.settings
    directory = run.directory / row["id"]
    history = run.history[row["lane"]]
    parent = run.parents[row["id"]]
    delta = None
    if row["base"] != run.data["base"]:
        delta = await asyncio.to_thread(repo.delta, parent, run.data["base"], row["base"])
    event = sessions.pod_events(run, row, directory)
    inputs = run.project.inputs
    settings = settings.development_settings(run.project)
    async with run.workspaces.developer(run, row, parent, settings) as (box, volumes, workspace, token):
        token = token or secrets.token_hex(32)
        info = row["executor"] = box.info
        if run.projection and run.projection.git_cache:
            row["local_inputs"]["node"] = info["node"]
        info["created"] = now()
        run.save()
        await pods.prepare(
            box,
            info,
            row["base"],
            run.directory / "base.pack",
            token,
            run.projection,
            volumes,
            baseline=run.data["base"],
            delta=delta,
            project=run.project,
        )
        if info.get("container"):
            # Preserve the private draft if the connection drops before submit.
            # Only collect() can replace it with a candidate tree.
            workspace.result = dict(
                pod=info["pod"],
                node=info["node"],
                tree=info["tree"],
                draft=row["base"],
                claim=workspace.claim,
            )
        if run.draining:
            return
        async with pods.tunnel(settings.executor, info["pod"]) as (url, forward):
            resume = row.get("resume")
            if row.get("recovered_from"):
                # Pre-persistence sessions have no rollout. Re-establish context honestly,
                # verify the pinned checkout, then deliver the rejection as a new turn.
                recovery = agent.recover(run.project, run.spec, row)
                (directory / "recovery.txt").write_text(recovery)
                report = await pods.watch_forward(
                    forward,
                    run.server.develop(row["id"], url, token, run.choice(row), recovery, event),
                )
                resume = row["thread"]
                row["recovery"] = dict(turn=row["turn"], answer=report, ended=now())
                await pods.run(
                    box,
                    f"""set -eu
test "$(git rev-parse HEAD)" = {row["base"]}
test -z "$(git status --porcelain)" """,
                )
                if run.draining:
                    return
            attachments = continuation.attachments(run, row, history)
            if row.get("samples"):
                attachments["prior-samples.json"] = samples.encode(row["samples"])
            if attachments:
                info["attachment_sha256"] = await pods.install_attachments(box, attachments)
            if "merge-preview.patch" in attachments:
                await pods.run(box, "git apply --binary --whitespace=nowarn /out/merge-preview.patch")
            instruction = agent.pod_prompt(run.project, run.spec, row) + feedback.message(
                history, resumed=bool(row.get("resume")), redesign=bool(row.get("redesigned_from"))
            )
            instruction += sessions.time_hint(run)
            await asyncio.to_thread(context.capture, run, row, directory, instruction, parent)
            previous = len(row["commands"])
            row["answer"] = await pods.watch_forward(
                forward,
                run.server.develop(
                    row["id"],
                    url,
                    token,
                    run.choice(row),
                    instruction,
                    event,
                    resume=resume,
                    existing=bool(row.get("recovery")),
                ),
            )
            row["turn_ended"] = now()
        if not any(c.get("exit") == 0 for c in row["commands"][previous:]):
            raise RuntimeError("远程会话未产生成功的命令回执")
        if mounts := run.project.mount_manifest():
            chosen = await verification.execute(
                settings.executor,
                pods.target(info),
                samples.command(mounts),
                120,
                binary_limit=samples.LIMIT,
            )
            if manifest := samples.combine(row.get("samples", []), json.loads(chosen)):
                row["samples"] = manifest
        patch, tree = await pods.collect(
            box,
            info,
            row["base"],
            inputs,
            independent_check=bool(run.spec.reviewers and run.project.pod_check),
        )
        if workspace:
            workspace.result = dict(pod=info["pod"], tree=tree, node=info["node"])
    info["released"] = now()
    row["candidate"] = await asyncio.to_thread(
        repo.import_patch,
        parent,
        row["base"],
        directory,
        patch,
        tree,
        "Kernel Lab · " + run.spec.goal.splitlines()[0][:100],
        (info["commit"], info.pop("commit_object")) if info.get("commit") else None,
        run.mounts,
    )
