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


def run_tests(directory, binaries, log, costs=None, *, changes=None, full=True):
    meta = json.loads(subprocess.check_output(["ctest", "--show-only=json-v1"], cwd=directory))
    registered = meta["tests"]
    cases = {t["name"]: t.get("command", []) for t in registered}
    if not cases or len(cases) != len(registered) or any(not cmd for cmd in cases.values()):
        raise ValueError(f"Missing or ambiguous CTest registration: {directory}")
    report = log.with_suffix(".xml")
    suite = log.stem.removeprefix("ctest-")
    if costs:
        prioritize(directory, suite, registered, costs)
    selected = cases.keys()
    selection = []
    required = changed_registrations(meta, changes or {})
    if not full:
        selected = targeted(cases, binaries, changes or {}) | required
        # CTest 3.28 uses one-based indices. Names may contain regex metacharacters.
        indices = [str(i) for i, name in enumerate(cases, 1) if name in selected]
        if not indices:
            raise ValueError(f"No matching CTest cases: {directory}")
        selection = ["-I", "0,0,0," + ",".join(indices)]
    print(f"Selected {directory.name}: {len(selected)} of {len(cases)}")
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
    if required - passed:
        raise ValueError(f"Missing or skipped CTest registrations: {sorted(required - passed)}")
    print(f"CTest {directory.name}: {len(passed)} passed, {len(actual) - len(passed)} skipped")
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
    except (OSError, tarfile.TarError, ValueError, subprocess.CalledProcessError) as exc:
        print("Build snapshot unavailable", exc, file=sys.stderr)
        raise SystemExit(125) from exc


def transfer(build, directory, expected):
    """Freeze before any test. Restore into a fresh private build tree."""
    archive = directory / "build.tar"
    if expected:
        if not os.statvfs(directory).f_flag & os.ST_RDONLY:
            raise ValueError("Build snapshot must be read-only")
    else:
        subprocess.run(["tar", "-C", build, "-cf", archive, "."], check=True)
    with archive.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if expected:
        if digest != expected:
            raise ValueError("Build snapshot checksum mismatch")
        with tarfile.open(archive, "r:") as bundle:
            bundle.extractall(build, filter="data")
    return f"KL_BUILD_{'RESTORED' if expected else 'SAVED'} {digest}"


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
    print("KL_START", time.time())
    # CPython may inject LC_CTYPE=C.UTF-8. Match the direct shell build's ccache key.
    os.environ.pop("LC_CTYPE", None)
    cache = os.environ.get("KL_BUILD_CACHE")
    expected = os.environ.get("KL_BUILD_RESTORE")
    receipt = None
    if expected:
        receipt = snapshot(BUILD, Path(cache), expected)
        print("KL_BUILT", time.time())
    else:
        query = BUILD / ".cmake/api/v1/query"
        query.mkdir(parents=True, exist_ok=True)
        (query / "codemodel-v2").touch()
    costs = configure_costs(BUILD, suites, HISTORY)
    if not expected:
        run(["bash", mounts["build"]["target"], *targets], SOURCE, BUILD.parent / "build-test.log", 100)
        print("KL_BUILT", time.time())
        if cache:
            receipt = snapshot(BUILD, Path(cache))
            print("KL_SNAPSHOT", time.time())
    plans = []
    binaries = owners(BUILD, tests, changes, plans)
    # Use the project's four cores for two concurrent CTest processes. Keep
    # explicit thread counts in tests intact and avoid spinning between regions.
    os.environ.update(OMP_NUM_THREADS="2", OMP_WAIT_POLICY="PASSIVE")
    print("KL_TESTING", time.time())
    for target in CORE:
        folder = "zmkernel/test/" + ("diagnostic" if target.startswith("diagnostic") else "simple")
        if folder in suites:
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
            log = BUILD.parent / ("ctest-" + suite.replace("/", ".") + ".log")
            run_tests(BUILD / suite, binaries, log, costs, changes=changes, full=mode == "full")
    missing = [name for name, paths in binaries.items() if paths]
    if missing:
        raise ValueError(f"Changed tests not executed by CTest: {missing}")
    print("KL_TESTED", time.time())
    library = Path("/out/base/libzmkernel.so")
    if plans and not expected and library.is_file():
        pairs = comparisons(plans, library, BUILD)
        print("KL_COMPARISON", json.dumps(pairs, ensure_ascii=False))
        print("KL_COMPARED", time.time())
    if receipt:
        print(receipt)


if __name__ == "__main__":
    try:
        main()
    except ValueError as exc:
        print(exc, file=sys.stderr)
        sys.exit(102)
