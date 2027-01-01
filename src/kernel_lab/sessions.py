"""Collect Codex Pod events and expose the local agent's limited work tools."""

import asyncio
from pathlib import Path

from . import agent, context, continuation, feedback, sandbox
from .records import PENDING, now, write


def payload_files(root, names):
    if len(names) > 64:
        raise ValueError("源文件超过 64 个")
    out = {}
    remaining = 8 * 1024**2
    for name in names:
        path = root / name
        if (
            not name
            or name.startswith("/")
            or ".git" in Path(name).parts
            or ".." in Path(name).parts
            or str(Path(name)) != name
            or path.resolve() != path
            or not path.is_file()
        ):
            raise ValueError("只能选择工作区普通文件")
        if path.stat().st_size > remaining:
            raise ValueError("源文件超过 8 MiB")
        data = path.read_bytes()
        out[name] = data
        remaining -= len(data)
    return out


def time_hint(run):
    seconds = run.remaining_seconds
    if seconds is None:
        return ""
    return f"\n整轮还剩约 {seconds} 秒，所有任务共享这段时间。"


def pod_events(run, row, directory, member=None):
    active = {}
    actor = member or row

    def event(key, value):
        if key in ("item/started", "item/completed"):
            item = value
            command = item["command"]
            if item["id"] not in active:
                meta = dict(
                    id=len(row["commands"]) + 1,
                    kind="pod",
                    command=command[:340],
                    queued=now(),
                    started=now(),
                    state="running",
                    sandbox=actor["executor"]["sandbox"],
                )
                if "container" in actor["executor"]:
                    meta.update(
                        {k: actor["executor"][k] for k in ("container", "container_id", "execution")}
                    )
                if member:
                    meta["peer"] = member["id"]
                active[item["id"]] = meta
                row["commands"].append(meta)
            if key == "item/completed":
                meta = active.pop(item["id"])
                code = item.get("exitCode")
                meta.update(ended=now(), exit=code, state="completed" if code == 0 else "failed")
                output = (item.get("aggregatedOutput") or "")[-sandbox.MAX_OUTPUT :]
                write(
                    directory / f"cmd-{meta['id']}.json",
                    dict(command=command, output=output, exit=code),
                )
        else:
            if key == "usage":
                actor["total_usage"] = value
                value = {k: max(0, n - actor.get("prior_usage", {}).get(k, 0)) for k, n in value.items()}
            actor[key] = value
            if member and key == "usage":
                row["usage"] = {
                    k: sum(p.get("usage", {}).get(k, 0) for p in row["peers"]) for k in value
                }
            if key == "thread":
                actor.setdefault("thread_started", now())
            if key == "turn":
                actor["turn_started"] = now()
        run.save()

    return event


async def local(run, row, work, sha=None):
    others = [
        a["name"]
        for a in run.data["agents"]
        if a["role"] == "dev" and a["lane"] != row["lane"] and a["state"] in PENDING
    ]
    instruction = agent.prompt(
        run.project, run.spec, row, "同轮开发者有 " + "、".join(others) if others else "", sha
    )
    directory = run.directory / row["id"]
    history = run.history[row["lane"]]
    if row.get("recovered_from"):
        instruction += (
            "\n旧版临时会话已关闭，以下是原任务的开发报告供参考。\n" + row["previous_report"][:6000]
        )
    if history:
        instruction += feedback.message(
            history,
            review=bool(sha),
            resumed=bool(row.get("resume")),
            redesign=bool(row.get("redesigned_from")),
        )
    instruction += time_hint(run)
    if history or row.get("sources") or row.get("port", {}).get("conflicts"):
        out = directory / "out"
        out.mkdir(exist_ok=True)
        files = continuation.attachments(run, row, history)
        for name, data in files.items():
            (out / name).write_bytes(data)
        row["attachment_sha256"] = {name: context.sha(data) for name, data in files.items()}
    await asyncio.to_thread(context.capture, run, row, directory, instruction, work)

    def event(key, val):
        row[key] = val
        if key == "thread":
            row["thread_started"] = now()
        run.save()

    async def handle(data):
        if data.get("kind") == "focus" and row["role"] == "dev":
            if data.get("note"):
                event("focus", str(data["note"])[:240])
            return {
                "developers": [
                    {k: a.get(k) for k in ("name", "state", "focus")}
                    for a in run.data["agents"]
                    if a["role"] == "dev"
                ]
            }
        if run.draining:
            return {"error": "本轮正在排空，不再启动作业。请立即总结当前成果。"}
        secs = max(1, min(int(data.get("seconds", 120)), run.lab.settings.max_command_seconds))
        if data.get("kind") == "bash":
            return await run.command(row, work, data["command"], secs, "bash")
        if data.get("kind") != "parallel" or not 1 <= len(data["commands"]) <= 16:
            return {"error": "需要 1 到 16 条并行命令"}
        pool = data.get("pool", False)
        if pool and not run.project.use_pool:
            return {"error": "该项目未授权 OpenSandbox"}
        files = payload_files(work, data.get("files", [])) if pool else None
        tasks = [
            run.command(row, work, c, secs, "pool" if pool else "parallel", files=files)
            for c in data["commands"]
        ]
        return {"results": await asyncio.gather(*tasks)}

    resume = row.get("resume")
    answer = await run.lab.execute(
        run.local_settings(row),
        directory,
        instruction,
        bool(sha),
        handle,
        event,
        **({"resume": resume} if resume else {}),
    )
    if resume:
        if row.get("thread") != resume:
            raise RuntimeError("本地开发没有恢复原线程")
        row["resumed_thread"] = resume
    return answer
