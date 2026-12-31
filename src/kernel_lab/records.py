"""Persist run receipts, including terminal states and read-only panel summaries."""

import json
import time

ACTIVE = {"starting", "developing", "reviewing", "draining"}
PENDING = {"waiting", "running"}
DONE = {"completed", "drained", "failed", "interrupted"}


def now():
    return round(time.time(), 3)


def write(path, value):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False))
    temp.replace(path)


def finish_record(record, state):
    if record.get("integration") and state != "completed":
        record["post_delivery_error"] = record.pop("error", f"发布后会话结束（{state}）")
        state = "completed"
    record.update(state=state, ended=record.get("ended") or now())
    for row in record["agents"]:
        for item in [row, *row.get("peers", []), *row.get("auxiliary", []), *row["commands"]]:
            if item["state"] in PENDING:
                item.update(
                    state="skipped" if item["state"] == "waiting" else "interrupted", ended=now()
                )


def receipt(row):
    executor = row.get("executor")
    busy = sum(c["state"] == "running" for c in row["commands"])
    if executor or row.get("peers") or row.get("auxiliary"):
        busy = int(bool(executor) and row["state"] == "running" and not executor.get("released"))
        busy += sum(
            bool(p.get("executor")) and not p["executor"].get("released")
            for p in [*row.get("peers", []), *row.get("auxiliary", [])]
            if p["state"] == "running"
        )
    return {
        "busy": busy,
        "pending_pods": sum(
            p["state"] == "waiting" for p in [*row.get("peers", []), *row.get("auxiliary", [])]
        ),
        "id": row["id"],
        "sha": row.get("sha"),
        "name": row["name"],
        "state": row["state"],
        "role": row["role"],
        "usage": row.get("usage"),
        "candidate": row.get("candidate"),
        "verdict": row.get("verdict"),
        "started": row.get("started"),
        "ended": row.get("ended"),
    }


def summary(record):
    return {k: v for k, v in record.items() if k != "agents"} | {
        "agents": [receipt(r) for r in record["agents"]]
    }
