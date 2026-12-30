"""Freeze observations separately from adjudication. Never treat a team vote as ground truth."""

import hashlib
import math
import re
from collections import Counter

from .. import feedback
from ..config import valid_id
from . import digest, read, save

TASK_FIELDS = ("base", "sha", "project_goal", "goal", "integrated", "scope", "samples")


def task_receipt(project, key, task):
    """Called by the evaluator with the *executed* task and checked-out revisions."""
    if set(task) != set(TASK_FIELDS):
        raise ValueError("评测任务字段不完整或多余")
    return dict(base=task["base"], sha=task["sha"], task_sha256=digest([project, key, task]))


def tasks_for(suite):
    return {key: {name: case[name] for name in TASK_FIELDS} for key, case in suite["cases"].items()}


def usage(row):
    data = row.get("usage") or {}
    if not {"input_tokens", "output_tokens"} <= data.keys():
        return None
    return data["input_tokens"] + data["output_tokens"]


def observation(row):
    started, ended = row.get("started"), row.get("ended")
    controlled = row.get("verdict") == "reject" and any(
        type(check.get("candidate")) is int and check["candidate"] != 0 and not check.get("incomplete")
        for check in row.get("checks", [])
    )
    return dict(
        verdict=row.get("verdict") or "uncertain",
        controlled_rejection=controlled,
        solo_verdict=None if row.get("peers") or not row.get("verdict") else row.get("assessment"),
        reused_review=row.get("reused_review"),
        tokens=usage(row),
        seconds=round(ended - started, 3) if started and ended and ended >= started else None,
        peers=[
            dict(
                verdict=p.get("verdict") or "uncertain",
                tokens=usage(p),
                model=p.get("model"),
                effort=p.get("effort"),
                focus=p.get("focus"),
                instructions=p.get("instruction_sha256"),
            )
            for p in row.get("peers", [])
        ],
    )


def freeze(root, project, output):
    cases, observations, probes = {}, {}, {}
    for directory in sorted(root.iterdir()):
        record = directory / "record.json"
        if (
            not valid_id(directory.name)
            or directory.is_symlink()
            or record.is_symlink()
            or not record.is_file()
        ):
            continue
        run = read(record)
        if run["spec"]["project"] != project or run["state"] not in (
            "completed",
            "failed",
            "drained",
            "interrupted",
        ):
            continue
        if run["id"] != directory.name:
            raise ValueError("历史目录与记录不符")
        rows = {a["id"]: a for a in run["agents"]}
        for row in run["agents"]:
            if row["role"] != "review" or not row.get("sha"):
                continue
            key = run["id"] + "/" + row["id"]
            folder = directory / row["id"]
            if key in cases or not re.fullmatch(r"[a-zA-Z0-9_-]+", row["id"]) or folder.is_symlink():
                raise ValueError("验收编号重复或无效")
            source = rows.get(row.get("candidate_of"), {})
            if source.get("candidate") and source["candidate"]["sha"] != row["sha"]:
                raise ValueError("候选提交与验收不匹配")
            if run.get("base", row["base"]) != row["base"]:
                raise ValueError("验收基线与轮次不匹配")
            for cmd in row.get("commands", []):
                if cmd.get("kind") == "verify" and cmd.get("label", "").endswith(" · candidate"):
                    info = cmd.get("executor") or {}
                    if (
                        info.get("revision", row["sha"]) != row["sha"]
                        or info.get("baseline", row["base"]) != row["base"]
                    ):
                        raise ValueError("受控测试与验收版本不匹配")
            # A replay may have no developer row. The reviewer received its own
            # goal as well as the selected delivery scope, never just the latter.
            goal = row.get("goal") or source.get("goal") or run["spec"]["goal"]
            cases[key] = dict(
                base=row["base"],
                sha=row["sha"],
                project_goal=run["spec"]["goal"],
                goal=goal,
                integrated=bool(row.get("integrated")),
                scope=row.get("delivery_scope") or [dict(goal=goal)],
                samples=row.get("samples", []),
                checks=len(row.get("checks", [])),
                passed=sum(
                    c.get("candidate") == 0 and not c.get("incomplete") for c in row.get("checks", [])
                ),
            )
            cases[key]["controlled"] = [
                cmd["results_sha256"]
                for cmd in row.get("commands", [])
                if cmd.get("results_sha256") and cmd.get("label", "").endswith(" · candidate")
            ]
            fingerprints = row.get("probe_hashes") if feedback.has_rejection(row) else None
            cases[key]["evidence"] = digest(fingerprints or {})
            observations[key] = observation(row)
            if fingerprints:
                # Only archived source is used, never command output or execution receipts.
                _, files = feedback.evidence(directory, dict(row, commands=[]))
                for name, data in files.items():
                    probes[fingerprints[name]] = data
                observations[key]["probes"] = fingerprints
    if not cases:
        raise ValueError("找不到已结束的验收")
    suite = dict(version=2, project=project, cases=cases)
    fingerprint = digest(suite)
    output.mkdir(mode=0o700)
    (output / "probes").mkdir()
    for sha, data in probes.items():
        (output / "probes" / sha).write_bytes(data)
    save(output / "suite.json", suite)
    # A test subject must not see historical verdicts, peer prompts, probes or check outcomes.
    tasks = tasks_for(suite)
    for key, task in tasks.items():
        observations[key].update(task_receipt(project, key, task))
    save(output / "tasks.json", dict(project=project, suite=fingerprint, tasks=tasks))
    save(output / "history.json", dict(suite=fingerprint, results=observations))
    save(output / "labels.json", dict(suite=fingerprint, labels={}))
    return dict(suite=fingerprint, reviews=len(cases), unique_files=len(probes))


def load_suite(root, report=None):
    suite = read(root / "suite.json")
    data = read(report or root / "history.json")
    if data["suite"] != digest(suite) or data["results"].keys() != suite["cases"].keys():
        raise ValueError("评测集版本或样本集合不一致")
    if suite["version"] == 2:
        tasks = tasks_for(suite)
        expected = dict(project=suite["project"], suite=data["suite"], tasks=tasks)
        if digest(read(root / "tasks.json")) != digest(expected):
            raise ValueError("盲测任务与冻结的评测集不一致")
        for key, task in tasks.items():
            row = data["results"][key]
            proof = task_receipt(suite["project"], key, task)
            if any(row.get(k) != v for k, v in proof.items()) or any(
                digest(row[k]) != digest(task[k]) for k in row.keys() & task.keys()
            ):
                raise ValueError(f"{key} 试验的实际版本或任务摘要不符")
    elif suite["version"] != 1 or report:
        raise ValueError("评测集缺少逐项任务回执，请从历史记录重新冻结")
    if not report and any(
        digest(data["results"][k].get("probes", {})) != case["evidence"]
        for k, case in suite["cases"].items()
    ):
        raise ValueError("历史反例清单与评测集不一致")
    return suite, data


def ratio(value, total):
    return round(value / total, 5) if total else None


def prefix(data, first):
    """Keep the ordered votes that actually occurred. Never invent elapsed times."""
    if first < 1:
        raise ValueError("至少保留一名验收人")
    results = {}
    for key, row in data["results"].items():
        peers = row.get("peers", [])
        if len(peers) <= first:
            results[key] = row
            continue
        selected = peers[:first]

        def decision(votes):
            if any(p["verdict"] == "reject" for p in votes):
                return "reject"
            return "pass" if all(p["verdict"] == "pass" for p in votes) else "uncertain"

        # A fixed check or interruption can override the votes. In that case
        # removing a peer does not give us a new team verdict.
        verdict = decision(selected) if decision(peers) == row["verdict"] else "uncertain"
        if row.get("controlled_rejection") and row["verdict"] == "reject":
            verdict = "reject"
        tokens = [p.get("tokens") for p in selected]
        results[key] = dict(
            row,
            peers=selected,
            verdict=verdict,
            seconds=None,
            tokens=sum(tokens) if None not in tokens else None,
        )
    return dict(suite=data["suite"], results=results, first=first)


def score(root, *, report=None, labels=None, first=None):
    suite, data = load_suite(root, report)
    if suite["version"] != 2:
        raise ValueError("旧版评测缺少任务回执，请从历史记录重新冻结")
    if first is not None:
        data = prefix(data, first)
    outcomes = data["results"]
    truth = read(labels or root / "labels.json")
    if truth["suite"] != data["suite"] or truth["labels"].keys() - outcomes.keys():
        raise ValueError("标注不属于这份评测集")
    totals, costs, measured = Counter(), Counter(), Counter()
    trial = digest(data)
    extras = {}
    by_source = Counter()
    cohorts = {}
    pairs = []
    for key, result in outcomes.items():
        case = suite["cases"][key]
        verdict = result["verdict"]
        peers = result.get("peers", [])
        if any(p["verdict"] not in ("pass", "reject", "uncertain") for p in [result, *peers]):
            raise ValueError("无效的裁决")
        totals[verdict] += 1
        mode = "integrated" if case["integrated"] else "targeted"
        if result.get("reused_review"):
            mode = "integrated_with_reuse"
        group = cohorts.setdefault(mode, Counter())
        group[verdict] += 1
        for field in ("tokens", "seconds"):
            n = result.get(field)
            if n is None:
                totals["missing_" + field] += 1
            elif type(n) not in (float, int) or not math.isfinite(n) or n < 0:
                raise ValueError("计量值无效")
            else:
                costs[field] += n
        if case["integrated"] and verdict == "reject":
            targeted = [
                k
                for k, c in suite["cases"].items()
                if not c["integrated"]
                and k.partition("/")[0] == key.partition("/")[0]
                and c["base"] == case["base"]
                and c["sha"] == case["sha"]
                and outcomes[k]["verdict"] == "pass"
            ]
            if targeted:
                pairs.append(dict(integrated=key, targeted=targeted))
        label = truth["labels"].get(key)
        defects = set()
        if label is not None:
            for field in ("tokens", "seconds"):
                if result.get(field) is None:
                    measured["missing_" + field] += 1
                else:
                    measured[field] += result[field]
            if (
                not isinstance(label.get("evidence"), str)
                or not label["evidence"].strip()
                or not isinstance(label["defects"], list)
                or not all(isinstance(d, str) and d.strip() for d in label["defects"])
                or len(set(label["defects"])) != len(label["defects"])
            ):
                raise ValueError("标注需要独立证据及不重复的缺陷编号")
            defects = set(label["defects"])
            totals["defective" if defects else "clean"] += 1
            totals["defects"] += len(defects)
            group["defects"] += len(defects)
            totals["false_pass"] += bool(defects) and verdict == "pass"
            totals["false_reject"] += not defects and verdict == "reject"
            totals["abstained"] += verdict == "uncertain"
        mappings = label.get("matches", {}).get(trial, {}) if label else {}
        # A controlled failure can end a check before any reviewer starts.
        # A solo session writes its assessment on the row, outside peers.
        controlled = result.get("controlled_rejection", False)
        solo = result.get("solo_verdict")
        if (
            type(controlled) is not bool
            or (controlled and verdict != "reject")
            or (solo is not None and (peers or solo not in ("pass", "reject", "uncertain")))
        ):
            raise ValueError("退回来源与裁决不符")
        sources = []
        if controlled:
            sources.append("controlled")
        if not peers and (solo == "reject" or (solo is None and not controlled and verdict == "reject")):
            sources.append("solo")
        if mappings.keys() - set(sources) - {str(i + 1) for i in range(len(peers))}:
            raise ValueError("发现对应的验收人或退回来源不存在")
        if (
            label is not None
            and defects
            and (sources or any(p["verdict"] == "reject" for p in peers))
            and trial not in label.get("matches", {})
        ):
            raise ValueError("需核对本次评测发现的缺陷，不能直接沿用旧评测的归因")
        found = set()
        for source in sources:
            matches = set(mappings.get(source, []))
            if matches - defects or verdict != "reject":
                raise ValueError("发现与标注或退回来源不匹配")
            by_source[source] += len(matches - found)
            found.update(matches)
        for index, peer in enumerate(peers, 1):
            stat = extras.setdefault(index, Counter())
            stat["reviews"] += 1
            stat["first_rejection"] += peer["verdict"] == "reject" and all(
                p["verdict"] == "pass" for p in peers[: index - 1]
            )
            if label is not None:
                # A human maps observed findings to confirmed defects for THIS trial.
                matches = set(mappings.get(str(index), []))
                if matches - defects or (matches and peer["verdict"] != "reject"):
                    raise ValueError("发现与标注或验收人不匹配")
                stat["extra_defects"] += len(matches - found)
                by_source["peers"] += len(matches - found)
                found.update(matches)
        if label is not None:
            totals["found"] += len(found)
            group["found"] += len(found)
    return dict(
        project=suite["project"],
        suite=data["suite"],
        trial=trial,
        first=first,
        reviews=len(outcomes),
        labeled=totals["defective"] + totals["clean"],
        counts=dict(totals),
        costs={
            k: round(costs[k], 3) if not totals["missing_" + k] else None for k in ("tokens", "seconds")
        },
        by_position=extras,
        found_by_source=by_source,
        cohorts=cohorts,
        targeted_pass_integrated_reject=pairs,
        detection=ratio(totals["found"], totals["defects"]),
        false_release=ratio(totals["false_pass"], totals["defective"]),
        false_rejection=ratio(totals["false_reject"], totals["clean"]),
        per_finding={
            k: ratio(measured[k], totals["found"]) if not measured["missing_" + k] else None
            for k in ("seconds", "tokens")
        },
    )


def regression(root, key, name, template, target, property_text, *, before=None):
    """Render a project-owned template as a draft. No executable hooks or source checkout."""
    suite, history = load_suite(root)
    case = suite["cases"][key]
    sha = history["results"][key]["probes"][name]
    if not re.fullmatch("[0-9a-f]{64}", sha) or not property_text.strip():
        raise ValueError("反例摘要或性质无效")
    path = root / "probes" / sha
    if path.is_symlink() or not path.is_file() or path.stat().st_size > feedback.PROBE_BYTES:
        raise ValueError("反例文件无效")
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != sha:
        raise ValueError("反例摘要已改变")
    source = raw.decode()
    text = template.read_text()
    if text.count("{{probe}}") != 1 or (before is not None and source.count(before) != 1):
        raise ValueError("模板或截断标记必须唯一")
    draft = text.replace("{{probe}}", source.split(before)[0] if before else source)
    target.mkdir(mode=0o700)
    (target / template.name).write_text(draft)
    save(
        target / "provenance.json",
        dict(
            suite=history["suite"],
            case=key,
            base=case["base"],
            sha=case["sha"],
            probe=name,
            probe_sha256=sha,
            property=property_text,
            draft_sha256=hashlib.sha256(draft.encode()).hexdigest(),
            samples=case["samples"],
            status="draft",
        ),
    )
    return dict(draft=str(target / template.name), sha256=sha)
