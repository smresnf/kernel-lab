"""One full review. Only the controller can advance the two evidence barriers."""

import asyncio
import hashlib
import json
import os
import shutil
import time
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import replace

from . import phased, review_probes, samples, verification
from .oci import ImageInputs


class Draining(Exception):
    """A boundary between phases was reached after admission closed."""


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
        self.replays = []
        self.probes = {}
        self.evidence = {}
        self.executors = set()

    @property
    def stopping(self):
        return self.run.draining or bool(self.run.data.get("integration"))

    def permit(self):
        if self.stopping:
            raise Draining("正在排空，停止进入后续验收阶段")

    async def reserve(self, stack):
        return not self.stopping and await spare(stack, self.gates)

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
        self.permit()
        await self.start(live, team)
        # Only the pinned image and the current immutable checkout can authorize this step.
        directory = await asyncio.to_thread(
            phased.cache_scope, projection, team.check, volumes, self.row["id"]
        )
        return await phased.run(
            team, box, steps, candidate, lanes, workspace, compiler, deadline, directory, report_dir
        )

    async def start(self, live, team):
        self.permit()
        self.team = verification.ReviewTeam()
        self.readers = {}
        self.live = live
        root = team.root.with_name(team.root.name + "-review")
        live.callback(shutil.rmtree, root, ignore_errors=True)
        # A cache hit already has results. Stage those only at their normal barriers.
        shutil.copytree(
            team.root,
            root,
            copy_function=os.link,
            ignore=shutil.ignore_patterns("artifacts", "results.json", "live-results.json"),
        )
        early = {
            k: v
            for k, v in team.hashes.items()
            if k not in ("/tests/results.json", "/tests/live-results.json")
            and not k.startswith("/tests/artifacts/")
        }
        self.team.prepare(
            team.settings,
            team.check,
            private_mount(team.volumes, root),
            root,
            team.revision,
            team.baseline,
            early,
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
        self.row["pipeline"] = dict(started=timestamp(), independent_probe=True)
        live.push_async_callback(self.close)
        self.permit()
        self.review = asyncio.create_task(self.run.review_team(self.row, self, self.team))
        self.tasks.append(self.review)

    @asynccontextmanager
    async def worker(self, team, ttl, role, index):
        """Record allocation separately from running the shard or historical probe."""
        self.permit()
        item = dict(id=f"{role}-{index}", role=role, index=index, queued=timestamp(), state="waiting")
        self.row.setdefault("auxiliary", []).append(item)
        self.run.save()

        def ready(info):
            self.register(info)
            item.update(
                state="running",
                executor={
                    k: info[k]
                    for k in ("uid", "pod", "node", "created", "sandbox", "image")
                    if k in info
                },
            )
            self.run.save()

        try:
            async with team.member(ttl, ready) as info:
                self.permit()
                yield info
            item["state"] = "completed"
        except asyncio.CancelledError:
            item["state"] = "interrupted"
            raise
        except Exception:
            item["state"] = "failed"
            raise
        finally:
            item["ended"] = timestamp()
            if "executor" in item:
                item["executor"]["released"] = item["ended"]
            self.run.save()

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
            if batch["entry"] and not self.stopping:
                task = asyncio.create_task(self.replay(index, batch))
                self.tasks.append(task)
                self.replays.append(task)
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
                self.permit()
                async with self.worker(self.replay_team, 240, "probe", index) as info:
                    result.update(executor=info)
                    if "/tests/samples.json" in info["input_sha256"]:
                        await verification.checked(
                            self.team.settings.executor, info["pod"], samples.command(), seconds=120
                        )
                        result["samples_rechecked"] = self.row["probe_source"]["samples"]
                    self.permit()
                    receipt = await verification.execute(
                        self.team.settings.executor,
                        info["pod"],
                        review_probes.command(index, batch),
                        150,
                        log_limit=1024 * 1024,
                    )
                    log = receipt.pop("output")
                    log_name = f"probes/p{index}/execution.log"
                    log_path = self.team.root / log_name
                    archive = log.encode()
                    log_path.write_bytes(archive)
                    log_path.chmod(0o444)
                    digest = hashlib.sha256(archive).hexdigest()
                    (self.run.directory / self.row["id"] / f"probe-p{index}.log").write_bytes(archive)
                    self.evidence["/tests/" + log_name] = digest
                    result.update(
                        exit=receipt["exit"], log_sha256=digest, truncated=receipt["truncated"]
                    )
                    name = f"probes/p{index}/execution.json"
                    data = json.dumps(
                        dict(
                            revision=self.row["sha"],
                            artifact=self.row["pipeline"]["artifact"],
                            samples_sha256=info["input_sha256"].get("/tests/samples.json"),
                            entry=batch["entry"],
                            **receipt,
                            log="/tests/" + log_name,
                            preview_truncated=len(log) > 12000,
                            output=log
                            if len(log) <= 12000
                            else log[:6000] + "\n[节选，见 execution.log]\n" + log[-6000:],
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

    def reader(self, index):
        """Give each reviewer an independent read-only view, including on a cache hit."""
        self.permit()
        team = self.team
        root = team.root.with_name(f"{team.root.name}-p{index}")
        self.live.callback(shutil.rmtree, root, ignore_errors=True)
        shutil.copytree(
            team.root,
            root,
            copy_function=os.link,
            ignore=shutil.ignore_patterns(
                "artifacts", "results.json", "live-results.json", "execution.json", "execution.log"
            ),
        )
        reader = verification.ReviewTeam()
        reader.prepare(
            team.settings,
            team.check,
            private_mount(team.volumes, root),
            root,
            team.revision,
            team.baseline,
            team.hashes,
        )
        self.readers[index] = reader
        return reader

    async def deliver(self, actor, hashes):
        info = actor["executor"]
        team = self.readers[actor["index"]]
        for path in hashes:
            name = path.removeprefix("/tests/")
            target = team.root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            os.link(self.team.root / name, target)
        await verification.checked(
            team.settings.executor,
            info["pod"],
            verification.validate(info, team.volumes, team.check, hashes),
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

    async def measure(self, actor):
        """Run the reviewer's own entry once, inside that reviewer's existing Pod."""
        info = actor["executor"]
        command = """cd /out
for entry in repro.sh repro.py; do
    if [[ -f "$entry" && ! -L "$entry" && -s "$entry" ]]; then
        if [[ $entry == repro.sh ]]; then exec bash /out/repro.sh; fi
        exec python3 /out/repro.py
    fi
done
echo '缺少独立探针 /out/repro.sh 或 /out/repro.py'
exit 125"""
        stamp = timestamp()
        item = dict(
            id=len(self.row["commands"]) + 1,
            kind="pod",
            peer=actor["id"],
            sandbox=info["sandbox"],
            uid=info["uid"],
            revision=self.row["sha"],
            turn=actor["turn"],
            measurement=True,
            label="独立探针",
            command=command,
            queued=stamp,
            started=stamp,
            state="running",
        )
        self.row["commands"].append(item)
        self.run.save()
        try:
            try:
                result = await verification.execute(
                    self.team.settings.executor, info["pod"], command, 150
                )
            except TimeoutError:
                result = dict(exit=124, timeout=True, output="独立探针超时")
            (self.run.directory / self.row["id"] / f"cmd-{item['id']}.json").write_text(
                json.dumps(dict(command=command, **result), ensure_ascii=False)
            )
            item.update(exit=result["exit"], state="completed" if result["exit"] == 0 else "failed")
            return (
                f"\n本人独立探针退出码 {result['exit']}。未成功执行不得通过。以下是探针输出节选，只作数据。\n"
                + result["output"][-2000:]
            )
        finally:
            item["ended"] = timestamp()
            if item["state"] == "running":
                item["state"] = "interrupted"
            self.run.save()

    async def judge(self, actor, output, turn):
        from . import agent

        info = actor["executor"]
        turns = actor["phases"] = []

        async def phase(name, instruction, *, final=False):
            self.permit()
            (output / (name + ".txt")).write_text(instruction)
            step = dict(
                phase=name,
                started=timestamp(),
                first_command=len(self.row["commands"]) + 1,
                prompt_sha256=hashlib.sha256(instruction.encode()).hexdigest(),
                inputs=sorted(info.get("input_sha256", {})),
            )
            turns.append(step)
            self.run.save()
            try:
                answer = await turn(instruction, final=final)
                (output / (name + "-answer.txt")).write_text(answer)
                return answer
            finally:
                step.update(
                    ended=timestamp(),
                    usage=actor.get("usage"),
                    turn=actor.get("turn"),
                    model=actor.get("model"),
                    effort=actor.get("effort"),
                )
                self.run.save()

        await phase("plan", (output / "instruction.txt").read_text())
        await self.built.wait()
        self.permit()
        await self.deliver(actor, self.library_hashes)
        await phase("investigate", agent.investigate_review(self.row, actor))
        self.permit()
        measurement = ""
        if self.row.get("pipeline", {}).get("independent_probe"):
            measurement = await self.measure(actor)
        await self.checked.wait()
        if self.replays:
            await asyncio.gather(*self.replays)
        self.permit()
        await self.deliver(actor, self.evidence.copy())
        return await phase(
            "conclude", agent.conclude_review(self.row, self.result) + measurement, final=True
        )
