"""One full review. Only the controller can advance the two evidence barriers."""

import asyncio
import hashlib
import json
import os
import shutil
import time
from contextlib import AsyncExitStack
from dataclasses import replace

from . import phased, review_probes, samples, verification
from .oci import ImageInputs


def timestamp():
    return round(time.time(), 3)


def private_mount(volumes, folder):
    """Keep previous probes and their output off the controlled builder and test Pods."""

    def swap(v):
        if v["mountPath"] != "/tests":
            return v
        return dict(v, subPath=v["subPath"].rsplit("/", 1)[0] + "/" + folder.name)

    if isinstance(volumes, ImageInputs):
        return replace(volumes, shared=[swap(v) for v in volumes.shared])
    return [swap(v) for v in volumes]


def probe_team(team, live, source):
    """Use the prior sample selection in replay Pods only. Never replace the judge's inputs."""
    root = team.root.with_name(team.root.name + "-probes")
    live.callback(shutil.rmtree, root, ignore_errors=True)
    shutil.copytree(team.root, root, copy_function=os.link)
    hashes = team.hashes.copy()
    manifest = root / "samples.json"
    manifest.unlink(missing_ok=True)
    hashes.pop("/tests/samples.json", None)
    if digest := source.get("samples_sha256"):
        os.link(root / "probes/samples.json", manifest)
        hashes["/tests/samples.json"] = digest
    replay = verification.ReviewTeam()
    replay.prepare(
        team.settings,
        team.check,
        private_mount(team.volumes, root),
        root,
        team.revision,
        team.baseline,
        hashes,
    )
    return replay


async def spare(stack, gates):
    # Extra workers must never wait for a permit held by their own builder or reviewers.
    async with AsyncExitStack() as attempt:
        for gate in gates:
            if gate.locked():
                return False
            await attempt.enter_async_context(gate)
        await stack.enter_async_context(attempt.pop_all())
        return True


class Flow:
    def __init__(self, run, row):
        self.run, self.row = run, row
        self.gates = (run.slots, run.lab.slots)
        self.built = asyncio.Event()
        self.checked = asyncio.Event()
        self.tasks = []
        self.probes = {}
        self.evidence = {}
        self.executors = set()

    async def reserve(self, stack):
        return await spare(stack, self.gates)

    async def controlled(
        self,
        team,
        live,
        projection,
        volumes,
        box,
        steps,
        candidate,
        lanes,
        workspace,
        compiler,
        deadline,
        report_dir,
    ):
        await self.start(live, team)
        # Only the pinned image and the current immutable checkout can authorize this step.
        directory = await asyncio.to_thread(
            phased.cache_scope, projection, team.check, volumes, self.row["id"]
        )
        return await phased.run(
            team, box, steps, candidate, lanes, workspace, compiler, deadline, directory, report_dir
        )

    async def start(self, live, team):
        self.team = verification.ReviewTeam()
        root = team.root.with_name(team.root.name + "-review")
        live.callback(shutil.rmtree, root, ignore_errors=True)
        shutil.copytree(team.root, root, copy_function=os.link)
        self.team.prepare(
            team.settings,
            team.check,
            private_mount(team.volumes, root),
            root,
            team.revision,
            team.baseline,
            team.hashes,
        )
        try:
            self.probes = await asyncio.to_thread(review_probes.stage, self.run, self.row, root)
        except (ValueError, OSError, RuntimeError) as exc:
            self.row["probe_warning"] = self.run.error(exc)
        if self.probes:
            self.team.hashes["/tests/probes/index.json"] = hashlib.sha256(
                (root / "probes/index.json").read_bytes()
            ).hexdigest()
            self.replay_team = probe_team(self.team, live, self.row["probe_source"])
        self.row["pipeline"] = dict(started=timestamp())
        live.push_async_callback(self.close)
        self.review = asyncio.create_task(self.run.review_team(self.row, self, self.team))
        self.tasks.append(self.review)

    def register(self, info):
        self.run.check_pod(info)
        if info["uid"] in self.executors:
            raise RuntimeError("验收执行器必须独占 Pod")
        self.executors.add(info["uid"])

    def link(self, name, digest):
        target = self.team.root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        os.link(self.source / name, target)
        return {"/tests/" + name: digest}

    def library(self, source, artifact):
        self.source = source
        self.library_hashes = self.link("artifacts/" + artifact["path"], artifact["sha256"])
        if self.probes:
            target = self.replay_team.root / "artifacts" / artifact["path"]
            target.parent.mkdir(parents=True, exist_ok=True)
            os.link(source / "artifacts" / artifact["path"], target)
            self.replay_team.hashes.update(self.library_hashes)
        self.row["pipeline"].update(built=timestamp(), artifact=artifact)
        self.built.set()
        for index, batch in self.probes.items():
            if batch["entry"]:
                self.tasks.append(asyncio.create_task(self.replay(index, batch)))
        self.run.save()

    async def replay(self, index, batch):
        """Diagnostic only. Never execute historical text on the controller or in a judge's Pod."""
        result = dict(index=index, entry=batch["entry"], started=timestamp())
        self.row.setdefault("probe_replays", []).append(result)
        try:
            async with AsyncExitStack() as stack:
                if not await self.reserve(stack):
                    result.update(skipped="没有空闲执行位")
                    return
                async with self.replay_team.member(240, self.register) as info:
                    result.update(executor=info)
                    if "/tests/samples.json" in info["input_sha256"]:
                        await verification.checked(
                            self.team.settings.executor, info["pod"], samples.command(), seconds=120
                        )
                        result["samples_rechecked"] = self.row["probe_source"]["samples"]
                    receipt = await verification.execute(
                        self.team.settings.executor,
                        info["pod"],
                        review_probes.command(index, batch),
                        150,
                    )
                    result.update(exit=receipt["exit"])
                    name = f"probes/p{index}/execution.json"
                    data = json.dumps(
                        dict(
                            revision=self.row["sha"],
                            artifact=self.row["pipeline"]["artifact"],
                            samples_sha256=info["input_sha256"].get("/tests/samples.json"),
                            entry=batch["entry"],
                            exit=receipt["exit"],
                            output=receipt["output"][-12000:],
                        ),
                        ensure_ascii=False,
                    ).encode()
                    path = self.team.root / name
                    path.write_bytes(data)
                    path.chmod(0o444)
                    digest = hashlib.sha256(data).hexdigest()
                    result.update(sha256=digest)
                    (self.run.directory / self.row["id"] / f"probe-p{index}.json").write_bytes(data)
                    self.evidence["/tests/" + name] = digest
        except Exception as exc:
            result.update(error=self.run.error(exc) or type(exc).__name__)
        finally:
            result.update(ended=timestamp())
            self.run.save()

    async def deliver(self, info, hashes):
        executor = self.team.settings.executor
        await verification.checked(
            executor,
            info["pod"],
            verification.validate(info, self.team.volumes, self.team.check, hashes),
            seconds=120,
        )
        info["input_sha256"].update(hashes)

    async def finish(self, result, team):
        if team.hashes.get("/tests/results.json") != result["results_sha256"]:
            raise ValueError("整体验收回执不完整")
        for path in ("results.json", "live-results.json"):
            if digest := team.hashes.get("/tests/" + path):
                self.evidence.update(self.link(path, digest))
        self.result = result
        self.row["pipeline"]["checked"] = timestamp()
        self.checked.set()
        return await self.review

    async def close(self):
        for task in self.tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        if not self.checked.is_set():
            self.row["pipeline"].update(aborted=timestamp(), discarded_usage=self.row.get("usage", {}))

    async def judge(self, actor, output, turn):
        from . import agent

        info = actor["executor"]
        turns = actor["phases"] = []

        async def phase(name, instruction, *, final=False):
            (output / (name + ".txt")).write_text(instruction)
            step = dict(phase=name, started=timestamp(), first_command=len(self.row["commands"]) + 1)
            turns.append(step)
            answer = await turn(instruction, final=final)
            step.update(ended=timestamp(), usage=actor.get("usage"), turn=actor["turn"])
            (output / (name + "-answer.txt")).write_text(answer)
            self.run.save()
            return answer

        await phase("plan", (output / "instruction.txt").read_text())
        await self.built.wait()
        await self.deliver(info, self.library_hashes)
        await phase("investigate", agent.investigate_review(self.row, actor))
        await self.checked.wait()
        await self.deliver(info, self.evidence.copy())
        return await phase("conclude", agent.conclude_review(self.row, self.result), final=True)
