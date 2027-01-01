"""Round-local reuse of trusted check evidence. No review or developer state enters this cache."""

import asyncio
import hashlib
import json
import logging
import os
import re
import threading
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path

from .oci import DIGEST

# The XML and JSON already live in the original command's archive. Only exported
# libraries require additional space between reviews, one inode per digest.
MAX_BYTES = 256 * 1024**2
MAX_ENTRIES = 16


def immutable_images(check, volumes):
    refs = [check.image, volumes.reference]
    if volumes.build:
        refs.append(volumes.build.reference)
    return all(DIGEST.fullmatch(ref.partition("@")[2]) for ref in refs)


def key(revision, scope, lanes=()):
    """The project, baseline and commands are fixed for this round.
    Only numbered suites choose different tests by lane.
    """
    return ":".join((revision, scope, *lanes))


def matches(path, digest):
    try:
        if not path.is_file() or path.is_symlink():
            return False
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest() == digest
    except OSError:
        return False


@dataclass(frozen=True)
class Receipt:
    directory: Path
    origin: dict
    digest: str
    library: Path | None
    size: int
    suites: tuple = ()


class Results:
    """The index is never loaded from an untrusted mount or another experiment."""

    def __init__(self, root):
        self.root = root
        self.locks = {}
        self.entries = OrderedDict()
        self.controls = {}
        self.lock = threading.Lock()

    def producer(self, identity):
        return self.locks.setdefault(identity, asyncio.Lock())

    def _drop(self, identity):
        entry = self.entries.pop(identity)
        if entry.library and not any(e.library == entry.library for e in self.entries.values()):
            entry.library.unlink(missing_ok=True)

    def _bytes(self):
        return sum({e.library: e.size for e in self.entries.values()}.values())

    def remember(self, identity, origin, directory, root, result):
        if (
            result.get("exit") != 0
            or result.get("timeout")
            or result.get("timing_error")
            or not result.get("report_sha256")
            or not result.get("test_timings")
            or any(row["status"] != "passed" for row in result["test_timings"])
            or not result.get("stages")
            or any(step.get("exit") != 0 for step in result["stages"])
            or not result["executor"].get("readonly")
        ):
            return
        with self.lock:
            library, size = None, 0
            try:
                if artifact := result.get("artifact"):
                    size = artifact["size"]
                    if size > MAX_BYTES:
                        return
                    library = self.root / ("checked-" + artifact["sha256"])
                    source = root / "artifacts" / artifact["path"]
                    if not matches(library, artifact["sha256"]):
                        library.unlink(missing_ok=True)
                        os.link(source, library)
                self.entries[identity] = Receipt(
                    directory,
                    origin,
                    result["results_sha256"],
                    library,
                    size,
                    tuple(
                        (name, key)
                        for name, key in result.get("suite_inputs", {}).items()
                        if name not in result.get("reused_suites", {})
                    ),
                )
                while len(self.entries) > MAX_ENTRIES or self._bytes() > MAX_BYTES:
                    self._drop(next(iter(self.entries)))
            except OSError:
                logging.getLogger(__name__).warning("保存受控结果缓存失败", exc_info=True)

    def restore(self, identity, root):
        with self.lock:
            return self._read(identity, root)

    def suites(self, lanes):
        """Only original executions are donors. Lanes with different commands never mix."""
        with self.lock:
            return SuiteOffers(
                {
                    pair: entry
                    for identity, entry in self.entries.items()
                    if identity.split(":")[2:] == list(lanes)
                    for pair in entry.suites
                }
            )

    def passed(self, revision, lanes, snapshot):
        """Offer only native successes from the builder of this exact snapshot."""
        identity = key(revision, "targeted", lanes)
        with self.lock:
            cached = self._read(identity, None)
            if not cached:
                return None
            _, result = cached
            build = result.get("build_snapshot")
            if build != dict(key=revision, mode="saved", sha256=snapshot["sha256"]):
                return None
            rows = result["test_timings"]
            cases = {(r["suite"], r["name"]): r for r in rows}
            if len(cases) != len(rows):
                return None
            return Passed(self.entries[identity], cases, result["report_sha256"])

    def _read(self, identity, root):
        """Authenticate original bytes before staging a fresh, read-only reviewer input."""
        if not (entry := self.entries.get(identity)):
            return None
        try:
            raw = (entry.directory / "results.json").read_bytes()
            if hashlib.sha256(raw).hexdigest() != entry.digest:
                raise ValueError("受控回执已变化")
            result = json.loads(raw)
            if result.get("check_key") != identity:
                raise ValueError("受控回执与输入不一致")
            for name, digest in result["report_sha256"].items():
                if not matches(entry.directory / name, digest):
                    raise ValueError("原生报告缺失或摘要不符")
            if entry.library:
                artifact = result["artifact"]
                if not matches(entry.library, artifact["sha256"]):
                    raise ValueError("候选库缺失或摘要不符")
                if root is not None:
                    target = root / "artifacts" / artifact["path"]
                    target.parent.mkdir(parents=True, exist_ok=True)
                    os.link(entry.library, target)
        except (OSError, ValueError) as exc:
            logging.getLogger(__name__).warning("重新执行受控检查 %s", exc)
            self._drop(identity)
            return None
        self.entries.move_to_end(identity)
        result.update(results_sha256=entry.digest, reused_check=dict(entry.origin, key=identity))
        return raw, result


@dataclass(frozen=True)
class Passed:
    receipt: Receipt
    cases: dict
    reports: dict

    def stage(self, root):
        path = root / "passed-tests.json"
        data = json.dumps(list(self.cases)).encode()
        path.write_bytes(data)
        path.chmod(0o444)
        return hashlib.sha256(data).hexdigest()

    def include(self, selected, destination, result):
        """Preserve the original evidence, separate from this command's native reports."""
        rows = result["test_timings"]
        fresh = {(r["suite"], r["name"]) for r in rows}
        reused = {(suite, name) for suite, name in selected}
        if (
            not reused
            or len(reused) != len(selected)
            or reused & fresh
            or not reused <= self.cases.keys()
        ):
            raise ValueError("复用用例与已通过的单项记录不符")
        source = self.receipt
        folder = destination / "targeted"
        folder.mkdir()
        for name, digest in self.reports.items():
            os.link(source.directory / name, folder / name)
            result.setdefault("report_sha256", {})["targeted/" + name] = digest
        rows.extend(dict(row, reused=True) for key, row in self.cases.items() if key in reused)
        result["reused_tests"] = dict(source.origin, results_sha256=source.digest, count=len(reused))


@dataclass(frozen=True)
class SuiteOffers:
    """A controlled verifier can reuse an entire native suite with the same runtime inputs."""

    entries: dict

    def stage(self, root):
        path = root / "suite-offers.json"
        data = json.dumps(sorted(self.entries)).encode()
        path.write_bytes(data)
        path.chmod(0o444)
        return hashlib.sha256(data).hexdigest()

    def include(self, destination, result):
        # The verifier must explicitly account for every suite it chose to skip.
        declared = json.loads(result.pop("suite_declaration", "null"))
        if not isinstance(declared, dict):
            raise ValueError("受控脚本未声明测试依赖")
        rows = result["test_timings"]
        for suite, declaration in declared.items():
            digest, reused = declaration
            if (
                not re.fullmatch(r"[a-zA-Z0-9_.-]{1,140}", suite)
                or not re.fullmatch(r"[a-f0-9]{64}", digest)
                or type(reused) is not bool
            ):
                raise ValueError("无效的原生测试依赖")
            selected = [r for r in rows if r["suite"] == suite]
            if reused:
                entry = self.entries.get((suite, digest))
                if not entry or selected:
                    raise ValueError("没有匹配的独立测试证据或存在重复执行")
                self.restore(entry, suite, digest, destination, result)
            elif not selected or any(r.get("reused") for r in selected):
                raise ValueError("缺少本次原生测试报告")
            result.setdefault("suite_inputs", {})[suite] = digest

    @staticmethod
    def restore(entry, suite, digest, destination, result):
        raw = (entry.directory / "results.json").read_bytes()
        if hashlib.sha256(raw).hexdigest() != entry.digest:
            raise ValueError("原受控回执已变化")
        prior = json.loads(raw)
        rows = [r for r in prior["test_timings"] if r["suite"] == suite]
        reports = [
            name
            for name in (f"ctest-{suite}.xml", f"catch-{suite}.xml")
            if name in prior["report_sha256"]
        ]
        if (
            len(reports) != 1
            or not rows
            or len({r["name"] for r in rows}) != len(rows)
            or any(r.get("reused") or r["status"] != "passed" for r in rows)
            or prior["suite_inputs"][suite] != digest
        ):
            raise ValueError("缺少完整且通过的原生测试")
        name = reports[0]
        sha = prior["report_sha256"][name]
        folder = destination / "previous"
        folder.mkdir(parents=True, exist_ok=True)
        os.link(entry.directory / name, folder / name)
        if not matches(folder / name, sha):
            raise ValueError("原生测试报告已变化")
        result.setdefault("report_sha256", {})["previous/" + name] = sha
        result["test_timings"].extend(dict(r, reused=True) for r in rows)
        result.setdefault("reused_suites", {})[suite] = dict(
            entry.origin,
            results_sha256=entry.digest,
            count=len(rows),
            library_sha256=prior["artifact"]["sha256"],
        )
