"""Hand off a committed tree inside a task Pod, never the developer's working files."""

import asyncio
import json
import os
import re
import shutil
import time
from contextlib import asynccontextmanager
from dataclasses import replace

from . import baseline, git_cache, repo


def clear(root):
    # The mounted directory inode must survive every hand-off.
    for child in root.iterdir():
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()


def withdraw(task):
    task.published_revision = None
    clear(task.published)


def publish(task, result):
    """Expose just this submission's controlled outputs, never the verifier or private inputs."""
    revision = result["executor"]["revision"]
    if revision != task.revision:
        raise RuntimeError("受控结果与当前任务提交不符")
    target = task.published
    try:
        if result.get("live_checks"):
            os.link(task.root / "live-results.json", target / "live-results.json")
        if result["exit"] or result.get("timing_error") or result.get("timeout"):
            # A failed compile has no test receipt. Never present a partial build as reusable.
            failure = target / "failure.json"
            failure.write_text(json.dumps(result, ensure_ascii=False))
            failure.chmod(0o444)
        else:
            if artifact := result.get("artifact"):
                path = task.projection.project.pod_check.baseline_library
                if not path or path != artifact["path"]:
                    raise ValueError("受控产物与项目配置不符")
                dest = target / "artifacts" / path
                dest.parent.mkdir(parents=True)
                os.link(task.root / "artifacts" / path, dest)
            # Both agents read the exact receipt written by the trusted runner.
            os.link(task.root / "results.json", target / "results.json")
        task.published_revision = revision
    except Exception:
        withdraw(task)
        raise


def checkout(base, head, tree):
    if not all(re.fullmatch("[a-f0-9]{40,64}", sha) for sha in (base, head, tree)):
        raise ValueError("需要固定的 Git 提交和目录树")
    return f"""set -euo pipefail
export GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null GIT_LFS_SKIP_SMUDGE=1 GIT_ALLOW_PROTOCOL=""
cd /stage
if ! test -f repo/shallow; then
    git init --bare -q --template= repo
    git --git-dir=repo index-pack --stdin </base.pack >/dev/null
    echo {base} >repo/shallow
fi
export GIT_DIR=/stage/repo GIT_WORK_TREE=/stage/work GIT_INDEX_FILE=/stage/index
{"git unpack-objects -q" if base != head else ""}
git merge-base --is-ancestor {base} {head}
# A restored OCI build preserves source mtimes. Refresh stat data first so
# Git leaves unchanged paths and Ninja dependency times alone.
git update-index --ignore-submodules --refresh
git read-tree -m -u {head}
test "$(git write-tree)" = {tree}
printf '%s\\n' {head} >/stage/revision
"""


async def select(task, label, revision, receipt=None):
    """Only the source container can write /stage. Consumers see read-only subPaths."""
    start = time.monotonic()
    projection = task.projection
    if projection.revisions[label] != revision or projection.snapshot_roots[label] != projection.roots:
        raise ValueError("验收输入与任务挂载不符")
    source = projection.sources[label]
    frozen = task.frozen
    base = frozen.revision
    seed = frozen.build
    delta = b""
    if (
        revision != base
        and seed
        and not await asyncio.to_thread(
            baseline.incremental, source, base, revision, projection.inputs.baseline.new_sources
        )
    ):
        seed = None
    if task.revision != revision:
        if revision != base:
            delta = await asyncio.to_thread(repo.delta, source, base, revision)
        elif task.build_prior:
            # A baseline control uses the tests container, never the build
            # volume. Record the candidate's file times before changing /work.
            await task.preserve_build(task.revision)
        tree = (await asyncio.to_thread(repo.git, source, "rev-parse", revision + "^{tree}")).strip()
        # If transport fails, a retry must explicitly re-select even the old revision.
        task.revision = None
        async with task.use("source") as box:
            await box.command(checkout(base, revision, tree), seconds=180, data=delta)
        task.revision = revision
    layout_id, mounts, _ = git_cache.layout(projection, False)
    if receipt is not None:
        receipt["local_inputs"] = dict(
            revision=revision,
            base=base,
            node=task.identity["node"],
            image=frozen.reference,
            bytes=len(delta),
            seconds=round(time.monotonic() - start, 3),
        )
    return replace(
        frozen,
        revision=revision,
        baseline=base,
        layout_id=layout_id,
        mounts=mounts,
        build=seed,
        checkout_revision="",
    )


@asynccontextmanager
async def build(task, added):
    """A failed compile and removed inputs both invalidate the incremental tree."""
    from .workspaces import Mount

    prior = task.build_prior
    if prior and not set(prior["added"]).issubset(added):
        prior = None
    task.build_prior = None
    if prior and prior["pod"] != task.identity["pod"]:
        await task.resume_times(prior["build"]["revision"])
    mount = Mount(task.build_claim, "build", prior)
    yield mount
    task.build_prior = mount.result


@asynccontextmanager
async def container(task, role, workspace=None):
    async with task.use(role, workspace) as box:
        if role == "builder":
            if not workspace.prior:
                # kubelet holds the build subPath for the lifetime of the Pod.
                await box.command("find /out -mindepth 1 ! -path /out/build -delete", 120)
        else:
            # No old executable or evidence can satisfy a later check. /tmp stays private.
            await box.command("find /out -mindepth 1 -delete", 120)
        yield box
