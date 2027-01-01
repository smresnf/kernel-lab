"""Only operator-declared, inert source edits may enter a persistent builder."""

import os
import re
from pathlib import Path

from . import repo


def eligible(projection, check, volumes, label):
    """Return added sources, or None for a fresh disposable build.

    Always diff against the pinned base, even for sibling commits. A removed
    addition must also invalidate an existing workspace (checked by its lease).
    """
    base, head = volumes.baseline, volumes.revision
    if not base or projection.revisions.get(label) != head or projection.revisions["baseline"] != base:
        return None
    work = projection.sources[label]
    config = projection.inputs.baseline
    new_sources = config.new_sources if config else ()
    return changes(work, base, head, check.compiler_inputs, new_sources)


def changes(work, base, head, allowed, new_sources=()):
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
    added = []
    for status, path in zip(fields[::2], fields[1::2], strict=True):
        mode, target, _, _, kind = status.split()
        name = os.fsdecode(path)
        if (
            mode not in (b":100644", b":000000")
            or target != b"100644"
            or kind not in (b"A", b"M")
            or not any(re.fullmatch(pattern, name) for pattern in allowed)
        ):
            return None
        if kind == b"A":
            if Path(name).suffix not in new_sources:
                return None
            added.append(name)
    return added if fields else None
