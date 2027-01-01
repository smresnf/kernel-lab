"""ZMProject's operator-owned Pod verifier. Runs as the unprivileged test user."""

import hashlib
import json
import math
import os
import re
import shlex
import subprocess
import sys
import tarfile
import tempfile
import time
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

SOURCE = Path("/work")
BUILD = Path("/out/build")
CORE = (
    "diagnostic_contract_tests",
    "diagnostic_detect_tests",
    "diagnostic_repair_tests",
    "vector_length_test",
)
# Only the project defines how production code maps to its native test directories.
MODULES = {
    "step": ("step-io",),
    "iges": ("iges",),
    "mujoco": ("mujoco",),
    "mass_property": ("mass_property",),
    "diagnostic": ("diagnostic",),
    "boolean": ("boolean",),
    "blend": ("blend",),
    "loft": ("loft",),
    "sweep": ("sweep",),
    "offset": ("offset",),
    "neutralsheet": ("neutralsheet",),
    "intersect": ("cci", "ssi"),
    "gpu": ("gpu",),
    "brep": ("topology",),
    "wire": ("topology",),
    "surface": ("topology",),
    "fill": ("topology",),
    "sew": ("diagnostic",),
    "euler": ("topology",),
    "project": ("topology",),
    "raycasting": ("topology",),
    "general_feature": ("diagnostic",),
    "tessellation": ("simple", "step-io"),
}
COMPILED = {".cpp", ".cc", ".cxx", ".c", ".cu"}
HISTORY = Path("/tests/costs.json")

# CMake registers add_test() at configure time. Catch2 discovers its cases much
# later, in CTest. Attach our cost file after the project's discovery includes.
COST_INCLUDE = r"""
function(kl_costs)
  file(READ "$ENV{KL_CTEST_HISTORY}" history)
  foreach(path IN ITEMS $ENV{KL_CTEST_SUITES})
    set(dir "${CMAKE_BINARY_DIR}/${path}")
    set_property(DIRECTORY "${dir}" APPEND PROPERTY TEST_INCLUDE_FILES "${dir}/kl-costs.cmake")
    if(CMAKE_VERSION VERSION_GREATER_EQUAL 3.28)
      string(REPLACE "/" "." suite "${path}")
      get_property(names DIRECTORY "${dir}" PROPERTY TESTS)
      foreach(name IN LISTS names)
        string(SHA256 key "${suite}\n${name}")
        string(JSON cost ERROR_VARIABLE error GET "${history}" "${key}")
        get_property(explicit TEST "${name}" DIRECTORY "${dir}" PROPERTY COST SET)
        if(NOT error AND NOT explicit)
          set_property(TEST "${name}" DIRECTORY "${dir}" PROPERTY COST "${cost}")
        endif()
      endforeach()
    endif()
  endforeach()
endfunction()
cmake_language(DEFER CALL kl_costs)
"""


def configure_costs(build, suites, history):
    costs = json.loads(history.read_bytes()) if history.is_file() else {}
    suites = [s for s in suites if not s.endswith("/compile") and re.fullmatch(r"[\w./-]+", s)]
    if not suites or not costs:
        return {}
    for suite in suites:
        directory = build / suite
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "kl-costs.cmake").write_text("")
    include = build / "kl-ctest.cmake"
    if not include.is_file() or include.read_text() != COST_INCLUDE:
        include.write_text(COST_INCLUDE)
    os.environ.update(
        KL_CTEST_INCLUDE=str(include), KL_CTEST_HISTORY=str(history), KL_CTEST_SUITES=";".join(suites)
    )
    return costs


def prioritize(directory, suite, registered, costs):
    lines = []
    for test in registered:
        name = test["name"]
        key = hashlib.sha256(f"{suite}\n{name}".encode()).hexdigest()
        seconds = costs.get(key, 0)
        if not math.isfinite(seconds) or seconds <= 0:
            continue
        if any(p["name"] == "COST" for p in test.get("properties", [])):
            continue
        # Literal CMake bracket argument, even for names containing quotes or variables.
        eq = "="
        while f"]{eq}]" in name + "]":
            eq += "="
        lines.append(f"set_tests_properties([{eq}[{name}]{eq}] PROPERTIES COST {seconds:.6f})\n")
    (directory / "kl-costs.cmake").write_text("".join(lines))


def scope(changes, source):
    suites, tests = set(), set()
    for name in changes:
        p = Path(name)
        if p.is_absolute() or ".." in p.parts:
            raise ValueError("Invalid Git path")
        if name.startswith("zmverifier/"):
            suites.add("zmverifier/test")
        if name.startswith("zmkernel/test/"):
            module = p.parts[2]
            if module == "compile":
                suites.add("zmkernel/test/compile")
            elif module in ("utils", "CMakeLists.txt"):
                suites.add("zmkernel/test/simple")
            else:
                suites.add("zmkernel/test/" + module)
        if name.startswith(("zmkernel/test/", "zmverifier/test/")):
            if (
                p.suffix in COMPILED
                and (source / p).is_file()
                and p.parts[2] not in ("compile", "utils")
            ):
                tests.add(name)
        elif name.startswith(("zmkernel/src/", "zmkernel/include/zmkernel/", "zmkernel/data/")):
            parts = p.parts[3:] if p.parts[1] == "include" else p.parts[2:]
            group = next((part for part in parts[:-1] if part in MODULES), "simple")
            for directory in MODULES.get(group, ("simple",)):
                suites.add("zmkernel/test/" + directory)
    return sorted(suites), tests


def catch_cases(binary):
    """A passing sibling in the same executable is not evidence for a changed Catch2 file."""
    xml = subprocess.check_output([binary, "--list-tests", "--reporter", "xml"])
    return [
        (t.findtext("SourceInfo/File"), int(t.findtext("SourceInfo/Line")), t.findtext("Name"))
        for t in ET.fromstring(xml).findall(".//TestCase")
    ]


def catch_argument(case):
    # CatchAddTests.cmake passes this filter after the executable, regardless of TEST_PREFIX.
    for char in "\\,[]":
        case = case.replace(char, "\\" + char)
    return case


def changed_cases(cases, name, ranges):
    # Catch2 gives the location of each declaration, including multi-line names.
    # A hunk inside a body belongs to the last declaration above it.
    locations = sorted(
        (line, case) for path, line, case in cases if path == name or path.endswith("/" + name)
    )
    expected = {}
    end = math.inf
    for line, case in reversed(locations):
        expected[case] = any(
            start < end and start + count > line if count else line <= start < end
            for start, count in ranges
        )
        end = line
    return expected


def compare_catch(name, group, cases, library, build, source, base, directory):
    """Compile the changed test TU against old headers. Do not load an older ABI into a new binary."""
    binary = directory / "baseline-test"
    report = directory / "baseline.xml"
    flags = [
        flag
        for part in group.get("compileCommandFragments", [])
        for flag in shlex.split(part["fragment"])
    ]
    flags.extend("-D" + d["define"] for d in group.get("defines", []))
    for entry in group["includes"]:
        path = Path(entry["path"])
        if path.is_relative_to(source):
            path = base / path.relative_to(source)
        flags.extend(["-isystem" if entry.get("isSystem") else "-I", str(path)])
    lib = build / "bin/Release"
    command = [
        os.environ.get("CXX", "c++"),
        *flags,
        str(source / name),
        str(lib / "libCatch2Main.a"),
        str(library),
        str(lib / "libCatch2.a"),
        "-o",
        str(binary),
    ]
    env = dict(os.environ, LD_LIBRARY_PATH=str(library.parent), TMPDIR=str(directory))

    def execute(args, **kwargs):
        return subprocess.run(args, cwd=directory, env=env, timeout=60, stderr=subprocess.PIPE, **kwargs)

    compile_test = execute(command, stdout=subprocess.DEVNULL)
    if compile_test.returncode:
        raise ValueError("baseline compile: " + compile_test.stderr.decode(errors="replace")[:400])
    linked = execute(["ldd", binary], stdout=subprocess.PIPE, check=True).stdout.decode()
    if not any(line.split()[:3] == [library.name, "=>", str(library)] for line in linked.splitlines()):
        raise ValueError("baseline library binding not confirmed")
    selection = ",".join(map(catch_argument, cases))
    run = execute(
        [binary, selection, "--reporter", "xml", "--durations", "yes", "--out", report],
        stdout=subprocess.DEVNULL,
    )
    root = ET.parse(report)
    actual = root.findall("TestCase")
    if run.returncode < 0 or len(actual) != len(cases) or {t.get("name") for t in actual} != set(cases):
        raise ValueError("incomplete baseline case selection")
    outcomes = {}
    for test in actual:
        result = test.find("OverallResult")
        if result is None or result.get("success") not in ("true", "false"):
            raise ValueError("incomplete baseline XML")
        outcomes[test.get("name")] = (
            "skipped"
            if int(result.get("skips", "0"))
            else "passed"
            if result.get("success") == "true"
            else "failed"
        )
    failures = int(root.find("OverallResults").attrib["failures"])
    if bool(run.returncode) != bool(failures):
        raise ValueError("inconsistent baseline XML and exit code")
    digest = hashlib.sha256(report.read_bytes()).hexdigest()
    archived = build.parent / f"comparison-{digest}.xml"
    report.replace(archived)
    return dict(
        report=archived.name,
        baseline=outcomes,
        exit=run.returncode,
        failed_assertions=failures,
    )


def comparisons(plans, library, build, source=SOURCE, base=Path("/base")):
    """Only called after CTest has proved every changed case actually passed on this candidate."""
    records = []
    for name, group, cases in plans:
        item = dict(source=name, candidate_passed=cases)
        try:
            with tempfile.TemporaryDirectory(dir=build.parent) as folder:
                item.update(
                    compare_catch(name, group, cases, library, build, source, base, Path(folder))
                )
        except (
            ValueError,
            OSError,
            subprocess.SubprocessError,
            ET.ParseError,
            KeyError,
            AttributeError,
        ) as exc:
            # A new API or a fixture-dependent test may not be portable to the old checkout.
            # This is never evidence of a failing baseline.
            item["unavailable"] = str(exc)[:480]
        records.append(item)
    return records


def owners(build, tests, changes=None, comparisons=None):
    """Use the configured target graph, including GLOBs and multi-source executables."""
    reply = build / ".cmake/api/v1/reply"
    model = json.loads(next(reply.glob("codemodel-v2-*.json")).read_bytes())
    targets = model["configurations"][0]["targets"]
    result = {name: {} for name in tests}
    for target in targets:
        t = json.loads((reply / target["jsonFile"]).read_bytes())
        if t["type"] != "EXECUTABLE":
            continue
        changed = {s["path"] for s in t.get("sources", []) if "compileGroupIndex" in s} & tests
        if not changed:
            continue
        binary = str(build / t["artifacts"][0]["path"])
        catch = any(d["id"].startswith("Catch2::") for d in t.get("dependencies", []))
        cases = catch_cases(binary) if catch else []
        for name in changed:
            ranges = (changes or {}).get(name, [])
            expected = changed_cases(cases, name, ranges)
            if catch and not expected:
                raise ValueError(f"No Catch2 cases discovered in changed file: {name}")
            if comparisons is not None and any(expected.values()):
                entry = next(s for s in t["sources"] if s["path"] == name and "compileGroupIndex" in s)
                group = t["compileGroups"][entry["compileGroupIndex"]]
                comparisons.append(
                    (name, group, sorted(n for n, changed in expected.items() if changed))
                )
            result[name][binary] = expected
    for name, binaries in result.items():
        if not binaries:
            raise ValueError(f"Regression source missing from CMake executable: {name}")
    return result


def changed_registrations(meta, changes):
    """Include newly registered native CTest commands, even without a C++ diff."""
    graph = meta.get("backtraceGraph", {})
    changed = set()
    for test in meta["tests"]:
        node = test.get("backtrace")
        while node is not None:
            frame = graph["nodes"][node]
            path = Path(graph["files"][frame["file"]])
            if path.is_relative_to(SOURCE):
                ranges = changes.get(str(path.relative_to(SOURCE)), [])
                if any(start <= frame.get("line", 0) < start + count for start, count in ranges):
                    changed.add(test["name"])
                    break
            node = frame.get("parent")
    return changed


def targeted(cases, binaries, changes):
    """Keep core executables, changed cases and two related controls per affected module."""
    selected = {n for n, cmd in cases.items() if Path(cmd[0]).name in CORE}
    words = [Path(path).stem for path in changes]
    for paths in binaries.values():
        for binary, expected in paths.items():
            filters = {catch_argument(n) for n, changed in expected.items() if changed}
            words.extend(n for n, changed in expected.items() if changed)
            matches = {n: cmd for n, cmd in cases.items() if cmd[0] == binary}
            if not expected:
                selected.update(matches)
                continue
            if not filters:
                # A changed fixture/helper above the first case. Exercise its file.
                filters.add(catch_argument(next(reversed(expected))))
            selected.update(n for n, cmd in matches.items() if len(cmd) > 1 and cmd[1] in filters)

    def tokens(text):
        return set(re.findall(r"[a-z0-9]{3,}", text.lower())) - {"test", "tests", "regression"}

    terms = tokens(" ".join(words))

    def rank(name):
        overlap = tokens(name) & terms
        return (-len(overlap), -sum(map(len, overlap)), name)

    controls = [n for n in cases if n not in selected]
    selected.update(sorted(controls, key=rank)[:2])
    return selected


def run_tests(
    directory, binaries, log, costs=None, *, changes=None, full=True, previous=(), partition=None
):
    meta = json.loads(subprocess.check_output(["ctest", "--show-only=json-v1"], cwd=directory))
    registered = meta["tests"]
    cases = {t["name"]: t.get("command", []) for t in registered}
    if not cases or len(cases) != len(registered) or any(not cmd for cmd in cases.values()):
        raise ValueError(f"Missing or ambiguous CTest registration: {directory}")
    report = log.with_suffix(".xml")
    suite = log.stem.removeprefix("ctest-")
    if costs:
        prioritize(directory, suite, registered, costs)
    required = changed_registrations(meta, changes or {})
    selected = set(cases) if full else targeted(cases, binaries, changes or {}) | required
    if not selected:
        raise ValueError(f"No matching CTest cases: {directory}")
    # A fixture or a dependency can set up process-local state. Keep such
    # suites intact instead of assuming a prior execution supplied that state.
    coupled = coupled_tests(registered)
    reused = selected.intersection(previous) if full and not coupled else set()
    remaining = selected - reused
    print(f"Selected {directory.name}: {len(remaining)} of {len(cases)}, reused {len(reused)}")
    passed = set(reused)
    if partition:
        if not full or coupled or reused:
            raise ValueError("Cannot split a dependent suite or partial selection")
        passed.update(merge_partitions(*partition, remaining, report))
    elif remaining:
        passed.update(execute_ctest(directory, cases, remaining, log, report))
    if required - passed:
        raise ValueError(f"Missing or skipped CTest registrations: {sorted(required - passed)}")
    require_changed_tests(binaries, cases, passed)
    return reused


def execute_ctest(directory, cases, selected, log, report):
    selection = []
    if len(selected) != len(cases):
        # CTest 3.28 uses one-based indices. Names may contain regex metacharacters.
        indices = [str(i) for i, name in enumerate(cases, 1) if name in selected]
        selection = ["-I", "0,0,0," + ",".join(indices)]
    run(
        [
            "ctest",
            *selection,
            "--no-tests=error",
            "--output-on-failure",
            "-j",
            "2",
            "--output-junit",
            str(report),
        ],
        directory,
        log,
        101,
    )
    actual = ET.parse(report).findall(".//testcase")
    started = re.findall(r"^\s*Start\s+\d+: (.*)$", log.read_text(errors="replace"), re.M)
    print("CTest order", directory.name, json.dumps(started[:4]))
    if len(actual) != len(selected) or {t.attrib["name"] for t in actual} != selected:
        raise ValueError(f"Incomplete CTest report: {directory}")
    passed = {
        t.attrib["name"]
        for t in actual
        if t.attrib.get("status") == "run"
        and not any(t.find(x) is not None for x in ("skipped", "failure", "error"))
    }
    if not passed:
        raise ValueError(f"No tests executed: {directory}")
    print(f"CTest {directory.name}: {len(passed)} passed, {len(actual) - len(passed)} skipped")
    return passed


def require_changed_tests(binaries, cases, passed):
    for name, paths in binaries.items():
        for binary, expected in list(paths.items()):
            executed = {n for n in passed if cases[n][0] == binary}
            if not executed:
                continue
            filters = {cases[n][1] for n in executed if len(cases[n]) > 1}
            registered = {cmd[1] for cmd in cases.values() if len(cmd) > 1 and cmd[0] == binary}
            missing = [
                case
                for case, new in expected.items()
                if catch_argument(case) not in (filters if new else registered)
            ]
            if missing:
                raise ValueError(f"Missing or skipped Catch2 cases in {name}: {sorted(missing)}")
            ran = sum(catch_argument(case) in filters for case in expected)
            if expected and not ran:
                raise ValueError(f"No Catch2 cases executed in {name}")
            print("Covered", name, ran or len(executed), "cases,", sum(expected.values()), "changed")
            del paths[binary]


def run(cmd, cwd, log, failure):
    with log.open("w") as out:
        result = subprocess.run(cmd, cwd=cwd, stdout=out, stderr=subprocess.STDOUT)
    if result.returncode:
        print(log.read_text(errors="replace")[-4000:])
        raise SystemExit(failure)


def snapshot(build, directory, expected=""):
    try:
        return transfer(build, directory, expected)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print("Build snapshot unavailable", exc, file=sys.stderr)
        raise SystemExit(125) from exc


def transfer(build, directory, expected):
    """Freeze before any test. Restore into a fresh private build tree."""
    archive = directory / "build.tar"
    if expected:
        if not os.statvfs(directory).f_flag & os.ST_RDONLY:
            raise ValueError("Build snapshot must be read-only")
    else:
        # Ninja compares timestamps at sub-second resolution.
        subprocess.run(
            ["tar", "--format=posix", "-C", build, "-I", "gzip -1", "-cf", archive, "."], check=True
        )
    with archive.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if expected:
        if digest != expected:
            raise ValueError("Build snapshot checksum mismatch")
        # GNU tar preserves the exact PAX nanoseconds stored in .ninja_deps.
        # A floating-point mtime conversion can invalidate every object.
        build.mkdir()
        subprocess.run(["tar", "--no-same-owner", "-xf", archive, "-C", build], check=True)
    return f"KL_BUILD_{'RESTORED' if expected else 'SAVED'} {digest}"


def compiler_targets(graph, inputs):
    """Select only native compilation rules in the requested targets' dependency graph."""
    required = set(shlex.split(inputs))
    targets = []
    for entry in graph.splitlines():
        path, _, rule = entry.rpartition(": ")
        if not rule.startswith(
            ("CXX_COMPILER__", "C_COMPILER__", "CUDA_COMPILER__")
        ) or not path.endswith(".o"):
            continue
        if path in required:
            targets.append(path)
    if not targets:
        raise ValueError("No eligible object targets")
    return targets


def ninja_work(log):
    """Count rules Ninja actually ran. ccache reports hits and misses separately."""
    lines = log.read_text(errors="replace").splitlines()
    objects = [
        m[1] for line in lines if (m := re.match(r"^\[\d+/\d+\] Building \S+ object (.+)$", line))
    ]
    links = sum(bool(re.match(r"^\[\d+/\d+\] Linking ", line)) for line in lines)
    print("KL_NINJA", json.dumps(dict(objects=len(objects), links=links, sample=objects[:8])))


def compile_objects(mounts, suites, targets):
    """Build object targets under a pinned operator recipe, before linking or test discovery."""
    print("KL_COMPILING", time.time())
    configure_costs(BUILD, suites, HISTORY)
    query = BUILD / ".cmake/api/v1/query"
    query.mkdir(parents=True, exist_ok=True)
    (query / "codemodel-v2").touch()
    run(["bash", mounts["build"]["target"]], SOURCE, BUILD.parent / "configure.log", 100)
    # This phase cannot read a candidate's remote cache, or export its entries.
    cache = BUILD.parent / "compiler-cache"
    cache.mkdir()
    archive = Path("/tests/compiler.zip")
    if archive.is_file():
        try:
            with zipfile.ZipFile(archive) as z:
                if z.testzip() is None:
                    z.extractall(cache)
        except (OSError, zipfile.BadZipFile):
            print("Compiler seed unavailable")
    os.environ.update(CCACHE_DIR=str(cache), CCACHE_TEMPDIR="/out/tmp", CCACHE_COMPILERCHECK="content")
    for key in ("LANG", "LANGUAGE", "LC_ALL", "LC_MESSAGES", "LC_CTYPE", "CCACHE_REMOTE_STORAGE"):
        os.environ.pop(key, None)
    graph = subprocess.check_output(["ninja", "-t", "targets", "all"], cwd=BUILD, text=True)
    inputs = subprocess.check_output(["ninja", "-t", "inputs", *targets], cwd=BUILD, text=True)
    # These project targets have no generated-code or test-execution prerequisites.
    # Never invoke a link/discovery target while the exportable cache is writable.
    objects = compiler_targets(graph, inputs)
    run(["ninja", *objects], BUILD, BUILD.parent / "compile.log", 100)
    ninja_work(BUILD.parent / "compile.log")
    print("KL_COMPILED", time.time())
    print("KL_COMPILER_READY")


def coupled_tests(registered):
    return any(
        p["name"].startswith(("FIXTURES_", "RESOURCE_")) or p["name"] in ("DEPENDS", "RUN_SERIAL")
        for t in registered
        for p in t.get("properties", [])
    )


def split_tests(registered, costs, count):
    """Longest processing time first, two independent CTest slots per Pod."""
    if count < 2 or len(registered) < count or coupled_tests(registered):
        return []
    names = [t["name"] for t in registered]
    if len(set(names)) != len(names):
        raise ValueError("Ambiguous CTest names")
    slots = [0.0] * (count * 2)
    groups = [[] for _ in range(count)]
    for name in sorted(names, key=lambda n: (-costs.get(n, 0), n)):
        i = min(range(len(slots)), key=lambda j: slots[j])
        groups[i % count].append(name)
        slots[i] += max(0.001, costs.get(name, 0))
    return groups


def plan_shards(suites, costs, count):
    if count < 2 or not costs or Path("/tests/passed-tests.json").exists():
        return
    candidates = []
    for suite in suites:
        if suite.endswith("/compile"):
            continue
        label = suite.replace("/", ".")
        folder = BUILD / suite
        registered = json.loads(subprocess.check_output(["ctest", "--show-only=json-v1"], cwd=folder))[
            "tests"
        ]
        times = {
            t["name"]: costs.get(hashlib.sha256((label + "\n" + t["name"]).encode()).hexdigest(), 0)
            for t in registered
        }
        # Avoid shipping an entire suite for a single slow, indivisible case.
        if sum(times.values()) - max(times.values(), default=0) < 60:
            continue
        parts = split_tests(registered, times, count)
        if parts:
            candidates.append((sum(times.values()), suite, parts, registered))
    if not candidates:
        return
    _, suite, parts, registered = max(candidates, key=lambda x: x[0])
    prioritize(BUILD / suite, suite.replace("/", "."), registered, costs)
    plan = BUILD / "kl-plan.json"
    plan.write_text(json.dumps(dict(suite=suite, parts=parts)))
    files = {plan, BUILD / "zmkernel/libzmkernel.so"}
    # A CMake -P test may receive the path of an auxiliary executable as a definition.
    for case in registered:
        for arg in case.get("command", []):
            target = Path(arg.partition("=")[-1] if arg.startswith("-D") else arg)
            if target.is_relative_to(BUILD) and target.is_file():
                files.add(target)
    files.update((BUILD / suite).rglob("*.cmake"))
    archive = BUILD.parent / "shards.tar.gz"
    with tarfile.open(archive, "w:gz", compresslevel=1) as tar:
        for path in sorted(files):
            if not path.is_file() or path.resolve() != path:
                raise ValueError(f"Invalid test input {path}")
            tar.add(path, arcname=str(path.relative_to(BUILD)), recursive=False)
    with archive.open("rb") as stream:
        print("KL_SHARDS", hashlib.file_digest(stream, "sha256").hexdigest())


def run_partition(index, count, digest):
    source = Path("/tests/shards.tar.gz")
    with source.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
            raise ValueError("Shard input transfer mismatch")
        if index:
            stream.seek(0)
            BUILD.mkdir()
            with tarfile.open(fileobj=stream, mode="r:gz") as tar:
                for entry in tar:
                    if not entry.isfile():
                        raise ValueError("Unexpected partition file")
                    tar.extract(entry, BUILD, filter="data")
    plan = json.loads((BUILD / "kl-plan.json").read_bytes())
    directory = BUILD / plan["suite"]
    meta = json.loads(subprocess.check_output(["ctest", "--show-only=json-v1"], cwd=directory))
    cases = {t["name"]: t["command"] for t in meta["tests"]}
    names = [n for group in plan["parts"] for n in group]
    if (
        len(plan["parts"]) != count
        or len(cases) != len(meta["tests"])
        or len(names) != len(cases)
        or set(names) != cases.keys()
        or coupled_tests(meta["tests"])
    ):
        raise ValueError("Changed test registration or invalid partition")
    print("KL_PARTITION", plan["suite"], index, len(plan["parts"][index]))
    execute_ctest(
        directory,
        cases,
        set(plan["parts"][index]),
        BUILD.parent / "partition.log",
        BUILD.parent / "partition.xml",
    )


def merge_partitions(parts, files, selected, report):
    """Check exact one-to-one membership and status before accepting any shard result."""
    root = ET.Element("testsuite")
    rows = {}
    elapsed = 0
    for group, (path, digest) in zip(parts, files, strict=True):
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError("Partition checksum mismatch")
        doc = ET.fromstring(data)
        cases = doc.findall(".//testcase")
        if len(cases) != len(group) or {case.attrib["name"] for case in cases} != set(group):
            raise ValueError("Incomplete partition")
        elapsed = max(elapsed, float(doc.attrib["time"]))
        for case in cases:
            name = case.attrib["name"]
            if (
                name in rows
                or case.find("failure") is not None
                or case.find("error") is not None
                or (case.get("status") != "run" and case.find("skipped") is None)
            ):
                raise ValueError("Duplicate or unsuccessful partition result")
            rows[name] = case
    if rows.keys() != selected:
        raise ValueError("Missing or unexpected tests across partitions")
    passed = {n for n, r in rows.items() if r.get("status") == "run" and r.find("skipped") is None}
    if not passed:
        raise ValueError("No executed tests")
    root.extend(rows.values())
    root.attrib.update(
        tests=str(len(rows)),
        skipped=str(len(rows) - len(passed)),
        failures="0",
        errors="0",
        time=str(elapsed),
    )
    ET.ElementTree(root).write(report, encoding="utf-8", xml_declaration=True)
    return passed


def replay_failures(mounts, selected):
    """Resolve suite labels only against checked-in baseline directories. Never run candidate code."""
    allowed = {
        str(path.relative_to(SOURCE)).replace("/", "."): str(path.relative_to(SOURCE))
        for path in [*SOURCE.glob("zmkernel/test/*"), SOURCE / "zmverifier/test"]
        if path.is_dir() and not path.is_symlink() and (path / "CMakeLists.txt").is_file()
    }
    groups = {}
    for label, name in selected:
        if label not in allowed or name in groups.get(label, set()):
            raise ValueError("Unknown or duplicate control case")
        groups.setdefault(label, set()).add(name)
    if not groups:
        raise ValueError("No control cases")
    os.environ.update(OMP_NUM_THREADS="2", OMP_WAIT_POLICY="PASSIVE")
    targets = [allowed[label] + "/all" for label in groups]
    run(["bash", mounts["build"]["target"], *targets], SOURCE, BUILD.parent / "build-test.log", 100)
    failures = False
    for label, names in groups.items():
        directory = BUILD / allowed[label]
        registered = json.loads(
            subprocess.check_output(["ctest", "--show-only=json-v1"], cwd=directory)
        )["tests"]
        cases = [test["name"] for test in registered]
        if len(cases) != len(set(cases)) or not names.issubset(cases) or coupled_tests(registered):
            raise ValueError("Control needs unambiguous independent native tests")
        log = BUILD.parent / ("ctest-" + label + ".log")
        try:
            execute_ctest(directory, cases, names, log, log.with_suffix(".xml"))
        except SystemExit as exc:
            if exc.code != 101:
                raise
            failures = True
    print("KL_CONTROL_COMPLETE")
    if failures:
        raise SystemExit(101)


def runtime_key(binary, cwd, changes, libraries):
    """Only the standalone, fixed-argument suites. Data and build-rule edits opt out."""
    if not changes or not all(
        re.fullmatch(r"zmkernel/(?:test|src|include)/[a-zA-Z0-9_/-]+\.(?:cpp|cc|cxx|hpp|h)", path)
        for path in changes
    ):
        return None
    try:
        resolved = subprocess.run(
            ["ldd", str(binary)], cwd=cwd, capture_output=True, text=True, timeout=10, check=True
        ).stdout
        paths = {binary.resolve(strict=True)}
        for line in resolved.splitlines():
            line = line.strip()
            if line.startswith("linux-vdso"):
                continue
            item = line.split(" => ")[-1].rsplit(" (", 1)[0]
            if not item.startswith("/"):
                return None
            path = Path(item).resolve(strict=True)
            if path.is_relative_to(BUILD):
                paths.add(path)
            elif not any(path.is_relative_to(root) for root in ("/usr", "/lib", "/lib64")):
                # An undeclared mount could be changed outside this run.
                return None
            elif not os.statvfs(path).f_flag & os.ST_RDONLY:
                paths.add(path)
        if (BUILD / "zmkernel/libzmkernel.so").resolve(strict=True) not in paths:
            return None
        for path in paths - libraries.keys():
            with path.open("rb") as f:
                libraries[path] = hashlib.file_digest(f, "sha256").hexdigest()
        # Image, toolchain, command and verifier are pinned for the round. Include
        # the invocation and actual linked build products, not the checkout tree.
        inputs = [str(cwd), str(binary), sorted((str(p), libraries[p]) for p in paths)]
        return hashlib.sha256(json.dumps(inputs).encode()).hexdigest()
    except (OSError, subprocess.SubprocessError):
        return None


def main():
    changes = json.loads(Path("/tests/changes.json").read_bytes())
    mode = os.environ.get("KL_TEST_SCOPE", "full")
    if mode not in ("targeted", "full"):
        raise ValueError("Invalid test scope")
    print("KL_TEST_SCOPE", mode)
    suites, tests = scope(changes, SOURCE)
    print("KL_SCOPE", json.dumps(suites))
    mounts = json.loads(Path("/tests/mounts.json").read_bytes())
    paths = [mounts[key]["target"] for key in ("occt", "occtSdk", "parasolid", "models", "build")]
    for path in ("/work", *paths, "/kl-ccache"):
        if path == "/kl-ccache" and not Path(path).exists():
            continue
        if not os.statvfs(path).f_flag & os.ST_RDONLY:
            raise SystemExit(125)
    print("Read-only checkout and references verified")
    targets = list(CORE)
    for suite in suites:
        targets.append("zmkernel_header_compile_test" if suite.endswith("/compile") else suite + "/all")
    phase = os.getenv("KL_TEST_PHASE", "all")
    expected = os.environ.get("KL_BUILD_RESTORE")
    cache = os.environ.get("KL_BUILD_CACHE")
    build_log = BUILD.parent / "build-test.log"
    receipt = None
    os.environ.pop("LC_CTYPE", None)
    if phase == "control":
        replay_failures(mounts, json.loads(Path("/tests/control.json").read_bytes()))
        return
    if phase == "compile":
        compile_objects(mounts, suites, targets)
        return
    if phase == "shard":
        os.environ.update(OMP_NUM_THREADS="2", OMP_WAIT_POLICY="PASSIVE")
        run_partition(
            int(os.environ["KL_SHARD_INDEX"]),
            int(os.environ["KL_TEST_SHARDS"]),
            os.environ["KL_SHARD_DIGEST"],
        )
        return
    if phase not in ("build", "test", "all"):
        raise ValueError("Unknown verification phase")
    if phase != "test":
        print("KL_START", time.time())
        # CPython may inject LC_CTYPE=C.UTF-8. Match the direct shell build's ccache key.
        receipt = None
        if expected:
            receipt = snapshot(BUILD, Path(cache), expected)
            # Reuse the configured tree and its compiler launchers. Let Ninja
            # decide whether any target still needs work.
            build = ["cmake", "--build", BUILD, "--target", *targets]
        else:
            query = BUILD / ".cmake/api/v1/query"
            query.mkdir(parents=True, exist_ok=True)
            (query / "codemodel-v2").touch()
            build = ["bash", mounts["build"]["target"], *targets]
        costs = configure_costs(BUILD, suites, HISTORY)
        run(build, SOURCE, build_log, 100)
        ninja_work(build_log)
        print("KL_BUILT", time.time())
        if cache and not expected:
            receipt = snapshot(BUILD, Path(cache))
            print("KL_SNAPSHOT", time.time())
        if phase == "build":
            if receipt:
                print(receipt)
            plan_shards(suites, costs, int(os.environ["KL_TEST_SHARDS"]))
            print("KL_BUILD_READY")
            print("KL_TESTING", time.time())
            return
    else:
        costs = json.loads(HISTORY.read_bytes()) if HISTORY.is_file() else {}
    partitions = {}
    if digests := json.loads(os.environ.get("KL_SHARD_REPORTS", "[]")):
        plan = json.loads((BUILD / "kl-plan.json").read_bytes())
        reports = [(Path(f"/tests/partition-{i}.xml"), d) for i, d in enumerate(digests)]
        partitions[plan["suite"]] = (plan["parts"], reports)
    plans = []
    binaries = owners(BUILD, tests, changes, plans)
    previous = {}
    reused = []
    evidence = Path("/tests/passed-tests.json")
    if mode == "full" and expected and evidence.is_file():
        # Fall back to the complete selection after any actual rebuild.
        if build_log.read_bytes().rstrip().endswith(b"ninja: no work to do."):
            for suite, name in json.loads(evidence.read_bytes()):
                previous.setdefault(suite, set()).add(name)
    # Use the project's four cores for two concurrent CTest processes. Keep
    # explicit thread counts in tests intact and avoid spinning between regions.
    os.environ.update(OMP_NUM_THREADS="2", OMP_WAIT_POLICY="PASSIVE")
    if phase == "all":
        print("KL_TESTING", time.time())
    offers = Path("/tests/suite-offers.json")
    enabled = offers.is_file()
    available = set(map(tuple, json.loads(offers.read_bytes()))) if enabled else set()
    declarations, libraries = {}, {}
    for target in CORE:
        folder = "zmkernel/test/" + ("diagnostic" if target.startswith("diagnostic") else "simple")
        if folder in suites:
            continue
        if target in previous:
            names = [case for _, _, case in catch_cases(BUILD / "bin/Release" / target)]
            if len(names) == len(previous[target]) and set(names) == previous[target]:
                reused.extend((target, name) for name in names)
                continue
        if enabled:
            key = runtime_key(BUILD / "bin/Release" / target, BUILD / folder, changes, libraries)
            if key:
                reuse = (target, key) in available
                declarations[target] = [key, reuse]
                if reuse:
                    print("Reusing native report", target)
                    continue
        print("Running", target)
        log = BUILD.parent / (target + ".log")
        xml = BUILD.parent / f"catch-{target}.xml"
        run(
            [
                BUILD / "bin/Release" / target,
                "--reporter",
                "console",
                "--reporter",
                f"XML::out={xml}",
                "--durations",
                "yes",
            ],
            BUILD / folder,
            log,
            101,
        )
        summary = [s for s in log.read_text(errors="replace").splitlines() if "All tests passed" in s]
        if not summary:
            raise ValueError(f"No passing test summary: {target}")
        print(summary[-1])
    for suite in suites:
        if not suite.endswith("/compile"):
            label = suite.replace("/", ".")
            log = BUILD.parent / ("ctest-" + label + ".log")
            reused_cases = run_tests(
                BUILD / suite,
                binaries,
                log,
                costs,
                changes=changes,
                full=mode == "full",
                previous=previous.get(label, ()),
                partition=partitions.pop(suite, None),
            )
            reused.extend((label, name) for name in sorted(reused_cases))
    missing = [name for name, paths in binaries.items() if paths]
    if missing:
        raise ValueError(f"Changed tests not executed by CTest: {missing}")
    if partitions:
        raise ValueError("Unused partition evidence")
    print("KL_TESTED", time.time())
    if reused:
        (BUILD.parent / "reused-tests.json").write_text(json.dumps(reused))
        print("KL_REUSED_TESTS", len(reused))
    library = Path("/out/base/libzmkernel.so")
    if plans and (not expected or mode == "targeted") and library.is_file():
        pairs = comparisons(plans, library, BUILD)
        print("KL_COMPARISON", json.dumps(pairs, ensure_ascii=False))
        print("KL_COMPARED", time.time())
    if receipt:
        print(receipt)
    if enabled:
        print("KL_SUITE_INPUTS", json.dumps(declarations))
    if phase == "test":
        print("KL_TESTS_COMPLETE")


if __name__ == "__main__":
    try:
        main()
    except ValueError as exc:
        print(exc, file=sys.stderr)
        sys.exit(102)
