"""Link two candidate reviews to one fresh full-scope review in the same run."""


def _controlled(review, scope):
    # Only the candidate command carries the digest distributed to the peers.
    checks = review.get("checks", [])
    commands = [
        c for c in review.get("commands", []) if c.get("kind") == "verify" and c.get("results_sha256")
    ]
    if len(checks) != 1 or len(commands) != 1:
        return None
    check, command = checks[0], commands[0]
    info = command.get("executor") or {}
    if (
        check.get("incomplete")
        or check.get("base") != 0
        or check.get("candidate") != 0
        or command.get("scope") != scope
        or command.get("state") != "completed"
        or command.get("exit") != 0
        or command.get("timeout")
        or any(stage.get("exit") != 0 for stage in command.get("stages", []))
        or not info.get("readonly")
        or info.get("revision") != review["sha"]
        or info.get("baseline") != review["base"]
        or not info.get("input_sha256", {}).get("/tests/change.patch")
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
        ):
            return False
    return len({p["id"] for p in peers}) == len({p["executor"]["uid"] for p in peers}) == count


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
    if record.get("replay") or not record.get("settings", {}).get("parallel_review"):
        return None
    source = single_source(record, review)
    if not source:
        return None
    prior = next((a for a in reversed(record["agents"]) if a.get("candidate_of") == source["id"]), None)
    if (
        not prior
        or prior.get("role") != "review"
        or prior.get("integrated")
        or not prior.get("id")
        or prior.get("sha") != review["sha"]
        or prior.get("base") != review["base"]
        or prior.get("goal") != source.get("goal")
    ):
        return None
    targeted = _controlled(prior, "targeted")
    full = _controlled(review, "full")
    if not targeted or not full or not _passed(prior, targeted, 2):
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


def valid_team(record, review):
    peers = review.get("peers", [])
    if "reused_review" in review:
        original = reusable(record, review)
        if not original or original["id"] != review["reused_review"]:
            return False
        if not _passed(review, _controlled(review, "full"), 1):
            return False
        return all(p["executor"]["uid"] != peers[0]["executor"]["uid"] for p in original["peers"])
    if record.get("settings", {}).get("parallel_review") and len(peers) != 3:
        return False
    return all(p["state"] == "completed" and p["verdict"] == "pass" for p in peers)
