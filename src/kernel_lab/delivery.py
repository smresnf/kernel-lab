"""Project-local, verified Git tips. The upstream checkout is read-only."""

import hashlib
import json
import tempfile
from pathlib import Path

from . import repo, reviews

REF = "refs/heads/lab/delivery"
PUBLICATIONS = "refs/kernel-lab/published/"


def verified_patch(folder, base, sha):
    work = folder / "work"
    if repo.revision(work) != sha:
        raise ValueError("历史提交与保存的工作区不一致")
    repo.git(work, "merge-base", "--is-ancestor", base, sha)
    patch = repo.git(work, "diff", "--binary", "--no-ext-diff", base, sha, binary=True)
    if not patch or patch != (folder / "change.patch").read_bytes():
        raise ValueError("历史补丁与提交不一致")
    return patch


def latest(record):
    """Only committed publications, never an in-flight intent."""
    history = record.get("publications")
    return history[-1] if history else None


def extends(record, sources):
    current = latest(record)
    return not current or set(sources) > set(current["sources"])


class Delivery:
    def __init__(self, root, key, project):
        self.root = root
        self.key = key
        self.upstream = project.repo.resolve()
        identity = hashlib.sha256(str(self.upstream).encode()).hexdigest()
        self.path = root / ".deliveries" / key / (identity + ".git")

    def head(self):
        if not self.path.exists():
            return None
        return repo.git(self.path, "for-each-ref", "--format=%(objectname)", REF) or None

    def restore(self, records):
        """Bootstrap once from the newest completed, reviewed delivery for this repository."""
        if self.head():
            return
        for record in sorted(records, key=lambda r: r.get("ended") or 0, reverse=True):
            if (
                record.get("spec", {}).get("project") != self.key
                or record["state"] != "completed"
                or not record.get("integration")
                or record.get("replay")
            ):
                continue
            config = self.root / record["id"] / "project.json"
            if Path(json.loads(config.read_bytes())["repo"]).resolve() != self.upstream:
                continue
            sha = self.stage(record, record["integration"], published=True)
            self.advance(sha, None)
            return

    def approved(self, record, candidate, *, published=False):
        """Derive eligibility from this exact combination's latest review, never a newer combination."""
        if candidate["role"] != "integration" or candidate["state"] != "completed":
            return False
        check = next(
            (a for a in reversed(record["agents"]) if a.get("candidate_of") == candidate["id"]), None
        )
        sha = (candidate.get("candidate") or {}).get("sha")
        base = record["base"]
        return bool(
            record["spec"]["project"] == self.key
            and record["spec"].get("coordinated")
            and not record.get("replay")
            and candidate.get("sources")
            and sha
            and check
            and check["role"] == "review"
            and check.get("integrated")
            and check.get("base") == base
            and check.get("sha") == sha
            and check["state"] == "completed"
            and check.get("verdict") == "pass"
            and reviews.valid_team(record, check, published=published)
        )

    def verified(self, record, task, *, published=False):
        """Verify the same Git and review evidence before publication and during recovery."""
        candidate = next((a for a in record["agents"] if a["id"] == task), None)
        if not candidate or not self.approved(record, candidate, published=published):
            raise ValueError("交付版本与独立整体验收回执不一致")
        folder = self.root / record["id"] / task
        sha = candidate["candidate"]["sha"]
        verified_patch(folder, record["base"], sha)
        return sha

    def stage(self, record, task, *, published=False):
        """Import the exact reviewed objects without publishing an unverified branch."""
        sha = self.verified(record, task, published=published)
        base = record["base"]
        folder = self.root / record["id"] / task
        self.path.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not (self.path / "HEAD").exists():
            fmt = repo.git(folder / "work", "rev-parse", "--show-object-format")
            repo.git(self.path, "init", "--bare", "-q", "--template=", "--object-format=" + fmt)
        # The first archived delivery can have a shallow root. Import the root once,
        # then extend the existing graph with only the objects above the pinned base.
        if not self.head():
            repo.git(
                self.path,
                "fetch",
                "-q",
                "--no-tags",
                "--no-write-fetch-head",
                "--depth=1",
                folder / "work",
                base,
            )
        repo.git(self.path, "unpack-objects", "-q", data=repo.delta(folder / "work", base, sha))
        repo.git(self.path, "merge-base", "--is-ancestor", base, sha)
        return sha

    def merge_inputs(self, record, selected):
        """Keep a pending prefix as a real Git ancestor, even if it publishes during review."""
        ids = [a["id"] for a in selected]
        directory = self.root / record["id"]
        parent = latest(record)
        for row in record["agents"]:
            if row["role"] != "integration" or row["state"] != "completed" or not row.get("candidate"):
                continue
            sources = row["sources"]
            minimum = len(parent["sources"]) if parent else 0
            if not minimum < len(sources) < len(ids):
                continue
            if sources == ids[: len(sources)] and self.extends_tip(record, row):
                parent = dict(task=row["id"], sources=sources, sha=row["candidate"]["sha"])
        inputs = []
        included = set()
        if parent:
            work = directory / parent["task"] / "work"
            included = set(parent["sources"])
            # A prefix is useful only if it contains every exact independently accepted source.
            for a in selected:
                if a["id"] in included:
                    repo.git(work, "merge-base", "--is-ancestor", a["candidate"]["sha"], parent["sha"])
            inputs.append((work, parent["sha"]))
        inputs.extend(
            (directory / a["id"] / "work", a["candidate"]["sha"])
            for a in selected
            if a["id"] not in included
        )
        return inputs

    def check_target(self, record, task):
        """Reject a stale integration at the tool boundary, before allocating a review."""
        if not latest(record):
            return
        candidate = next((a for a in record["agents"] if a["id"] == task), None)
        if candidate and candidate["role"] == "integration" and candidate.get("candidate"):
            if not self.extends_tip(record, candidate):
                raise ValueError("该版本未继承最新交付，请用全部来源重新整合并独立验收")

    def extends_tip(self, record, candidate):
        current = latest(record)
        if not current:
            return True
        if not extends(record, candidate["sources"]):
            return False
        work = self.root / record["id"] / candidate["id"] / "work"
        try:
            repo.git(work, "merge-base", "--is-ancestor", current["sha"], candidate["candidate"]["sha"])
        except RuntimeError:
            return False
        return True

    def advance(self, sha, expected, *, run=None, previous=None):
        """Publish the tip and proof of this run's successful CAS in one Git transaction."""
        commands = f"update {REF} {sha} {expected or '0' * len(sha)}\n"
        if run:
            if previous:
                if previous != expected or sha == previous:
                    raise ValueError("交付版本没有前进")
                repo.git(self.path, "merge-base", "--is-ancestor", previous, sha)
                commands += f"update {PUBLICATIONS}{run} {sha} {previous}\n"
            else:
                commands += f"create {PUBLICATIONS}{run} {sha}\n"
        try:
            repo.git(self.path, "update-ref", "--stdin", data=commands.encode())
        except RuntimeError as exc:
            raise ValueError("项目已有更新交付，本次未覆盖。请接续并在新基线上重新验收") from exc

    def published(self, record):
        """A matching tip alone is insufficient when two rounds propose the same commit."""
        intent = record.get("publication")
        if not intent or record.get("integration") or not self.path.exists():
            return None
        ref = PUBLICATIONS + record["id"]
        sha = repo.git(self.path, "for-each-ref", "--format=%(objectname)", ref)
        if not sha:
            return None
        # The worker may have died on either side of the second (or later) CAS.
        history = list(record.get("publications", []))
        if not history or history[-1] != intent:
            if intent["sha"] == sha:
                history.append(intent)
        expected = record.get("delivery_base")
        for publication in history:
            if publication["expected"] != expected:
                raise ValueError("交付历史不连续")
            expected = publication["sha"]
        if (
            not history
            or expected != sha
            or self.verified(record, history[-1]["task"], published=True) != sha
        ):
            raise ValueError("交付记录与 Git 发布引用不一致")
        repo.git(self.path, "merge-base", "--is-ancestor", sha, REF)
        record.update(publication=history[-1], publications=history)
        return history[-1]["task"]

    def transplant(self, original, prior, sha, base, dest, protected=()):
        """Three-way merge a saved delta onto this round's immutable delivery."""
        head = repo.revision(base)
        repo.git(self.path, "merge-base", "--is-ancestor", prior, head)
        patch = verified_patch(original, prior, sha)
        with tempfile.TemporaryDirectory(dir=dest) as tmp:
            scratch = Path(tmp) / "merge"
            repo.branch(original / "work", scratch)
            repo.git(scratch, "fetch", "-q", "--depth=1", "--no-tags", base, head)
            # Each sandbox has shallow history. Supply the exact, verified common base.
            code, output = repo.git(
                scratch,
                "merge-tree",
                "--write-tree",
                "--name-only",
                "-z",
                "--merge-base=" + prior,
                head,
                sha,
                merge_result=True,
            )
            tree, *paths = output.split("\0\0", 1)[0].strip("\0").split("\0")
            diff = repo.git(scratch, "diff", "--binary", "--no-ext-diff", head, tree, binary=True)
            if code:
                if not paths:
                    raise ValueError("历史修改与交付基线无法合并")
                (dest / "previous-candidate.patch").write_bytes(patch)
                if diff:
                    (dest / "merge-preview.patch").write_bytes(diff)
                return None, paths
        candidate = repo.import_patch(
            base, head, dest, diff, tree, f"Carry {sha} onto {head}", protected=protected
        )
        return candidate, []


def apply_preview(work, folder):
    preview = folder / "merge-preview.patch"
    if preview.exists():
        repo.git(work, "apply", "--binary", "--whitespace=nowarn", preview)


def check_resolution(work, base):
    # Let Git identify unremoved conflict markers, independent of whitespace conventions.
    try:
        repo.git(
            work,
            "-c",
            "core.whitespace=-blank-at-eol,-blank-at-eof,-space-before-tab",
            "diff",
            "--check",
            base,
            "HEAD",
        )
    except RuntimeError as exc:
        raise ValueError("合并冲突标记尚未清除，不能提交验收") from exc
