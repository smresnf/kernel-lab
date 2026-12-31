"""One systemd user service per experiment. The web service owns no running sessions."""

import argparse
import asyncio
import fcntl
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

from . import local_inputs, workspaces
from .config import Launch, Settings, valid_id
from .delivery import Delivery
from .records import ACTIVE, finish_record, now, write
from .runtime import Catalog, Lab


def start_service(directory, unit, needs_pool):
    # The manager, not the submitting HTTP process, owns the entire cgroup.
    # Pin the Python installation. Never forward the web gateway environment.
    command = [sys.executable, "-P", "-m", "kernel_lab.runner"]
    cleanup = shlex.join([*command, "--finish"]).replace("%", "%%").replace("$", "$$")
    args = [
        "systemd-run",
        "--user",
        "--quiet",
        "--collect",
        "--unit=" + unit,
        "--property=Type=exec",
        "--property=UMask=0077",
        "--property=KillMode=mixed",
        "--property=ExecStopPost=" + cleanup,
        "--working-directory=" + str(directory),
        "--setenv=PYTHONPATH=" + str(Path(__file__).resolve().parents[1]),
    ]
    for name in ("PATH", "CODEX_HOME", "NO_PROXY", "no_proxy"):
        if name in os.environ:
            args.append("--setenv=" + name)
    if needs_pool and os.environ.get("KERNEL_LAB_POOL_UNIT"):
        tunnel = os.environ["KERNEL_LAB_POOL_UNIT"]
        args.extend(["--property=Wants=" + tunnel, "--property=After=" + tunnel])
    subprocess.run([*args, *command], check=True, capture_output=True)


class Controller(Catalog):
    """Submit once under the panel's data lock. Only the runner updates a submitted record."""

    def submit(self, spec, project, record, source, replay_sources, steps):
        directory = self.root / record["id"]
        unit = f"kernel-lab-run-{record['id']}.service"
        # The selected project is already frozen in project.json. Store only runtime
        # settings, never the other projects, user login files or gateway secrets.
        settings = self.settings.model_dump(
            mode="json", exclude={"access", "repositories", "projects", "default_inputs"}
        )
        write(
            directory / "runner.json",
            dict(settings=settings, steps=steps, sources=[a["id"] for a in replay_sources]),
        )
        record["runner"] = {"unit": unit}
        write(directory / "record.json", record)
        try:
            start_service(directory, unit, project.pod_development or project.use_pool)
        except (OSError, subprocess.CalledProcessError) as exc:
            record["error"] = "独立执行服务启动失败，请检查 systemd 用户服务"
            finish_record(record, "failed")
            write(directory / "record.json", record)
            raise RuntimeError(record["error"]) from exc

    def refresh(self):
        for key, item in self.records.items():
            if "runner" not in item or item["state"] not in ACTIVE:
                continue
            folder = self.root / key
            current = json.loads((folder / "record.json").read_bytes())
            if current["state"] in ACTIVE and (folder / "drain.request").exists():
                current.update(state="draining", drain=True)
            self.records[key] = current

    def drain(self, key):
        if self.records[key]["state"] in ACTIVE:
            (self.root / key / "drain.request").touch(mode=0o600)
            self.refresh()


class SharedLimit:
    """Anonymous permits shared by independent user services on the same server.

    File locks are released by the kernel on process death. K3s still chooses which
    Pods run and where. No persistent counts, queues or reconciliation process.
    """

    def __init__(self, root, name, count):
        self.paths = [root / f"{name}-{i}" for i in range(count)]
        self.held = []
        self.available = asyncio.Event()

    def try_acquire(self):
        for path in self.paths:
            stream = path.open("a")
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                stream.close()
                continue
            self.held.append(stream)
            return True
        return False

    def release(self):
        self.held.pop().close()
        self.available.set()

    async def __aenter__(self):
        while not self.try_acquire():
            # Local releases wake immediately. Other processes can also release
            # a permit (even on SIGKILL), which does not signal our event loop.
            self.available.clear()
            try:
                await asyncio.wait_for(self.available.wait(), 0.25)
            except TimeoutError:
                continue

    async def __aexit__(self, *_):
        self.release()


def inputs(directory, record):
    bundle = json.loads((directory / "runner.json").read_bytes())
    spec = Launch.model_validate(record["spec"])
    project = json.loads((directory / "project.json").read_bytes())
    settings = Settings.model_validate(dict(bundle["settings"], projects={spec.project: project}))
    return spec, settings, bundle


async def execute(directory, record):
    spec, settings, bundle = inputs(directory, record)
    lab = Lab(settings, directory.parent, worker=True)
    key = record["id"]
    local_inputs.RUN.set(key)
    gates = lab.root / ".capacity"
    gates.mkdir(exist_ok=True, mode=0o700)
    lab.agents = SharedLimit(gates, "agents", settings.max_agents)
    lab.slots = SharedLimit(gates, "slots", settings.max_slots)
    if settings.pool:
        lab.pool = SharedLimit(gates, "pool", settings.pool.capacity)
    lab.records[key] = record
    replay = record.get("replay")
    source = lab.root / replay["run"] if replay else directory
    original = {a["id"]: a for a in lab.records[source.name]["agents"]} if replay else {}
    rows = [original[k] for k in bundle["sources"]]
    steps = tuple(tuple(s) for s in bundle["steps"])
    try:
        lab.submit(spec, settings.projects[spec.project], record, source, rows, steps)
        await lab.active[key].task
    finally:
        await lab.storage.close()


async def finalize(directory, record):
    """ExecStopPost runs in this service even if its main process was killed."""
    if record["state"] in ACTIVE:
        if record.get("publication"):
            spec, settings, _ = inputs(directory, record)
            store = Delivery(directory.parent, spec.project, settings.projects[spec.project])
            if sha := store.published(record):
                record["integration"] = sha
        record.setdefault("error", "执行服务中断，未自动重跑")
        finish_record(record, "interrupted")
        write(directory / "record.json", record)
    if record["settings"]["pod_development"]:
        _, settings, _ = inputs(directory, record)
        await workspaces.release(settings.executor, directory / workspaces.MARKER)
        await local_inputs.reap_suspended(settings.executor, run=record["id"])


async def run(directory, *, finish=False):
    if not valid_id(directory.name):
        raise ValueError("无效实验目录")
    with (directory / ".runner.lock").open("a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        path = directory / "record.json"
        record = json.loads(path.read_bytes())
        runner = record["runner"]
        invocation = os.environ["INVOCATION_ID"]
        if record["id"] != directory.name or runner.get("invocation", invocation) != invocation:
            raise ValueError("执行服务与实验记录不匹配")
        if finish:
            await finalize(directory, record)
            return
        if record["state"] != "starting" or runner.get("invocation"):
            raise RuntimeError("该实验已经启动")
        runner.update(invocation=invocation, pid=os.getpid(), started=now())
        if minutes := record["spec"].get("minutes"):
            runner["deadline"] = runner["started"] + minutes * 60
        write(path, record)
        await execute(directory, record)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--finish", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    asyncio.run(run(Path.cwd(), finish=args.finish))


if __name__ == "__main__":
    main()
