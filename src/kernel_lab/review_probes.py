"""Carry experiments between related integrations. Never carry an assessment."""

import hashlib
import json
import re

from . import feedback, repo, samples


def previous(record, records, row):
    """Only completed earlier integrations in this round or this replay series."""
    replay = record.get("replay")
    if replay:
        if replay.get("blind"):
            return None
        origin = replay["run"]
        rounds = [
            r
            for r in records.values()
            if ((r.get("replay") or {}).get("run") == origin or r.get("id") == origin)
            and r.get("state") == "completed"
            and r.get("ended", float("inf")) <= row["started"]
        ]
    else:
        rounds = [record]
    choices = []
    for r in rounds:
        if r["base"] != row["base"] or r["spec"]["project"] != record["spec"]["project"]:
            continue
        for old in r["agents"]:
            if (
                not old.get("integrated")
                or old.get("role") != "review"
                or old["state"] != "completed"
                or old.get("ended", float("inf")) > row["started"]
                or not old.get("peers")
            ):
                continue
            common = set(row["source_lanes"]).intersection(old.get("source_lanes", ()))
            if common:
                # Prefer exact revisions with the widest archived counterexample coverage.
                # Scores select inputs only. No prior judgment is sent to a reviewer.
                exact = old["sha"] == row["sha"]
                archived = sum(
                    p.get("verdict") == "reject" and bool(p.get("archive", {}).get("files"))
                    for p in old["peers"]
                )
                usable = any(p.get("archive", {}).get("files") for p in old["peers"])
                rank = (usable, exact, len(common), archived if exact else 0, old["ended"])
                choices.append((rank, r, old))
    if choices:
        _, run, old = max(choices, key=lambda v: v[0])
        return run, old
    return None


def tree(work, revision):
    if repo.revision(work) != revision:
        raise ValueError("归档提交与验收记录不一致")
    return dict(
        entry.split(b"\t", 1)[::-1]
        for entry in repo.git(work, "ls-tree", "-rz", revision, binary=True).split(b"\0")
        if entry
    )


def package(output, peer):
    """Archived UTF-8 text only. The only automatic entry point takes no arguments."""
    files = feedback.probes(output)
    observed = {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}
    if not files or observed != peer.get("archive", {}).get("files"):
        return None
    entry = next((n for n in ("repro.sh", "repro.py") if n in files), None)
    return files, dict(files=observed, entry=entry, scenarios=peer.get("scenarios", [])[:12])


def stage(run, row, root):
    selected = previous(run.data, run.lab.records, row)
    if not selected:
        return {}
    record, old = selected
    source = run.lab.root / (record.get("replay") or {}).get("run", record["id"])
    before = tree(source / old["candidate_of"] / "work", old["sha"])
    after = tree(run.source / row["candidate_of"] / "work", row["sha"])
    delta = sorted(
        k.decode(errors="replace") for k in before.keys() | after.keys() if before.get(k) != after.get(k)
    )
    # Scripts often address sample rows by position. Use exactly the ordered
    # inputs the author saw, including import options, never the next selection.
    inputs = samples.encode(old["samples"]) if old.get("samples") else None
    digest = hashlib.sha256(inputs).hexdigest() if inputs else None
    batches = {}
    for peer in old["peers"]:
        index = peer["index"]
        if peer.get("state") != "completed" or type(index) is not int or not 1 <= index <= 64:
            continue
        seen = peer.get("executor", {}).get("input_sha256", {})
        if seen.get("/tests/samples.json") != digest:
            continue
        folder = run.lab.root / record["id"] / old["id"] / f"p{index}" / "out"
        bundle = package(folder, peer)
        if not bundle:
            continue
        files, batch = bundle
        dest = root / "probes" / f"p{index}"
        dest.mkdir(parents=True)
        for name, data in files.items():
            (dest / name).write_bytes(data)
            (dest / name).chmod(0o444)
        batches[index] = batch
    if batches:
        manifest = dict(source=old["sha"], candidate=row["sha"], changed_paths=delta, peers=batches)
        if inputs:
            (root / "probes/samples.json").write_bytes(inputs)
            manifest.update(samples=len(old["samples"]), samples_sha256=digest)
        row["probe_source"] = dict(run=record["id"], review=old["id"], **manifest)
        (root / "probes/index.json").write_text(json.dumps(manifest, ensure_ascii=False))
    return batches


def command(index, batch):
    if type(index) is not int or not 1 <= index <= 64 or batch["entry"] not in ("repro.sh", "repro.py"):
        raise ValueError("无效的探针入口")
    if not all(
        feedback.PROBE.fullmatch(name) and re.fullmatch("[0-9a-f]{64}", digest)
        for name, digest in batch["files"].items()
    ):
        raise ValueError("探针清单无效")
    runner = "bash /out/repro.sh" if batch["entry"] == "repro.sh" else "python3 /out/repro.py"
    return f"""python3 -I - <<'PY'
import hashlib
from pathlib import Path
for name, digest in {batch["files"]!r}.items():
    data = (Path('/tests/probes/p{index}')/name).read_bytes()
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError('probe input changed')
    with (Path('/out')/name).open('xb') as f:
        f.write(data)
PY
cd /out
exec {runner}
"""
