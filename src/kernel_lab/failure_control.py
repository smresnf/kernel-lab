"""Diagnostic replay of failed native cases. A control can never approve a change."""

import asyncio
import json
import re
from collections import Counter
from contextlib import nullcontext

from . import check_cache
from .oci import ImageInputs


def excerpt(case):
    """Preserve short assertion expansions even when a test ends with a long trace."""
    messages = []
    for tag in ("failure", "error"):
        for failure in case.iter(tag):
            messages.extend([failure.get("message", ""), failure.text or ""])
    messages.extend(case.findtext(tag) or "" for tag in ("system-out", "system-err"))
    text = "\n".join(part for part in messages if part)
    lines = text.splitlines()
    hits = []
    for i, line in enumerate(lines):
        if re.search(r"\b(?:FAILED|Failure|AssertionError)\b", line):
            hits.append(" ".join(s.strip()[:200] for s in lines[i : i + 4])[:300])
            if len(hits) == 6:
                break
    return ("\n".join(hits) if hits else text.strip())[:1400]


def selection(result):
    if (
        result.get("live_checks")
        or result.get("timeout")
        or result.get("timing_error")
        or result.get("exit") in (None, 0, 125, 126, 127)
    ):
        return ()
    stage = result["stages"][-1]["name"] if result.get("stages") else ""
    if stage not in ("main", "test") and not stage.startswith("shard/"):
        return ()
    cases = tuple(sorted((r["suite"], r["name"]) for r in result.get("failures", ())))
    if len(cases) > 32 or len(set(cases)) != len(cases):
        return ()
    if any(not name or len(name) > 1024 or "\0" in name for _, name in cases):
        return ()
    return cases


def statuses(result, cases):
    rows = result.get("test_timings", [])
    if (
        result.get("timeout")
        or result.get("timing_error")
        or result.get("exit") in (None, 125, 126, 127)
        or not result.get("executor", {}).get("readonly")
        or "KL_CONTROL_COMPLETE" not in result.get("output", "").splitlines()
        or any(row["status"] not in ("passed", "failed") for row in rows)
        or Counter((row["suite"], row["name"]) for row in rows) != Counter(cases)
        or bool(result["exit"]) != any(row["status"] == "failed" for row in rows)
        or any(f"ctest-{suite}.xml" not in result.get("report_sha256", {}) for suite, _ in cases)
    ):
        raise ValueError("未能在基线上完整复跑相同用例")
    return {(row["suite"], row["name"]): row["status"] for row in rows}


async def compare(projection, check, volumes, result, cases, origin, directory, execute):
    """Use the frozen round and the exact native selection. Keep failures out of the pass cache."""
    base = projection.revisions["baseline"]
    control = result["failure_control"] = dict(revision=base, origin=origin, reused=False)
    reusable = (
        check.reuse_test_results
        and isinstance(volumes, ImageInputs)
        and base == volumes.revision
        and check_cache.immutable_images(check, volumes)
    )
    identity = ("control", base, check.image, check.command, cases)
    cache = projection.results
    async with cache.producer(identity) if reusable else nullcontext():
        prior = cache.controls.get(identity) if reusable else None
        if prior:
            path, reports, receipt = prior

            def intact():
                return all(check_cache.matches(path / name, digest) for name, digest in reports.items())

            if await asyncio.to_thread(intact):
                control.update(receipt, reused=True)
                return
            del cache.controls[identity]
        report = await execute()
        directory.mkdir(exist_ok=True, parents=True)
        (directory / "control.json").write_text(json.dumps(report, ensure_ascii=False))
        control["exit"] = report.get("exit")
        control["pod"] = report.get("executor", {}).get("pod")
        outcomes = statuses(report, cases)
        details = {(r["suite"], r["name"]): r["detail"] for r in report.get("failures", ())}
        control["cases"] = [
            dict(suite=s, name=n, status=outcomes[s, n], detail=details.get((s, n), ""))
            for s, n in cases
        ]
        control["reports"] = report["report_sha256"]
        if reusable:
            cache.controls[identity] = (directory, control["reports"], control.copy())


def summary(result):
    control = result.get("failure_control", {})
    baseline = {(r["suite"], r["name"]): r for r in control.get("cases", [])}
    parts = []
    for case in result.get("failures", [])[:4]:
        suite, name = case["suite"], case["name"]
        old = baseline.get((suite, name))
        state = "基线未确认"
        if old:
            state = "基线通过" if old["status"] == "passed" else "基线同名用例也失败，需核对断言"
        parts.append(f"{suite} / {name[:300]}，{state}。\n候选 {case['detail']}")
        if old and old["detail"]:
            parts.append("基线 " + old["detail"])
    return "\n".join(parts)[:3600]
