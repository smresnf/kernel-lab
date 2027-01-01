"""Archive timing evidence after controlled tests. History affects order only."""

import hashlib
import json
import math
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from uuid import uuid4

from . import failure_control

REPORT = re.compile(r"(ctest|catch|comparison)-([a-zA-Z0-9_.-]{1,140})\.(xml|log)")
PROGRESS = re.compile(
    r"^\s*\d+/\d+ Test\s+#\d+: (.+?)\s+\.+\s+\S+\s+(\d{1,7}(?:\.\d{1,9})?) sec\s*$", re.M
)
LIMIT = 16 * 1024**2


def scope(projection, check):
    key = [str(projection.project.repo.resolve()), check.image, check.cpu, check.command]
    return projection.inputs.staging / "timings" / hashlib.sha256(json.dumps(key).encode()).hexdigest()


def history(folder):
    costs = {}
    for path in folder.glob("*.json"):
        try:
            values = json.loads(path.read_bytes())
            if isinstance(values, dict):
                for key, duration in values.items():
                    if (
                        re.fullmatch("[0-9a-f]{64}", key)
                        and type(duration) in (float, int)
                        and 0 < duration <= 86400
                    ):
                        costs[key] = duration
        except (OSError, ValueError):
            continue
    return costs


def cases(data, kind, suite, failures=None):
    # Only read bounded UTF-8 reports. No DTD, custom entities or external resolution.
    text = data.decode()
    if "<!DOCTYPE" in text or "\0" in text:
        raise ValueError("Invalid XML report")
    doc = ET.fromstring(text)
    for case in doc.iter("testcase" if kind == "ctest" else "TestCase"):
        name = case.attrib["name"]
        if kind == "ctest":
            seconds = float(case.get("time", "0"))
            failed = (
                case.find("failure") is not None
                or case.find("error") is not None
                or case.get("status") in ("fail", "failed", "error")
            )
            if failed and failures is not None and len(failures) < 33:
                failures.append(dict(suite=suite, name=name, detail=failure_control.excerpt(case)))
            skipped = case.get("status") == "notrun" or case.find("skipped") is not None
        else:
            result = case.find("OverallResult").attrib
            seconds = float(result["durationInSeconds"])
            failed = result["success"] != "true"
            skipped = int(result.get("skips", 0)) > 0
        if not math.isfinite(seconds) or seconds < 0:
            raise ValueError("Invalid case duration")
        yield dict(
            suite=suite,
            name=name,
            seconds=seconds,
            status="failed" if failed else "skipped" if skipped else "passed",
        )


def publish(folder, suite, rows):
    costs = {
        hashlib.sha256((suite + "\n" + row["name"]).encode()).hexdigest(): row["seconds"]
        for row in rows
        if row["status"] == "passed" and row["seconds"] > 0
    }
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    temp = folder / (uuid4().hex + ".tmp")
    temp.write_text(json.dumps(costs))
    temp.replace(folder / (suite + ".json"))


async def collect(files, manifest, destination, folder, result, *, passed=None, offers=None):
    rows = result["test_timings"] = []
    pending = {}
    comparisons = []
    available = LIMIT
    entries = manifest.splitlines()
    for entry in entries:
        digest, path = entry.split("  ", 1)
        name = Path(path).name
        match = REPORT.fullmatch(name)
        if not match or path != "/out/" + name:
            continue
        kind, suite, extension = match.groups()
        if extension == "log" and (
            kind != "ctest"
            or (result.get("exit") is not None and not result.get("timeout"))
            or any(line.endswith("  " + path[:-4] + ".xml") for line in entries)
        ):
            continue
        data = await files.read_bytes(path, range_header=f"bytes=0-{available}")
        if not 0 < len(data) <= available or hashlib.sha256(data).hexdigest() != digest:
            raise ValueError("测试报告超限或传输不完整")
        available -= len(data)
        destination.mkdir(parents=True, exist_ok=True)
        (destination / name).write_bytes(data)
        if extension == "xml":
            result.setdefault("report_sha256", {})[name] = digest
        if extension == "log":
            for label, duration in PROGRESS.findall(data.decode(errors="replace")):
                rows.append(dict(suite=suite, name=label, seconds=float(duration), status="partial"))
            continue
        if kind == "comparison":
            if suite != digest:
                raise ValueError("基线对照报告摘要不符")
            comparisons.extend(dict(report=name, **t) for t in cases(data, "catch", suite))
            continue
        failures = []
        tests = list(cases(data, kind, suite, failures))
        if failures:
            result.setdefault("failures", []).extend(failures)
        rows.extend(tests)
        if kind == "ctest" and tests and all(r["status"] != "failed" for r in tests):
            pending[suite] = tests
    if result.get("exit") == 0:
        if offers:
            offers.include(destination, result)
        if count := result.get("reuse_count"):
            data = await files.read_bytes("/out/reused-tests.json", range_header=f"bytes=0-{available}")
            selected = json.loads(data)
            if (
                not passed
                or len(data) > available
                or not isinstance(selected, list)
                or len(selected) != count
            ):
                raise ValueError("复用用例清单不完整")
            destination.mkdir(parents=True, exist_ok=True)
            passed.include(selected, destination, result)
            (destination / "reused-tests.json").write_bytes(data)
            for row in rows:
                if row.get("reused") and row["suite"] in pending:
                    pending[row["suite"]].append(row)
        if not rows:
            raise ValueError("受控测试没有生成逐项耗时")
        # Match by exact, unambiguous case name. Old failures are never candidate timing rows.
        if comparisons:
            pairs = []
            for test in comparisons:
                matches = [t for t in rows if t["name"] == test["name"]]
                if len(matches) == 1 and matches[0]["status"] == "passed":
                    pairs.append(
                        dict(
                            name=test["name"],
                            baseline=test["status"],
                            candidate="passed",
                            suite=matches[0]["suite"],
                            report=test["report"],
                        )
                    )
            result["comparisons"] = pairs
        if folder is not None:
            for suite, tests in pending.items():
                publish(folder, suite, tests)
