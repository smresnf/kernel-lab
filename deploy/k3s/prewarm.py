"""Publish a pinned, per-node release of the project's heavy read-only inputs."""

import argparse
import asyncio
import json
import tempfile
import time
from contextlib import AsyncExitStack, closing
from pathlib import Path

from kernel_lab import local_inputs, oci, repo
from kernel_lab.config import ImageRepository, Settings
from kernel_lab.inputs import Projection


async def publish(args):
    t0 = time.monotonic()
    settings = Settings.load(args.config)
    project = settings.projects[args.project]
    inp = project.inputs
    channel = inp.image_inputs
    if args.publish_verification and not channel:
        if not project.pod_check:
            raise ValueError("项目需要启用 Pod 快照")
        name = args.project.lower()
        channel = ImageRepository(
            publisher=f"127.0.0.1:17950/kernel-lab/{name}",
            reader=f"127.0.0.1:17951/kernel-lab/{name}",
            crane=Path.home() / ".local/share/kernel-lab/crane",
            auth=Path.home() / ".config/kernel-lab/oci/push",
        )
    inp.frozen_refs = []
    inp.node_cache = None  # Publishing a new dependency set must not require the old one.
    sha = repo.revision(project.repo, args.revision)
    if not inp.image or len(set(args.node)) != len(args.node):
        raise ValueError("需要独立节点和具备 Python 3.12 的项目镜像")
    if args.output.exists():
        raise FileExistsError(args.output)
    with tempfile.TemporaryDirectory(dir=inp.staging.parent) as directory:
        root = Path(directory)
        base = root / "base"
        mounts = repo.prepare(project.repo, base, sha)
        repo.verify_inputs(base, mounts)
        with closing(Projection(project, root, base, mounts)) as projection:
            entries = [("deps/" + str(p), projection.root / "baseline" / p) for p in projection.roots]
            entries.extend(("refs/" + key, project.resources[key]) for key in sorted(set(args.resource)))
            if channel:
                # The same archive is unpacked by local-path and containerd.
                # Include directory mount points for noncached shared data and
                # materialize individual file aliases in the immutable lower layer.
                empty = root / "empty"
                empty.mkdir()
                for key, path in project.resources.items():
                    if key not in args.resource:
                        placeholder = empty
                        if path.is_file():
                            placeholder = root / ("placeholder-" + key)
                            placeholder.touch(exist_ok=False)
                        entries.append(("refs/" + key, placeholder))
                    elif path.is_file() and (alias := inp.aliases.get(key)):
                        if not alias.startswith("/work/"):
                            raise ValueError("镜像卷的文件别名必须位于 /work 下")
                        entries.append(("source/" + alias.removeprefix("/work/"), path))
            bundle = projection.root / "cache.tar.gz"
            uid = project.pod_check.run_uid if channel else None
            digest = local_inputs.archive(bundle, entries, image_uid=uid)
            print(
                "Commit",
                sha,
                "digest",
                digest,
                "bytes",
                bundle.stat().st_size,
                "prepared",
                round(time.monotonic() - t0, 2),
                flush=True,
            )
            manifest = dict(
                sha256=digest,
                dependencies=projection.dependency_key(),
                resources=sorted(set(args.resource)),
                claims={},
            )
            if channel:
                tag = f"{channel.publisher}:cache-{digest}"
                raw = await oci.crane(
                    channel, "append", "--oci-empty-base", "-f", str(bundle), "-t", tag
                )
                image = await oci.crane(
                    channel,
                    "mutate",
                    f"{channel.publisher}@{raw}",
                    "--set-platform",
                    "linux/amd64",
                    "-t",
                    tag,
                )
                print(f"[projects.{args.project}.inputs.image_inputs]")
                for k in ("publisher", "reader", "crane", "auth"):
                    print(k, "=", json.dumps(str(getattr(channel, k))))
                print(f'cache_sha256 = "{digest}"\nbase = "{image}"', flush=True)

            async def upload(node, stack):
                t = time.monotonic()
                name, placed = await stack.enter_async_context(
                    local_inputs.stage(settings.executor, inp, bundle, digest, [node], persistent=True)
                )
                manifest["claims"][placed] = name
                print("Prepared", placed, name, "seconds", round(time.monotonic() - t, 2), flush=True)

            async with AsyncExitStack() as stack:
                async with asyncio.TaskGroup() as tasks:
                    for node in args.node:
                        tasks.create_task(upload(node, stack))
                with args.output.open("x") as file:
                    json.dump(manifest, file, sort_keys=True, indent=2)
    print("Total seconds", round(time.monotonic() - t0, 2))


if __name__ == "__main__":
    cli = argparse.ArgumentParser()
    cli.add_argument("config", type=Path)
    cli.add_argument("project")
    cli.add_argument("revision")
    cli.add_argument("output", type=Path)
    cli.add_argument("--node", action="append", required=True)
    cli.add_argument("--resource", action="append", default=[])
    cli.add_argument(
        "--publish-verification", action="store_true", help="Also publish the immutable OCI layer"
    )
    asyncio.run(publish(cli.parse_args()))
