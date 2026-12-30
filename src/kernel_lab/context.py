"""Operator view of the exact Kernel Lab turn input and assigned project documents."""

import hashlib
import json
import re
import subprocess
from functools import lru_cache
from pathlib import Path

from . import models, repo

DOCUMENTS = ("AGENTS.md", "AGENTS.override.md", ".codex/AGENTS.md", ".codex/AGENTS.override.md")
MAX_DOC = 512 * 1024


@lru_cache(maxsize=256)
def change_scope(work, base, sha):
    """Approximate test vs other churn for the lead. Never used for test selection."""
    try:
        raw = repo.git(
            work,
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--no-renames",
            "--numstat",
            "-z",
            base,
            sha,
            "--",
        )
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        return None
    counts = {k: dict(files=0, added=0, removed=0) for k in ("tests", "other")}
    for entry in raw.split("\0"):
        if not entry:
            continue
        added, removed, path = entry.split("\t", 2)
        parts = path.lower().split("/")
        test = bool(
            {"test", "tests", "__tests__", "spec", "specs"}.intersection(parts[:-1])
            or re.search(r"(^|[_.-])(test|spec)([_.-]|$)", parts[-1])
        )
        fields = counts["tests" if test else "other"]
        fields["files"] += 1
        if added != "-":
            fields["added"] += int(added)
            fields["removed"] += int(removed)
    return counts


def sha(data):
    return hashlib.sha256(data).hexdigest()


def regular(path):
    return path.resolve() == path and path.is_file()


def project_docs(directory, project, hashes, work, revision, *, pod, historical=False):
    """Read a fixed set of Git blobs. Never follow checkout links or reopen a live resource for history."""
    docs = []
    for key, location in project.get("resources", {}).items():
        alias = (project.get("inputs") or {}).get("aliases", {}).get(key)
        target = project.get("mounts", {}).get(key, {}).get("target", f"/refs/{key}")
        if not any(Path(p).name in DOCUMENTS[:2] for p in (location, target, alias) if p):
            continue
        path = directory / "frozen-refs" / key if key in hashes else Path(location)
        entry = dict(
            path=target,
            alias=alias if pod else None,
            origin="固定资料" if key in hashes else "项目资料",
        )
        docs.append(entry)
        if historical and key not in hashes:
            entry["notice"] = "历史实验没有保存此文件快照"
        elif not regular(path) or path.stat().st_size > MAX_DOC:
            entry["notice"] = "文件不可用或大于 512 KiB"
        else:
            data = path.read_bytes()
            if key in hashes and hashes[key] != sha(data):
                entry["notice"] = "资料与本轮摘要不一致"
            else:
                entry.update(sha256=sha(data), content=data.decode(errors="replace"))
    if not revision or not work or not work.is_dir():
        return docs
    try:
        tree = repo.git(work, "ls-tree", "-l", revision, "--", *DOCUMENTS)
        for line in tree.splitlines():
            metadata, name = line.split("\t", 1)
            mode, kind, blob, size = metadata.split()
            if name not in DOCUMENTS or any(d.get("alias") == "/work/" + name for d in docs):
                continue
            entry = dict(path="/work/" + name, origin="Git", revision=revision)
            docs.append(entry)
            if mode not in {"100644", "100755"} or kind != "blob" or int(size) > MAX_DOC:
                entry["notice"] = "非常规文件或大于 512 KiB"
                continue
            data = repo.git(work, "cat-file", "blob", blob, binary=True)
            entry.update(sha256=sha(data), content=data.decode(errors="replace"))
    except (RuntimeError, ValueError, OSError):
        docs.append(dict(path="/work", notice="无法读取对应 Git 快照"))
    return docs


def capture(run, row, output, instruction, work, *, actor=None):
    """Save the exact text sent to this actor separately from the polled record."""
    target = actor or row
    data = instruction.encode()
    (output / "instruction.txt").write_bytes(data)
    target["instruction_sha256"] = sha(data)
    documents = project_docs(
        run.directory,
        json.loads((run.directory / "project.json").read_text()),
        run.data["settings"].get("ref_sha256", {}),
        work,
        row.get("sha") or row["base"],
        pod=bool(target.get("executor")),
    )
    snapshot = json.dumps(documents, ensure_ascii=False).encode()
    (output / "instructions.json").write_bytes(snapshot)
    target["documents_sha256"] = sha(snapshot)


def historical_docs(root, record, row):
    directory = root / record["id"]
    project = directory / "project.json"
    if not regular(project):
        return []
    revision = row.get("sha") or row.get("base")
    work = root / record.get("baseline_run", record["id"]) / "base"
    if row["role"] == "review":
        source = (record.get("replay") or {}).get("run", record["id"])
        work = root / source / row["candidate_of"] / "work"
    elif row["role"] == "dev" and revision != record["base"]:
        work = directory / row["id"] / "work"
        if not work.is_dir():
            parent = next(
                (a for a in record["agents"] if (a.get("candidate") or {}).get("sha") == revision), None
            )
            if parent:
                work = directory / parent["id"] / "work"
    return project_docs(
        directory,
        json.loads(project.read_text()),
        record["settings"].get("ref_sha256", {}),
        work,
        revision,
        pod=bool(row.get("executor")),
        historical=True,
    )


def phase_inputs(folder, actor):
    """The app-server meter is thread cumulative, including all earlier turns."""
    result = []
    previous = actor.get("prior_usage", {})
    for step in actor.get("phases", ()):
        name = step["phase"]
        if name not in ("plan", "investigate", "conclude"):
            raise ValueError("未知的验收回合")
        path = folder / (name + ".txt")
        raw = path.read_bytes() if regular(path) else None
        if step.get("prompt_sha256") and (raw is None or sha(raw) != step["prompt_sha256"]):
            raise ValueError("验收回合输入与记录不符")
        total = step.get("usage")
        delta = None
        if total and previous is not None and all(total[k] >= previous.get(k, 0) for k in total):
            delta = {k: v - previous.get(k, 0) for k, v in total.items()}
        previous = total
        result.append(
            dict(
                phase=name,
                started=step.get("started"),
                ended=step.get("ended"),
                model=step.get("model"),
                effort=step.get("effort"),
                usage=delta,
                inputs=step.get("inputs"),
                prompt=raw.decode(errors="replace") if raw is not None else None,
            )
        )
    return result


def describe(root, record, row, actor):
    folder = root / record["id"] / row["id"]
    if row is not actor:
        folder = folder / f"p{actor['index']}"
    path = folder / "instruction.txt"
    data = path.read_bytes() if regular(path) else None
    if actor.get("instruction_sha256") and (data is None or sha(data) != actor["instruction_sha256"]):
        raise ValueError("上下文文件与会话记录不一致")
    snapshot = folder / "instructions.json"
    if actor.get("documents_sha256"):
        if not regular(snapshot) or sha(raw := snapshot.read_bytes()) != actor["documents_sha256"]:
            raise ValueError("规范文件与会话记录不一致")
        documents = json.loads(raw)
    else:
        documents = historical_docs(root, record, row)
    sources = actor.get("instruction_sources") or []
    for doc in documents:
        doc["loaded"] = any(p and p in sources for p in (doc["path"], doc.get("alias")))
    receipt = {k: actor.get(k) for k in ("model", "effort", "reported_by", "rerouted_from")}
    if not receipt["model"] and actor.get("thread") and not actor.get("executor"):
        actual = models.cli_receipt(folder, actor["thread"])
        if actual:
            receipt.update(**actual, reported_by="turn_context")
    executor = actor.get("executor", {})
    attachments = actor.get("attachment_sha256", {}) | executor.get("attachment_sha256", {})
    for path, digest in executor.get("input_sha256", {}).items():
        if path.startswith("/tests/prior/"):
            attachments[path.removeprefix("/tests/prior/")] = digest
    recovery = folder / "recovery.txt"
    return dict(
        id=actor["id"],
        role=models.role(row),
        requested=actor.get("requested"),
        actual=receipt,
        prompt=data.decode(errors="replace") if data is not None else None,
        phases=phase_inputs(folder, actor),
        sha256=sha(data) if data is not None else None,
        snapshot=bool(actor.get("documents_sha256")),
        documents=documents,
        instruction_sources=sources,
        recovery=recovery.read_text() if regular(recovery) else None,
        attachments=attachments,
        thread=actor.get("thread"),
        resumed=bool(actor.get("resumed_thread") or actor.get("resume")),
        reused=bool(actor.get("reused_candidate")),
    )
