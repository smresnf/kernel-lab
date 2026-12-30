"""Eligibility and read-only seeds for pre-test compiler entries, independent of review scope."""

import hashlib
import json
import os
import re

from . import ccache, check_cache, repo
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
        or not volumes.baseline
        or volumes.revision == volumes.baseline
        or not check.phased_review
        or not projection
        or projection.revisions.get(label) != volumes.revision
        or not check_cache.immutable_images(check, volumes)
    ):
        return None
    if volumes.build:
        if volumes.build.revision != volumes.baseline:
            return None
        seed = volumes.build.reference
    else:
        # A new file may shadow an include. The build tree and direct-mode
        # manifests are unsafe, but the preprocessor can still resolve it afresh.
        if projection.revisions.get("baseline") != volumes.baseline or not projection.build_profile:
            return None
        seed = ["preprocessed", volumes.baseline, projection.build_profile]
    if not compiler_only(
        projection.sources[label], volumes.baseline, volumes.revision, check.compiler_inputs
    ):
        return None
    # Never seed from developer, per-candidate or ordinary test caches. Only the
    # pre-execution compiler phase can read or publish this bounded review archive.
    recipe = [
        str(projection.project.repo),
        seed,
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
