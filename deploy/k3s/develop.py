"""Repeat an existing two-developer goal on K3s in a separate lab data directory."""

import asyncio
import json
import os
import sys
from pathlib import Path
from uuid import uuid4

from kernel_lab.config import Launch, Settings, state_dir, valid_id
from kernel_lab.runtime import Lab


async def main(prior):
    if not valid_id(prior):
        raise ValueError("Expected an existing run ID")
    config = Path(os.environ["KERNEL_LAB_PODS"])
    settings = Settings.load(config)
    required = set(os.environ["KERNEL_LAB_REQUIRED_NODES"].split(","))
    original = json.loads((state_dir() / "runs" / prior / "record.json").read_text())
    if len(required) != 2 or original["state"] != "completed":
        raise ValueError("Expected two distinct nodes and a completed prior run")
    spec = Launch(**(original["spec"] | dict(request_id=uuid4(), revision=original["base"])))
    project = settings.projects[spec.project]
    if not (spec.developers == 2 and spec.reviewers and project.pod_development and project.pod_check):
        raise ValueError("Expected a parallel development experiment with Pod")
    lab = Lab(settings, config.parent / "runs")
    record = lab.start(spec)
    print("Experiment", record["id"])
    await lab.active[record["id"]].task
    rows = record["agents"]
    for row in rows:
        print(
            row["id"],
            row["state"],
            row.get("executor", {}).get("node"),
            (row.get("candidate") or {}).get("sha"),
            row.get("verdict"),
        )
    assert record["state"] == "completed"
    first = [row for row in rows if row["role"] == "dev" and row["attempt"] == 1]
    assert len(first) == 2 and len({row["executor"]["uid"] for row in first}) == 2
    assert {row["executor"]["node"] for row in first} == required
    assert len({row["thread"] for row in first}) == 2
    overlap = min(row["turn_ended"] for row in first) - max(row["turn_started"] for row in first)
    print("Parallel development seconds", round(overlap, 2))
    assert overlap > 0
    for lane in first:
        dev = next(a for a in reversed(rows) if a["role"] == "dev" and a["lane"] == lane["lane"])
        review = next(a for a in rows if a.get("candidate_of") == dev["id"])
        assert review["thread"] != dev["thread"]
        assert review["sha"] == dev["candidate"]["sha"]
        assert dev["executor"]["markers_verified"]
        if project.inputs:
            assert dev["executor"]["inputs"]["readonly"]
            assert dev["executor"]["commit"] == review["sha"]
        checks = [c for c in review["commands"] if c["kind"] == "verify"]
        assert len(checks) == len({c["executor"]["uid"] for c in checks})
        assert checks[-1]["label"].endswith(" · candidate")
        assert checks[-1]["exit"] == 0 and review["verdict"] == "pass"
        assert checks[-1]["executor"]["uid"] == review["executor"]["uid"] != dev["executor"]["uid"]
        print("Pod", dev["id"], [(item["executor"]["pod"], item["exit"]) for item in checks])
    print("Cross-node development and independent Pod checks passed")


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1]))
