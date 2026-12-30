"""Observe native Ninja logs and binary identity. These reports never select build targets."""

import hashlib
import posixpath
import re
import shutil
import subprocess
import tempfile
from collections import Counter
from pathlib import Path

from pydantic import Field, NonNegativeInt, TypeAdapter

from .. import samples
from ..config import Slug, Strict
from . import digest, read, save


class Dependency(Strict):
    file: str
    dependent: NonNegativeInt


class Change(Dependency):
    rebuilt: NonNegativeInt


class BuildReport(Strict):
    project: Slug
    base: str = Field(pattern="^[a-f0-9]{40,64}$")
    revision: str = Field(pattern="^[a-f0-9]{40,64}$")
    profile: str
    selected: bool
    targets_sha256: str | None = Field(default=None, pattern="^[0-9a-f]{64}$")
    artifacts_sha256: str | None = Field(default=None, pattern="^[0-9a-f]{64}$")
    compile_ms: NonNegativeInt
    saved_ms: int | None
    objects: NonNegativeInt
    new: NonNegativeInt
    rebuilt: NonNegativeInt
    reused: NonNegativeInt
    unknown: NonNegativeInt
    same_ms: NonNegativeInt
    missing_deps: NonNegativeInt
    same: list[str]
    changes: list[Change]
    fanout: list[Dependency]


def ninja_log(build, expected):
    result = {}
    fingerprint = hashlib.sha256()
    with samples.regular(build, ".ninja_log") as log:
        header = log.readline()
        fingerprint.update(header)
        if not header.startswith(b"# ninja log v"):
            raise ValueError("Invalid Ninja log")
        for line in log:
            fingerprint.update(line)
            start, end, mtime, name, command = line.decode().rstrip("\n").split("\t")
            if name.endswith((".o", ".obj")):
                result[samples.relative(name)] = (int(mtime), command, int(end) - int(start))
    if fingerprint.hexdigest() != expected:
        raise ValueError(".ninja_log 与发布回执不符")
    return result


def dependencies(build, targets, source, *, build_root=None, expected=None):
    """Only feed Ninja the binary dependency database, never repository build rules."""
    # Depfiles use the compiler's working directory. Never resolve archived
    # paths against the temporary directory used to run ninja -t deps.
    cwd = str(build_root or build.absolute())
    if not posixpath.isabs(cwd):
        raise ValueError("原始构建目录需要绝对路径")
    prefix = posixpath.normpath(posixpath.join(cwd, source)).rstrip("/") + "/"
    result = {}
    with tempfile.TemporaryDirectory() as folder:
        with (
            samples.regular(build, ".ninja_deps") as src,
            (Path(folder) / ".ninja_deps").open("w+b") as dst,
        ):
            shutil.copyfileobj(src, dst)
            dst.seek(0)
            if expected is not None and hashlib.file_digest(dst, "sha256").hexdigest() != expected:
                raise ValueError(".ninja_deps 与发布回执不符")
        names = sorted(targets)
        for i in range(0, len(names), 64):
            chunk = names[i : i + 64]
            # Link-only outputs can also end in .o, without any compiler depfile.
            while chunk:
                query = subprocess.run(
                    ["ninja", "-f", "/dev/null", "-t", "deps", *chunk],
                    cwd=folder,
                    text=True,
                    timeout=60,
                    capture_output=True,
                )
                if not query.returncode:
                    break
                missing = re.fullmatch("ninja: error: unknown target '(.+)'", query.stderr.strip())
                if not missing or missing[1] not in chunk:
                    raise ValueError("Ninja dependency query failed")
                chunk.remove(missing[1])
            output = query.stdout if chunk else ""
            current = None
            for line in output.splitlines():
                if line.startswith("    "):
                    dep = posixpath.normpath(posixpath.join(cwd, line[4:]))
                    if current is not None and dep.startswith(prefix):
                        result[current].add(samples.relative(dep[len(prefix) :]))
                else:
                    name, sep, _ = line.rpartition(": #deps ")
                    current = name if sep and name in chunk else None
                    if current:
                        result[current] = set()
    return result


def snapshot(build, meta, source, targets, *, build_root=None):
    hashes = meta.get("output_sha256")
    if not hashes or not hashes.get(".ninja_log") or not hashes.get(".ninja_deps"):
        raise ValueError("发布回执缺少构建产物摘要，需要从已核验的原始归档生成")
    log = ninja_log(build, hashes[".ninja_log"])
    outputs = {}
    for name, entry in log.items():
        if targets is not None and name not in targets:
            continue
        try:
            with samples.regular(build, name) as f:
                actual = hashlib.file_digest(f, "sha256").hexdigest()
        except FileNotFoundError:
            if name in hashes:
                raise ValueError(f"缺少发布回执中的目标文件 {name}") from None
            continue  # Ninja retains log entries for removed outputs.
        if hashes.get(name) != actual:
            raise ValueError(f"目标文件与发布回执不符 {name}")
        outputs[name] = (entry, actual)
    deps = dependencies(build, outputs, source, build_root=build_root, expected=hashes[".ninja_deps"])
    return dict(outputs=outputs, meta=meta, deps=deps)


def compare(previous, current, cold=None):
    left = previous["meta"]
    right = current["meta"]
    if right["profile"] != left["profile"] or right["previous"] != left["revision"]:
        raise ValueError("必须比较同配置的直接增量基线")
    changes = {
        p
        for p in left["files"].keys() | right["files"].keys()
        if left["files"].get(p, [])[:2] != right["files"].get(p, [])[:2]
    }
    old = previous["outputs"]
    now = current["outputs"]
    changed = {n for n in old.keys() & now.keys() if old[n][0][:2] != now[n][0][:2]}
    same = sorted(n for n in changed if old[n][1] == now[n][1])
    inconsistent = {n for n in (old.keys() & now.keys()) - changed if old[n][1] != now[n][1]}
    fanout, rebuilt = Counter(), Counter()
    for name in sorted(now):
        deps = current["deps"].get(name, set()) | previous["deps"].get(name, set())
        fanout.update(sorted(deps))
        if name in changed:
            rebuilt.update(deps)
    saved = None
    if cold is not None:
        if cold.get("previous") is not None or any(
            cold[key] != right[key] for key in ("revision", "profile", "node")
        ):
            raise ValueError("冷构建对照需要相同提交、节点和构建配置")
        saved = cold["compile_ms"] - right["compile_ms"]
    return dict(
        base=left["revision"],
        revision=right["revision"],
        profile=right["profile"],
        compile_ms=right["compile_ms"],
        saved_ms=saved,
        objects=len(now),
        new=len(now.keys() - old.keys()),
        rebuilt=len(changed),
        same=same,
        unknown=len(inconsistent),
        reused=len(old.keys() & now.keys()) - len(changed) - len(inconsistent),
        missing_deps=sum(not current["deps"].get(n) for n in now),
        changes=[
            dict(file=p, dependent=fanout[p], rebuilt=rebuilt[p])
            for p in sorted(changes, key=lambda p: (-rebuilt[p], p))
        ],
        fanout=[dict(file=p, dependent=n) for p, n in fanout.most_common(20)],
        same_ms=sum(now[n][0][2] for n in same),
    )


def analyze(
    previous,
    current,
    previous_meta,
    meta,
    project,
    output,
    *,
    source="/work",
    build_root=None,
    targets=None,
    cold=None,
):
    project = TypeAdapter(Slug).validate_python(project)
    if previous.samefile(current):
        raise ValueError("两个版本不能使用同一个构建目录")
    selected = {samples.relative(n) for n in targets.read_text().splitlines()} if targets else None
    if selected == set():
        raise ValueError("目标清单不能为空")
    left = snapshot(previous, read(previous_meta), source, selected, build_root=build_root)
    right = snapshot(current, read(meta), source, selected, build_root=build_root)
    if not right["outputs"] or (selected and selected - right["outputs"].keys()):
        raise ValueError("找不到指定的编译产物")
    report = compare(left, right, read(cold) if cold else None)
    report.update(
        project=project,
        selected=selected is not None,
        targets_sha256=digest(sorted(selected)) if selected else None,
        artifacts_sha256=digest(
            [(s["meta"]["revision"], s["meta"]["output_sha256"]) for s in (left, right)]
        ),
    )
    save(output, BuildReport.model_validate(report).model_dump())
    return {k: v for k, v in report.items() if k not in ("fanout", "same", "changes")} | dict(
        identical=len(report["same"])
    )


def panel(root, project):
    """Show only an operator's bounded per-project summaries, never raw evidence or host paths."""
    folder = root / "insights" / project
    reports = []
    if not folder.is_dir() or folder.is_symlink() or folder.parent.is_symlink():
        return reports
    seen = set()
    counts = Counter()
    for path in sorted(folder.glob("*.json"), key=lambda p: p.lstat().st_mtime_ns, reverse=True)[:120]:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 2 * 1024**2:
            continue
        try:
            item = BuildReport.model_validate_json(path.read_bytes())
        except (OSError, ValueError):
            continue
        # Older selected reports never recorded which targets were included.
        # Keep those reports separate, even when their object counts match.
        selection = (item.targets_sha256 or path.name) if item.selected else None
        key = (item.profile, item.base, item.revision, selection)
        if item.project != project or key in seen:
            continue
        seen.add(key)
        group = (item.profile, selection)
        counts.update((group, n) for n in set(item.same))
        reports.append((item, group))
        if len(reports) == 12:
            break
    result = []
    for report, group in reports:

        def frequency(name, scope=group):
            return counts[scope, name]

        summary = report.model_dump(exclude={"same"})
        summary["identical"] = len(report.same)
        summary["same"] = [
            dict(file=name, builds=frequency(name))
            for name in sorted(report.same, key=frequency, reverse=True)[:30]
        ]
        summary["changes"] = summary["changes"][:20]
        result.append(summary)
    return result
