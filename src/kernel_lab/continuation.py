"""Restore a selected version and its own session, patches and rejection evidence."""

import asyncio
import shutil

from . import appserver, delivery, feedback, repo, samples
from .records import now


def read_history(run, dev):
    history = []
    for ref in dev.get("feedback", []):
        record = run.lab.records[ref["run"]]
        review = next((a for a in record["agents"] if a["id"] == ref["review"]), None)
        if not feedback.has_rejection(review) or review["sha"] != ref["sha"]:
            raise ValueError("退回记录已改变")
        evidence = feedback.evidence(run.lab.root / record["id"], review)
        if evidence[0]["files"] != ref["files"]:
            raise ValueError("反例文件已改变")
        history.append(evidence)
    return history


def prepare_development(run, row, dev, review, previous, *, redesign=None):
    """Restore a private development checkout and its evidence from the same attempt."""
    parent = run.base
    if redesign:
        previous, dev, review = redesign
        if row.get("sources"):
            row["sources_run"] = dev.get("sources_run", previous["id"])
    elif dev and dev.get("redesigned_from"):
        row["redesigned_from"] = dev["redesigned_from"]
    if dev and dev.get("covers"):
        row["covers"] = dev["covers"]
    refs = list(dev.get("feedback", [])) if dev else []
    history = run.history[row["lane"]]
    if dev and not history:
        history.extend(read_history(run, dev))

    def append_rejection(directory, rejection):
        if any(x["run"] == directory.name and x["review"] == rejection["id"] for x in refs):
            return
        evidence = feedback.evidence(directory, rejection)
        history.append(evidence)
        item, _ = evidence
        refs.append(
            dict(run=directory.name, review=rejection["id"], sha=item["sha"], files=item["files"])
        )

    # Pick up the original probes along with the selected patches, including
    # older handoffs that only stored the report in the goal.
    source = dev or row
    inherited = [source.get("samples", [])]
    if source.get("sources") and not dev:
        inherited.extend(run.candidate(key).get("samples", []) for key in source["sources"])
    if manifest := samples.combine(*inherited):
        row["samples"] = manifest
    if source.get("sources") and not any(item.get("integrated") for item, _ in history):
        record = (
            run.lab.records[source["sources_run"]] if source.get("sources_run") else previous or run.data
        )
        before = source.get("started", float("inf"))
        for combined in feedback.joint_rejections(record, source["sources"], before=before):
            append_rejection(run.lab.root / record["id"], combined)
    if dev:
        origin = run.lab.root / previous["id"] if previous else run.directory
        if dev.get("candidate"):
            original = origin / dev["id"] / "work"
            sha = dev["candidate"]["sha"]
            if repo.revision(original) != sha or (review and review.get("sha", sha) != sha):
                raise ValueError("退回版本与 Git 提交不一致")
        # A passed single task keeps its own Git parent and thread. The joint
        # rejection belongs to the merged SHA, never to its individual parent.
        if review and review.get("verdict") == "pass":
            joined = feedback.rejected_integrations(previous or run.data)
            for merged, rejection in joined.get(dev["id"], []):
                if merged["candidate"]["sha"] != rejection.get("sha"):
                    raise ValueError("整合反例与提交不匹配")
                append_rejection(origin, rejection)
        if feedback.has_rejection(review):
            if review.get("sha") != dev["candidate"]["sha"]:
                raise ValueError("退回记录与候选提交不匹配")
            append_rejection(origin, review)
    # A redesign inherits only evidence. The checkout, workspace and thread are fresh.
    if dev and not redesign:
        if previous:
            row["continued_task"] = dict(run=origin.name, task=dev["id"])
        if dev.get("sources"):
            row["sources_run"] = dev.get("sources_run", origin.name)
        if dev.get("candidate"):
            parent = original
        elif not previous and not feedback.fresh_start(dev):
            parent = run.parents[dev["id"]]
        if feedback.fresh_start(dev):
            row["restarted_from"] = dev["id"]
        elif previous and not previous["settings"].get("persistent_threads"):
            if run.coordinator:
                raise ValueError("原开发线程没有持久化，不能恢复")
            row.update(recovered_from=dev["thread"], previous_report=dev["answer"])
        else:
            if not dev.get("thread"):
                raise ValueError("缺少原开发线程")
            archive, prior_usage = feedback.thread_cursor(
                feedback.rounds(run.data, run.lab.records), dev
            )
            if archive != run.data["id"] and run.project.pod_development:
                appserver.restore_thread(
                    run.lab.root / archive / "threads", run.directory / "threads", dev["thread"]
                )
            row.update(resume=dev["thread"], prior_usage=prior_usage)
    run.parents[row["id"]] = parent
    row.update(base=repo.revision(parent), feedback=refs)


def carry(run, row, previous, dev, target):
    original = run.lab.root / previous["id"] / dev["id"]
    sha = dev["candidate"]["sha"]
    target.mkdir(exist_ok=True)
    candidate, conflicts = run.delivery.transplant(
        original, previous["base"], sha, run.base, target, run.mounts
    )
    row["port"] = dict(original=sha, baseline=run.data["base"], conflicts=conflicts)
    return candidate


def prepare_port(run, row):
    link = row["continued_task"]
    previous = run.lab.records[link["run"]]
    if previous["base"] == run.data["base"]:
        return
    dev = next(a for a in previous["agents"] if a["id"] == link["task"])
    parent = run.base
    if dev.get("candidate"):
        target = run.directory / row["id"] / "carry"
        if candidate := carry(run, row, previous, dev, target):
            parent = target / "work"
            repo.compact(parent, candidate["sha"], run.base)
    run.parents[row["id"]] = parent
    row["base"] = repo.revision(parent)


async def import_candidate(run, previous, dev, review):
    """Recheck an inherited change, independently and on the current delivery."""
    lane = dev["lane"]
    run.history[lane] = []
    origin = run.lab.root / previous["id"] / dev["id"]
    target = run.directory / dev["id"]
    target.mkdir()

    def checkout():
        if run.data["base"] != previous["base"]:
            candidate = carry(run, row, previous, dev, target)
            if row["port"]["conflicts"]:
                raise ValueError("与交付基线有冲突，请用 retry 恢复原线程解决冲突")
            if not candidate:
                raise ValueError("修改已包含在交付基线中，没有新增改动")
            return candidate
        repo.branch(origin / "work", target / "work")
        if repo.revision(target / "work") != dev["candidate"]["sha"]:
            raise ValueError("复验提交与历史记录不一致")
        candidate = repo.describe(
            target / "work", run.data["base"], dev["candidate"]["sha"], target / "change.patch"
        )
        if (target / "change.patch").read_bytes() != (origin / "change.patch").read_bytes():
            raise ValueError("复验补丁与历史记录不一致")
        return candidate

    row = dict(id=dev["id"], lane=lane)
    try:
        candidate = await asyncio.to_thread(checkout)
        await asyncio.to_thread(repo.compact, target / "work", candidate["sha"], run.base)
        prepare_development(run, row, dev, review, previous)
    except Exception:
        await asyncio.to_thread(shutil.rmtree, target, ignore_errors=True)
        raise
    for key in ("role", "attempt", "goal", "sources", "thread", "answer", "base"):
        if key in dev:
            row[key] = dev[key]
    if row.get("port"):
        row["base"] = run.data["base"]
    row.pop("resume", None)
    row["total_usage"] = row.pop("prior_usage")
    row.update(
        name=f"沿用提交 {dev['id']}",
        reused_candidate=True,
        candidate=candidate,
        commands=[],
        state="completed",
        ended=now(),
    )
    run.data["agents"].append(row)
    return row


def attachments(run, row, history):
    files = feedback.attachments(history)
    if row.get("port", {}).get("conflicts"):
        folder = run.directory / row["id"] / "carry"
        for name in ("previous-candidate.patch", "merge-preview.patch"):
            if (folder / name).is_file():
                files[name] = (folder / name).read_bytes()
    directory = run.lab.root / row["sources_run"] if row.get("sources_run") else run.source
    for source in row.get("sources", []):
        path = directory / source
        if directory == run.source:
            patch = (path / "change.patch").read_bytes()
        else:
            archived = run.lab.records[directory.name]
            candidate = next(a for a in archived["agents"] if a["id"] == source)
            patch = delivery.verified_patch(path, archived["base"], candidate["candidate"]["sha"])
        files[source + ".patch"] = patch
    return files
