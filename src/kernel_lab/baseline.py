"""OCI build contract. Only consume artifacts published for this pinned baseline."""

import asyncio
import hashlib
import json
import shlex
from pathlib import Path

from . import git_checkout, oci, repo


def plan(projection):
    project = projection.project
    inputs = projection.inputs
    config = inputs.baseline
    check = project.pod_check
    mounts = [
        dict(mountPath=m["mountPath"], subPath=m["subPath"])
        for m in oci.layout(projection)[1]
        if m["mountPath"] != "/work"
    ]
    roots = {
        str(p): repo.git(projection.base, "rev-parse", projection.revisions["baseline"] + ":" + str(p))
        for p in projection.roots
    }
    aliases = {
        k: path.removeprefix("/work/")
        for k, path in inputs.aliases.items()
        if k in projection.ref_hashes and path.startswith("/work/")
    }
    return dict(
        dependencies=inputs.image_inputs.base,
        image=inputs.image,
        uid=check.run_uid,
        cpu=check.cpu,
        targets=config.targets,
        script=config.script,
        mounts=mounts,
        roots=roots,
        aliases=aliases,
        manifest=project.mount_manifest(),
    )


def profile(projection):
    spec = [plan(projection), projection.ref_hashes]
    return hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()


def incremental(work, base, head, new_sources):
    # Deletions and newly shadowed includes cannot be inferred from depfiles.
    changes = repo.git(
        work,
        "diff",
        "--no-renames",
        "--name-status",
        "--diff-filter=ADT",
        "-z",
        base,
        head,
        "--",
        binary=True,
    )
    fields = changes.split(b"\0")[:-1]
    return all(
        status == b"A" and Path(name.decode()).suffix in new_sources
        for status, name in zip(fields[::2], fields[1::2], strict=True)
    )


async def resolve(projection, label, *, checkout=None):
    """The producer is optional. Missing images use the normal independent build."""
    channel = projection.inputs.image_inputs
    revision = projection.revisions["baseline"]
    # Development imports a delta after the baseline image has been checked out.
    # The resulting work tree, not the image label, determines compatibility.
    if checkout is None and label != "baseline":
        checkout = projection.sources[label], projection.revisions[label]
    if (
        checkout
        and checkout[1] != revision
        and not await asyncio.to_thread(
            incremental,
            checkout[0],
            revision,
            checkout[1],
            projection.inputs.baseline.new_sources,
        )
    ):
        return None
    if not projection.build_profile:
        projection.build_profile = await asyncio.to_thread(profile, projection)
    key = projection.build_profile
    tag = "baseline-v1-" + key + "-" + revision
    digest = projection.git_images.get(tag)
    if not digest:
        digest = await oci.crane(channel, "digest", channel.publisher + ":" + tag, missing=True)
        if not digest:
            return None
        projection.git_images[tag] = digest
    return oci.BuildArtifact(channel.reader + "@" + digest, revision, key)


def restore_command(build, role):
    return shlex.join(
        [
            "python3",
            "-I",
            "-c",
            Path(git_checkout.__file__).read_text(),
            "--restore",
            build.revision,
            build.profile,
            role,
        ]
    )
