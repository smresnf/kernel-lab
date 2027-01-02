"""Read-only views of native receipts. No copy of task state is maintained here."""

import time
from collections import Counter, defaultdict

from . import context, delivery, feedback, review_findings, reviews


def integration_options(records, versions, checks, accepted):
    """Project exact checked versions and shared paths, without ranking or selecting work."""
    record = records[0]
    published = (delivery.latest(record) or {}).get("sources", [])
    included = feedback.covered_versions(versions, published)
    candidates = [key for key in accepted if key not in included]
    if not candidates:
        return {}

    # An integration rejection alone is never a rejection of each member.
    rows = record["agents"]
    roots = feedback.design_roots(records)
    rejected = Counter(
        roots[a["candidate_of"]]
        for past in records
        for a in past["agents"]
        if a["role"] == "review" and a.get("candidate_of") in roots and feedback.has_rejection(a)
    )
    options = {}
    owners = defaultdict(list)
    for key in [*published, *candidates]:
        candidate = versions.get(key, {}).get("candidate") or {}
        paths = candidate.get("files", [])
        for path in paths:
            owners[path].append(key)
        if key in included:
            continue
        entry = dict(files=len(paths), stat=candidate.get("stat"), prior_rejections=rejected[roots[key]])
        if len(paths) >= 120 or "files" not in candidate:
            entry["paths_incomplete"] = True
        if ended := checks[key].get("ended"):
            entry["ready_seconds"] = max(0, int(time.time() - ended))
        options[key] = entry

    shared = [
        dict(path=p[:200], versions=keys)
        for p, keys in owners.items()
        if len(keys) > 1 and any(key in options for key in keys)
    ]
    groups = []
    for merged in rows:
        if merged["role"] != "integration" or not merged.get("candidate"):
            continue
        keys = merged["sources"]
        if not options.keys() & set(keys):
            continue
        review = checks.get(merged["id"])
        if not review:
            continue
        group = dict(
            id=merged["id"],
            sources=keys,
            review=review["id"],
            result=review.get("verdict") or review["state"],
        )
        if feedback.has_rejection(review):
            group["reported_failures"] = sorted(
                {
                    item["source"]
                    for item in review_findings.reported(review)
                    if item.get("source") in keys
                    and item["candidate"] == "fail"
                    and item["scope"] in ("goal", "direct_impact")
                }
            )
        groups.append(group)
    return dict(
        integration_candidates=options,
        shared_paths=shared[:10],
        shared_path_count=len(shared),
        combinations=groups[-6:],
    )


class Progress:
    def __init__(self, run, jobs):
        self.lab_run = run
        self.jobs = jobs
        self.previous = feedback.previous_status(run.prior, run.lab.records)
        prior = feedback.rounds(run.prior, run.lab.records)
        self.delivery = next(
            (
                old
                for old in prior
                if old.get("integration")
                and any(
                    a["id"] == old["integration"] and a["candidate"]["sha"] == run.data["base"]
                    for a in old["agents"]
                )
            ),
            None,
        )

    @property
    def unfinished(self):
        return self.history_view()[0]

    def history_view(self):
        """Also expose the last saved version when the next turn lost its Pod."""
        r = self.lab_run
        saved, related = feedback.carryover(feedback.rounds(r.data, r.lab.records))
        current = self.latest()

        def resumable(dev):
            last = current.get(dev["lane"])
            if not last or last["state"] in ("failed", "timeout", "interrupted"):
                return True
            # A completed turn without a patch advances the conversation, not the revision.
            return last["state"] == "completed" and not last.get("candidate") and last is not dev

        active = {lane for lane, job in self.jobs.items() if not job.done()}
        return {
            key: (record, dev, review)
            for key, (record, dev, review) in saved.items()
            if dev["lane"] not in active and resumable(dev)
        }, related

    def latest(self):
        return {a["lane"]: a for a in self.lab_run.data["agents"] if a["role"] in ("dev", "integration")}

    def lookup(self, task):
        for a in reversed(self.lab_run.data["agents"]):
            if a["role"] in ("dev", "integration") and a["id"] == task:
                return a
        raise ValueError("未找到本轮任务")

    def review(self, a, record=None):
        rows = record["agents"] if record else self.lab_run.data["agents"]
        return next((v for v in reversed(rows) if v.get("candidate_of") == a["id"]), None)

    def repair_cost(self, task):
        if task["role"] != "dev":
            return {}
        r = self.lab_run
        history = feedback.repair_history(feedback.rounds(r.data, r.lab.records), task["lane"])
        if not history:
            return {}
        return {
            "repair": {
                "attempts": history["attempts"],
                "rejections": history["rejections"],
                "noncached_tokens": history["noncached_tokens"],
                "seconds": {role: costs["seconds"] for role, costs in history["stages"].items()},
                "file_counts": history["file_counts"],
            }
        }

    def brief(self, a, record=None):
        v = self.review(a, record)
        data = {
            k: a[k]
            for k in (
                "id",
                "role",
                "state",
                "sources",
                "covers",
                "goal",
                "error",
                "redispatchable",
                "redesigned_from",
                "reviewers",
            )
            if k in a
        }
        if feedback.fresh_start(a):
            data["redispatchable"] = True
        data["running"] = not record and a["lane"] in self.jobs and not self.jobs[a["lane"]].done()
        if record:
            data["run"] = record["id"]
        for field in ("goal", "error"):
            if field in data:
                data[field] = data[field][:200]
        if a["role"] == "dev":
            data["attempt"] = a["attempt"]
            data.update(self.repair_cost(a))
        if candidate := a.get("candidate"):
            data["sha"] = candidate["sha"]
        if v:
            data["review"] = {k: v[k] for k in ("id", "state", "verdict", "reviewers") if k in v}
            if counts := review_findings.summary(v):
                data["review"]["observations"] = counts
            if v.get("verdict") in ("reject", "uncertain") or v.get("error"):
                data["review"]["summary"] = (v.get("error") or v.get("answer", ""))[:200]
            if v.get("verdict") == "pass" and a["role"] == "dev":
                if v.get("ended") and not record:
                    data["ready_seconds"] = max(0, int(time.time() - v["ended"]))
                related = feedback.rejected_integrations(record or self.lab_run.data).get(a["id"], [])
                if related:
                    data["integration_rejections"] = [item["id"] for item, _ in related]
        return data

    def describe(self, a, details=False, record=None):
        data = self.brief(a, record)
        candidate = a.get("candidate")
        if candidate:
            data.update(stat=candidate["stat"], files=candidate["files"][:20])
        if not details:
            return data
        r = self.lab_run
        for field in ("goal", "error", "port"):
            if field in a:
                data[field] = a[field]
        if a["role"] == "dev":

            def measure(origin, dev):
                path = r.lab.root / origin["id"] / dev["id"] / "work"
                return context.change_scope(path, origin["base"], dev["candidate"]["sha"])

            if candidate:
                data["changes"] = measure(record or r.data, a)
            if history := feedback.repair_history(
                feedback.rounds(r.data, r.lab.records), a["lane"], details=True, measure=measure
            ):
                data["repair_history"] = history
        data["report"] = a.get("answer", "")[:3000]
        if v := self.review(a, record):
            data["review"].update(
                {k: v.get(k) for k in ("sha", "error", "checks", "answer", "reproduction")}
            )
            if observations := review_findings.reported(v):
                data["review"]["counterexamples"] = observations
            if v.get("peers") and not v.get("controlled_failure"):
                data["review"]["peers"] = feedback.peer_reports(v, details=True)
        if data.get("integration_rejections"):
            joint = feedback.rejected_integrations(record or r.data)[a["id"]]
            data["integration_rejections"] = [
                dict(
                    integration=item["id"],
                    sources=item["sources"],
                    review=report["id"],
                    sha=report.get("sha"),
                    reproduction=report.get("reproduction", "")[:6000],
                    **(
                        {"peers": feedback.peer_reports(report, details=True)}
                        if report.get("peers") and not report.get("controlled_failure")
                        else {"summary": report.get("answer", "")[:500]}
                    ),
                )
                for item, report in joint
            ]
        if candidate:
            folder = r.lab.root / record["id"] if record else r.directory
            with (folder / a["id"] / "change.patch").open("rb") as f:
                data["diff"] = f.read(24000).decode(errors="replace")
        return data

    def resolve(self, task):
        """Continuations require an exact durable version, never a superseded attempt."""
        if not isinstance(task, str):
            raise ValueError("需要任务编号")
        if saved := self.unfinished.get(task):
            return saved
        dev = self.lookup(task)
        if self.latest()[dev["lane"]] is not dev:
            raise ValueError("请指定最新版本的完整编号")
        if dev["lane"] in self.jobs and not self.jobs[dev["lane"]].done():
            raise ValueError("该任务正在执行或验收")
        return None, dev, self.review(dev)

    def inspect(self, task):
        if saved := self.unfinished.get(task):
            old, dev, _ = saved
            return self.describe(dev, True, old)
        if self.delivery and task == self.delivery["integration"]:
            delivered = next(a for a in self.delivery["agents"] if a["id"] == task)
            return self.describe(delivered, True, self.delivery)
        return self.describe(self.lookup(task), True)

    def delivery_view(self, latest):
        """Describe the scope of each approved combination without choosing one."""
        run = self.lab_run
        rows = run.data["agents"]
        ready = [
            a
            for a in rows
            if run.delivery.approved(run.data, a) and run.delivery.extends_tip(run.data, a)
        ]
        coverage = {}
        versions = {a["id"]: a for a in rows if a["role"] == "dev"}
        checks = {a["candidate_of"]: a for a in rows if a["role"] == "review"}
        accepted = [
            a["id"] for a in latest.values() if reviews.accepted(run.data, a, checks.get(a["id"]))
        ]
        for item in ready:
            included = feedback.covered_versions(versions, item["sources"])
            coverage[item["id"]] = dict(
                includes=[key for key in versions if key in included],
                accepted_not_included=[key for key in accepted if key not in included],
            )
        return dict(
            deliverable=list(coverage),
            delivery_coverage=coverage,
            published=delivery.latest(run.data),
            **integration_options(
                list(feedback.rounds(run.data, run.lab.records)), versions, checks, accepted
            ),
        )

    def update(self, lanes, available):
        finished = []
        latest = self.latest()
        for lane in lanes:
            task = latest[lane]
            result = self.review(task) or task
            observations = review_findings.summary(result)
            finished.append(
                dict(
                    task=task["id"],
                    candidate=bool(task.get("candidate")),
                    state=result["state"],
                    verdict=result.get("verdict"),
                    error=(result.get("error") or "")[:240],
                    **self.repair_cost(task),
                    **(dict(observations=observations) if observations else {}),
                )
            )
        return dict(
            finished=finished,
            active=[latest[k]["id"] for k, t in self.jobs.items() if not t.done()],
            available=available,
            **self.delivery_view(latest),
            remaining_seconds=self.lab_run.remaining_seconds,
        )

    def status(self, available):
        r = self.lab_run
        latest = self.latest()
        usage = [a.get("usage") or {} for a in r.data["agents"]]
        pending, related = self.history_view()
        return dict(
            **self.previous,
            **feedback.decision_evidence(feedback.rounds(r.data, r.lab.records)),
            elapsed_seconds=max(0, int(time.time() - r.data["created"])),
            tokens=sum(u.get("input_tokens", 0) + u.get("output_tokens", 0) for u in usage),
            cached_input_tokens=sum(u.get("cached_input_tokens", 0) for u in usage),
            rework_count=sum(
                a["role"] == "dev" and a.get("attempt", 1) > 1 and not a.get("reused_candidate")
                for a in r.data["agents"]
            ),
            tasks=[self.brief(a) for a in latest.values()],
            **self.delivery_view(latest),
            unfinished=[
                self.brief(dev, record=old)
                for key, (old, dev, _) in pending.items()
                if key not in related
            ],
            related_versions=[
                dict(id=key, related_to=target, verdict=(pending[key][2] or {}).get("verdict"))
                for key, target in related.items()
                if key in pending
            ],
            previous_delivery=self.delivery["integration"] if self.delivery else None,
            delivery_base=r.data.get("delivery_base"),
            available=available,
            remaining_seconds=r.remaining_seconds,
        )
