"""Opt-in protocol for operator-owned build, parallel native tests and evidence assembly."""

import asyncio
import hashlib
import json
import os
import re
import shlex
import time
from contextlib import AsyncExitStack

from . import ccache, check_cache, pods, repo, sandbox, timings, verification
from .oci import ImageInputs


def compiler_only(work, base, head, allowed):
    """The operator declares inert compiler inputs. Hooks, modes, removals and links opt out."""
    raw = repo.git(
        work,
        "diff",
        "--raw",
        "-z",
        "--no-renames",
        "--no-ext-diff",
        "--no-textconv",
        base,
        head,
        "--",
        binary=True,
    )
    fields = raw.split(b"\0")[:-1]
    return bool(fields) and all(
        status.split()[0] in (b":100644", b":000000")
        and status.split()[1] == b"100644"
        and status.split()[-1] in (b"A", b"M")
        and any(re.fullmatch(pattern, os.fsdecode(name)) for pattern in allowed)
        for status, name in zip(fields[::2], fields[1::2], strict=True)
    )


def cache_scope(projection, check, volumes, label):
    if (
        not check.compiler_inputs
        or not isinstance(volumes, ImageInputs)
        or not volumes.build
        or volumes.build.revision != volumes.baseline
        or not check_cache.immutable_images(check, volumes)
        or not compiler_only(
            projection.sources[label], volumes.baseline, volumes.revision, check.compiler_inputs
        )
    ):
        return None
    # Never seed from developer, per-candidate or ordinary test caches. Only the
    # pre-execution compiler phase can read or publish this bounded review archive.
    recipe = [
        str(projection.project.repo),
        volumes.build.reference,
        check.image,
        check.command,
        check.compiler_inputs,
        hashlib.sha256(check.verifier.read_bytes()).hexdigest(),
    ]
    key = hashlib.sha256(json.dumps(recipe).encode()).hexdigest()
    project = hashlib.sha256(os.fsencode(projection.project.repo.resolve())).hexdigest()
    return projection.inputs.staging / "review-objects" / project / key


def import_cache(directory, root):
    with ccache.review_archive(directory):
        src = directory / "entries.zip"
        if src.is_file() and not src.is_symlink() and src.stat().st_size <= ccache.MAX_ARCHIVE:
            os.link(src, root / "compiler.zip")
            return (root / "compiler.zip").stat().st_size
    return 0


async def save_cache(executor, pod, directory):
    program = ccache.export(None, root="/out/compiler-cache", published="/tests/compiler.zip")
    command = (
        "set -o pipefail\npython3 -I -c " + shlex.quote(program) + f" | head -c {ccache.MAX_ARCHIVE + 1}"
    )
    data = await verification.execute(executor, pod, command, 120, binary_limit=ccache.MAX_ARCHIVE)
    return await asyncio.to_thread(ccache.publish_review, directory, data)


def phase(name, command, **env):
    return (
        f"export KL_TEST_PHASE={name} "
        + " ".join(f"{k}={shlex.quote(str(v))}" for k, v in env.items())
        + "\n"
        + command
    )


async def shards(team, builder, count, bundle, candidate, deadline, report_dir, command):
    """The builder runs partition zero. Other Pods need neither a build tree nor compiler state."""
    executor = team.settings.executor
    root = team.root
    archived = await verification.export_library(
        builder, executor, "shards.tar.gz", root / "shards.tar.gz"
    )
    if archived["sha256"] != bundle:
        raise ValueError("分片输入包不一致")
    receipt = builder.info["shards"] = dict(bundle=archived, started=time.time(), workers=[])

    async def worker(index, info):
        team.flow.permit()
        step = dict(
            index=index, pod=info["pod"], uid=info["uid"], node=info["node"], started=time.time()
        )
        receipt["workers"].append(step)
        cmd = phase(
            "shard",
            command,
            KL_SHARD_INDEX=index,
            KL_TEST_SHARDS=count,
            KL_SHARD_DIGEST=bundle,
        )
        check = await verification.run_checks(
            executor,
            info["pod"],
            team.check,
            (("shard", cmd),),
            candidate,
            (),
            "full",
            None,
            deadline=deadline,
        )
        step.update(exit=check["exit"], ended=time.time(), output=check["output"][-1500:])
        if check["exit"] != 0:
            return check
        data = await verification.read(executor, info["pod"], "/out/partition.xml", timings.LIMIT)
        step.update(sha256=hashlib.sha256(data).hexdigest(), bytes=len(data))
        name = f"partition-{index}.xml"
        (root / name).write_bytes(data)
        (root / name).chmod(0o444)
        if report_dir:
            (report_dir / "shards").mkdir(parents=True, exist_ok=True)
            (report_dir / "shards" / name).write_bytes(data)
        return check

    async with AsyncExitStack() as pool:
        for _ in range(1, count):
            if not await team.flow.reserve(pool):
                receipt.update(fallback="insufficient free slots")
                return None
        try:
            async with asyncio.timeout(min(90, max(1, deadline - time.monotonic()))):
                extra = []
                for index in range(1, count):
                    extra.append(
                        await pool.enter_async_context(
                            team.flow.worker(team, team.flow.run.remaining_seconds, "shard", index)
                        )
                    )
        except (pods.ForwardLost, ConnectionError, TimeoutError) as exc:
            # No test has started. Keep the original complete selection on the builder.
            receipt.update(fallback=str(exc)[:300] or type(exc).__name__)
            return None
        team.flow.permit()
        async with asyncio.TaskGroup() as group:
            tasks = [group.create_task(worker(i, info)) for i, info in enumerate([builder.info, *extra])]
        receipt.update(ended=time.time())
        for task in tasks:
            if task.result()["exit"] != 0:
                return task.result()
        if len({s["uid"] for s in receipt["workers"]}) != count:
            raise ValueError("分片执行器不独立")
        return dict(
            exit=0, digests=[s["sha256"] for s in sorted(receipt["workers"], key=lambda s: s["index"])]
        )


async def run(team, box, steps, candidate, lanes, workspace, compiler, deadline, cache_dir, report_dir):
    check = team.check
    executor = team.settings.executor
    info = box.info
    history = []
    output = []
    stages = steps or (("main", check.command),)
    main = stages[0][1]

    async def invoke(name, command, *, building=False, extra=()):
        team.flow.permit()
        started = time.time()
        val = await verification.run_checks(
            executor,
            info["pod"],
            check,
            (("main", command), *extra),
            candidate,
            lanes,
            "full",
            workspace if building else None,
            build_key=team.revision,
            deadline=deadline,
            compiler=building and bool(compiler),
        )
        val["stages"][0].update(name=name, started=started, ended=time.time())
        history.extend(val["stages"])
        output.append(val["output"])
        return val

    def combined(result):
        return dict(result, stages=history, output="\n".join(output)[-sandbox.MAX_OUTPUT :])

    if cache_dir:
        state = info["trusted_compiler"] = {}
        try:
            state["loaded_bytes"] = await asyncio.to_thread(import_cache, cache_dir, team.root)
        except OSError as exc:
            state["error"] = str(exc)[:180]
        compiled = await invoke("compile", phase("compile", main))
        if compiled["exit"] != 0:
            return combined(compiled)
        if "KL_COMPILER_READY" not in compiled["output"].splitlines():
            raise ValueError("独立编译阶段没有完成回执")
        try:
            state["saved_entries"] = await save_cache(executor, info["pod"], cache_dir)
        except (ValueError, RuntimeError, TimeoutError, OSError) as exc:
            state["error"] = str(exc)[:180]
        (team.root / "compiler.zip").unlink(missing_ok=True)
    built = await invoke("build", phase("build", main, KL_TEST_SHARDS=check.test_shards), building=True)
    if built["exit"] != 0:
        return combined(built)
    if "KL_BUILD_READY" not in built["output"].splitlines():
        raise ValueError("验收脚本不支持分阶段构建")
    path = check.baseline_library
    artifact = dict(
        path=path,
        **await verification.export_library(box, executor, path, team.root / "artifacts" / path),
    )
    team.flow.library(team.root, artifact)
    digests = []
    bundles = re.findall(r"^KL_SHARDS ([0-9a-f]{64})$", built["output"], re.M)
    if bundles:
        if len(bundles) != 1 or check.test_shards <= 1:
            raise ValueError("无效的分片计划")
        parts = await shards(
            team, box, check.test_shards, bundles[0], candidate, deadline, report_dir, main
        )
        if parts is not None:
            for item in info["shards"]["workers"]:
                history.append(
                    dict(name="shard/" + str(item["index"]), lane=candidate, exit=item["exit"])
                )
            if parts["exit"]:
                output.append(parts["output"])
                return combined(parts)
            digests = parts["digests"]
    final = await invoke(
        "main",
        phase(
            "test",
            main,
            KL_SHARD_REPORTS=json.dumps(digests),
            KL_BUILD_RESTORE=workspace.prior["sha256"] if workspace and workspace.prior else "",
        ),
        extra=stages[1:],
    )
    if final["exit"] == 0:
        if not final.get("tests_complete"):
            raise ValueError("分阶段验收缺少最终受控回执")
        await verification.checked(
            executor,
            info["pod"],
            'test "$(sha256sum < '
            + shlex.quote("/out/" + path)
            + ')" = '
            + shlex.quote(artifact["sha256"] + "  -"),
        )
        final["artifact"] = artifact
        if workspace:
            final["build_snapshot"] = built["build_snapshot"]
    return combined(final)
