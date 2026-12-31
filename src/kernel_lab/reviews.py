"""Project review sizes, independent receipts and reuse for an identical integration."""


def minimum(record, integrated):
    if not record.get("settings", {}).get("parallel_review"):
        return 1
    return 3 if integrated else 2


def team_size(record, requested=None, *, integrated=False, limit=64, defer=False):
    """Zero may defer a submission. It cannot count as a completed review."""
    floor = minimum(record, integrated)
    if requested is None:
        return floor
    maximum = max(floor, limit) if floor > 1 else 1
    if type(requested) is int and (floor <= requested <= maximum or (defer and requested == 0)):
        return requested
    raise ValueError(f"本项目此次验收需要 {floor} 至 {maximum} 人，留空按项目默认配置")


def _controlled(review, scope, record=None, *, ordinary_only=False):
    # Only the candidate command carries the digest distributed to the peers.
    checks = review.get("checks", [])
    commands = [
        c for c in review.get("commands", []) if c.get("kind") == "verify" and c.get("results_sha256")
    ]
    if len(checks) != 1 or len(commands) != 1:
        return None
    check, command = checks[0], commands[0]
    info = command.get("executor") or {}
    live = command.get("live_checks")
    # A live failure leaves a completed ordinary receipt. It can supply only
    # those stages to a later attempt, never a passing verdict.
    if not (ordinary_only and live) and (
        check.get("incomplete")
        or check.get("candidate") != 0
        or command.get("state") != "completed"
        or command.get("exit") != 0
        or command.get("timeout")
    ):
        return None
    if (
        live
        and not ordinary_only
        and (
            live.get("exit") != 0
            or live.get("timeout")
            or not live.get("stages")
            or any(step.get("exit") != 0 for step in live["stages"])
            or not live.get("uid")
            or live["uid"] != (review.get("executor") or {}).get("uid")
        )
    ):
        return None
    if (
        check.get("base") != 0
        or command.get("scope") != scope
        or any(stage.get("exit") != 0 for stage in command.get("stages", []))
        or not info.get("readonly")
        or info.get("revision") != review.get("sha")
        or info.get("baseline") != review.get("base")
        or not info.get("input_sha256", {}).get("/tests/change.patch")
    ):
        return None
    if record and "reused_check" in command:
        # A model can have failed after the original controlled command succeeded.
        # Only that command, never the original team's verdict, is the source.
        link = command["reused_check"]
        if not isinstance(link, dict):
            return None
        source = next((a for a in record["agents"] if a["id"] == link.get("review")), None)
        if not source or source.get("role") != "review":
            return None
        original = _controlled(source, scope, ordinary_only=True)
        if (
            not original
            or "reused_check" in original
            or original["id"] != link.get("command")
            or not link.get("key")
            or original.get("check_key") != link["key"]
            or bool(original.get("live_checks")) != bool(live)
            or (live and live["uid"] == info.get("uid"))
            or not info.get("uid")
            or any(
                original["executor"].get(k) != info.get(k)
                for k in ("uid", "revision", "baseline", "image", "input_sha256")
            )
            or any(
                original.get(k) != command.get(k)
                for k in (
                    "check_key",
                    "results_sha256",
                    "stages",
                    "test_lanes",
                    "artifact",
                    "build_snapshot",
                )
            )
        ):
            return None
    return command


def _passed(review, command, count):
    peers = review.get("peers", [])
    if len(peers) != count or review.get("state") != "completed" or review.get("verdict") != "pass":
        return False
    successful = {
        (c.get("peer"), c.get("sandbox"))
        for c in review["commands"]
        if c.get("kind") == "pod" and c.get("state") == "completed" and c.get("exit") == 0
    }
    for peer in peers:
        pod = peer.get("executor") or {}
        if (
            peer.get("state") != "completed"
            or peer.get("verdict") != "pass"
            or not peer.get("id")
            or not pod.get("sandbox")
            or (peer["id"], pod["sandbox"]) not in successful
            or not pod.get("uid")
            or not pod.get("readonly")
            or pod.get("revision") != review["sha"]
            or pod.get("baseline") != review["base"]
            or pod.get("input_sha256", {}).get("/tests/results.json") != command["results_sha256"]
            or (command.get("live_checks") and not pod["input_sha256"].get("/tests/live-results.json"))
        ):
            return False
    return len({p["id"] for p in peers}) == len({p["executor"]["uid"] for p in peers}) == count


def accepted(record, dev, review):
    """Check the selected version, including any explicitly requested independent votes."""
    if not (
        dev["role"] == "dev"
        and dev["state"] == "completed"
        and dev.get("candidate")
        and review
        and review["state"] == "completed"
        and review.get("verdict") == "pass"
        and dev["candidate"]["sha"] == review.get("sha")
    ):
        return False
    if "reviewers" not in review:
        return True
    try:
        count = team_size(record, review["reviewers"])
    except ValueError:
        return False
    if count == 1:
        return True
    command = _controlled(review, "targeted", record)
    return bool(command and _passed(review, command, count))


def single_source(record, review):
    """Resolve the exact submitted version, never a lane's latest attempt."""
    if not review.get("integrated") or not review.get("sha") or review.get("base") != record["base"]:
        return None
    by_id = {a["id"]: a for a in record["agents"]}
    merged = by_id.get(review["candidate_of"], {})
    sources = merged.get("sources", [])
    if len(sources) != 1 or merged.get("role") != "integration" or merged.get("state") != "completed":
        return None
    source = by_id.get(sources[0], {})
    if (
        source.get("role") != "dev"
        or source.get("state") != "completed"
        or (source.get("candidate") or {}).get("sha") != review["sha"]
        or (merged.get("candidate") or {}).get("sha") != review["sha"]
    ):
        return None
    return source


def reusable(record, review):
    """Called after the full check and again at publication. Never follow historical links."""
    if (
        record.get("replay")
        or "reviewers" in review
        or not record.get("settings", {}).get("parallel_review")
    ):
        return None
    source = single_source(record, review)
    if not source:
        return None
    prior = next((a for a in reversed(record["agents"]) if a.get("candidate_of") == source["id"]), None)
    if (
        not prior
        or prior.get("role") != "review"
        or prior.get("reviewers", 2) != 2
        or prior.get("integrated")
        or not prior.get("id")
        or prior.get("sha") != review["sha"]
        or prior.get("base") != review["base"]
        or prior.get("goal") != source.get("goal")
    ):
        return None
    targeted = _controlled(prior, "targeted", record)
    full = _controlled(review, "full", record)
    if not targeted or not full or not _passed(prior, targeted, 2):
        return None
    if targeted.get("review_inputs_changed") or full.get("review_inputs_changed"):
        return None
    if any(targeted.get(k) != full.get(k) for k in ("command", "artifact", "test_lanes", "stages")):
        return None
    if any(targeted["executor"].get(k) != full["executor"].get(k) for k in ("input_sha256", "image")):
        return None
    saved, restored = targeted.get("build_snapshot"), full.get("build_snapshot")
    if saved or restored:
        if not (saved and saved.get("key") and saved.get("sha256") and saved.get("mode") == "saved"):
            return None
        if restored != dict(saved, mode="restored"):
            return None
    return prior


def coverage(prior):
    """Only facts from a matching controlled run and a small index of scenario names."""
    command = _controlled(prior, "targeted")
    return dict(
        review=prior["id"],
        revision=prior["sha"],
        baseline=prior["base"],
        command=command["id"],
        **({"reused_check": command["reused_check"]} if command.get("reused_check") else {}),
        results_sha256=command["results_sha256"],
        comparisons=command.get("comparisons", []),
        probes=[
            dict(
                peer=p["id"],
                scenarios=p.get("scenarios", []),
                files=sorted(p.get("archive", {}).get("files", {})),
            )
            for p in prior["peers"]
        ],
    )


def measured(review, peer):
    """Only the owner's controlled probe can establish a new phased pass."""
    steps = peer.get("phases") or []
    if len(steps) != 3:
        return False
    pod = peer.get("executor") or {}
    start = steps[1].get("first_command")
    stop = steps[2].get("first_command")
    if not start or not stop:
        return False
    for cmd in review["commands"]:
        if not (
            cmd.get("peer") == peer["id"]
            and cmd.get("sandbox") == pod.get("sandbox")
            and cmd.get("kind") == "pod"
            and cmd.get("state") == "completed"
            and cmd.get("exit") == 0
            and start <= cmd["id"] < stop
        ):
            continue
        if (
            cmd.get("measurement")
            and cmd.get("turn") == steps[1].get("turn")
            and cmd.get("uid") == pod.get("uid")
            and cmd.get("revision") == review["sha"]
        ):
            return True
    return False


def _phased(review, command, *, published=False):
    """Require each final opinion to refer to the tested library and the completed check."""
    flow = review["pipeline"]
    artifact = command.get("artifact") or {}
    if (
        not flow.get("checked")
        or flow.get("aborted")
        or not artifact.get("sha256")
        or not artifact.get("path")
        or flow.get("artifact") != artifact
    ):
        return False
    path = "/tests/artifacts/" + artifact["path"]
    for peer in review["peers"]:
        pod = peer["executor"]
        steps = peer.get("phases", ())
        if (
            pod["uid"] == command["executor"]["uid"]
            or pod["input_sha256"].get(path) != artifact["sha256"]
            or [item.get("phase") for item in steps] != ["plan", "investigate", "conclude"]
            or not all(item.get("ended") for item in steps)
            or steps[1].get("started", 0) < flow.get("built", float("inf"))
            or steps[2].get("started", 0) < flow["checked"]
        ):
            return False
        if flow.get("independent_probe") or not published:
            if not measured(review, peer):
                return False
            continue
        # Older published records predate controlled probe receipts.
        if not any(
            c.get("peer") == peer["id"]
            and c.get("sandbox") == pod["sandbox"]
            and c.get("kind") == "pod"
            and c.get("state") == "completed"
            and c.get("exit") == 0
            and c["id"] >= steps[1].get("first_command", float("inf"))
            for c in review["commands"]
        ):
            return False
    return True


def valid_team(record, review, *, published=False):
    peers = review.get("peers", [])
    try:
        count = team_size(record, review.get("reviewers"), integrated=True)
    except ValueError:
        return False
    if "reused_review" in review:
        original = reusable(record, review)
        if not original or original["id"] != review["reused_review"]:
            return False
        if not _passed(review, _controlled(review, "full"), 1):
            return False
        return all(p["executor"]["uid"] != peers[0]["executor"]["uid"] for p in original["peers"])
    if (
        (count > 1 and "reviewers" in review)
        or review.get("pipeline")
        or any("reused_check" in c or (peers and "live_checks" in c) for c in review.get("commands", []))
    ):
        command = _controlled(review, "full", record)
        return bool(
            command
            and _passed(review, command, count)
            and ("pipeline" not in review or _phased(review, command, published=published))
        )
    if count > 1 and len(peers) != count:
        return False
    return all(p["state"] == "completed" and p["verdict"] == "pass" for p in peers)
