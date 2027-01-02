"""Only operator-declared, inert source edits may enter a persistent builder."""

import os
import re
from dataclasses import dataclass
from pathlib import Path

from . import repo


@dataclass(frozen=True)
class Additions:
    """Added compiler inputs relative to the pinned base, in Git order."""

    paths: tuple[str, ...]
    # These can shadow a previously resolved input or change a feature probe.
    # A producer must already have seen them to reuse its dependency graph.
    required: tuple[str, ...]

    def reusable(self, prior):
        previous = set(prior["added"])
        return previous.issubset(self.paths) and previous.issuperset(self.required)


def eligible(projection, check, volumes, label):
    """Authorize the whole patch against the pinned base, even on a warm volume."""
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
            added.append(name)
    if not fields:
        return None
    return Additions(tuple(added), tuple(p for p in added if Path(p).suffix not in new_sources))
