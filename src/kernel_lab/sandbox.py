"""A command gets its own namespaces/cgroup or an ephemeral OpenSandbox. No host fallback."""

import asyncio
import os
import shutil
import signal
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

from .config import Settings

MAX_OUTPUT = 32768


async def terminate(proc):
    if proc.returncode is not None:
        return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            return
        try:
            await asyncio.wait_for(proc.wait(), 2)
            return
        except TimeoutError:
            pass


async def capture(stream, limit=MAX_OUTPUT):
    chunks, size = bytearray(), 0
    while block := await stream.read(16384):
        chunks.extend(block)
        size += len(block)
        if len(chunks) > limit:
            del chunks[: len(chunks) - limit]
    return ("[输出仅保留末尾]\n" if size > limit else "") + chunks.decode(errors="replace")


async def capture_log(stream, limit):
    """Bound memory while retaining the initial context, the last diagnostics and exact size."""
    head, tail, total = bytearray(), bytearray(), 0
    while block := await stream.read(65536):
        total += len(block)
        take = min(len(block), limit // 2 - len(head))
        head.extend(block[:take])
        tail.extend(block[take:])
        del tail[: max(0, len(head) + len(tail) - limit)]
    marker = f"\n[中间省略 {total - limit} 字节]\n".encode() if total > limit else b""
    return (head + marker + tail).decode(errors="replace"), total


@dataclass
class Work:
    source: Path
    out: Path
    mounts: dict[str, str]
    refs: dict[str, Path]
    base: Path | None = None
    readonly: bool = False


def local_command(settings, work, command, seconds):
    work.out.mkdir(parents=True, exist_ok=True)
    args = [
        "systemd-run",
        "--user",
        "--scope",
        "--quiet",
        "-p",
        f"CPUQuota={settings.cpu * 100}%",
        "-p",
        f"MemoryMax={settings.memory_mb}M",
        "-p",
        "TasksMax=256",
        "--",
        "timeout",
        "-k",
        "2s",
        f"{seconds}s",
        "bwrap",
        "--die-with-parent",
        "--unshare-all",
        "--new-session",
        "--cap-drop",
        "ALL",
        "--clearenv",
        "--ro-bind",
        "/usr",
        "/usr",
        "--dev",
        "/dev",
        "--proc",
        "/proc",
        "--tmpfs",
        "/tmp",
        "--dir",
        "/tmp/home",
        "--setenv",
        "PATH",
        "/tools:/usr/local/bin:/usr/bin:/bin",
        "--setenv",
        "HOME",
        "/tmp/home",
        "--setenv",
        "LC_ALL",
        "C.UTF-8",
        "--setenv",
        "WORK_OUTPUT",
        "/out",
        "--setenv",
        "GIT_OPTIONAL_LOCKS",
        "0",
        "--setenv",
        "GIT_CONFIG_NOSYSTEM",
        "1",
        "--bind",
        str(work.out),
        "/out",
    ]
    for name in ("bin", "sbin", "lib", "lib64"):
        if Path("/", name).is_symlink():
            args.extend(["--symlink", os.readlink("/" + name), "/" + name])
    for path in (
        "/etc/alternatives",
        "/etc/ld.so.cache",
        "/etc/ld.so.conf",
        "/etc/ld.so.conf.d",
        "/etc/localtime",
    ):
        if Path(path).exists():
            args.extend(["--ro-bind", path, path])
    if rg := shutil.which("rg"):
        args.extend(["--ro-bind", rg, "/tools/rg"])
    for name, path in work.refs.items():
        args.extend(["--ro-bind", str(path), name if name.startswith("/") else "/refs/" + name])
    for root, target in [(work.source, "/work"), (work.base, "/base")]:
        if root is None:
            continue
        args.extend(["--ro-bind" if work.readonly or target == "/base" else "--bind", str(root), target])
        if not work.readonly and target == "/work":
            args.extend(["--ro-bind", str(root / ".git"), target + "/.git"])
        for rel, src in sorted(work.mounts.items(), key=lambda pair: pair[0].count("/")):
            args.extend(["--ro-bind", src, target + "/" + rel])
    return [*args, "--chdir", "/work", "--", "/bin/bash", "--noprofile", "--norc", "-c", command]


async def local(settings: Settings, work: Work, command: str, seconds: int):
    args = local_command(settings, work, command, seconds)
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        start_new_session=True,
    )
    log = asyncio.create_task(capture(proc.stdout))
    try:
        async with asyncio.timeout(seconds + 8):
            code = await proc.wait()
            output = await log
        return {"exit": code, "output": output, "timeout": code == 124}
    finally:
        await terminate(proc)
        if not log.done():
            log.cancel()


async def remote(pool, command: str, seconds: int, on_start, files=None):
    """No host paths or implicit uploads. Only explicit, small inputs go to the private cluster."""
    from opensandbox import Sandbox
    from opensandbox.config import ConnectionConfig
    from opensandbox.models.execd import RunCommandOpts
    from opensandbox.models.sandboxes import NetworkPolicy

    config = ConnectionConfig(
        domain=pool.domain,
        api_key=pool.key_file.read_text().strip(),
        use_server_proxy=True,
        disable_metrics=True,
        request_timeout=timedelta(seconds=seconds + 30),
        protocol="http",
    )
    sandbox = await Sandbox.create(
        pool.image,
        extensions={"poolRef": pool.name} if pool.name else None,
        resource=None if pool.name else {"cpu": "2", "memory": "2Gi"},
        network_policy=None if pool.name else NetworkPolicy(defaultAction="deny", egress=[]),
        timeout=timedelta(seconds=seconds + 90),
        ready_timeout=timedelta(seconds=40),
        metadata={"client": "kernel-lab"},
        connection_config=config,
    )
    try:
        on_start(str(sandbox.id))
        for name, content in (files or {}).items():
            # execd parses the SDK integer as an octal digit string ("600", not "384").
            await sandbox.files.write_file("/tmp/" + name, content, mode=600)
        result = await sandbox.commands.run(
            command, opts=RunCommandOpts(working_directory="/tmp", timeout=timedelta(seconds=seconds))
        )
        output = "".join(x.text for x in [*result.logs.stdout, *result.logs.stderr])
        if result.error:
            output += "\n" + str(result.error)
        if result.exit_code is None:
            raise RuntimeError("OpenSandbox 未返回退出码 " + output[-500:])
        return {"exit": result.exit_code, "output": output[-MAX_OUTPUT:], "timeout": False}
    finally:
        try:
            await sandbox.kill()
        finally:
            await sandbox.close()
