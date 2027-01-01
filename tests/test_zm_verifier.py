"""Exercise the project-owned verifier against a native out-of-tree CMake/CTest build."""

import os
import runpy
import subprocess
from pathlib import Path

import pytest

verifier = runpy.run_path(str(Path(__file__).parents[1] / "examples/zmproject/verify.py"))


def test_build_snapshot_does_not_carry_test_writes(tmp_path):
    build = tmp_path / "build"
    build.mkdir()
    (build / "binary").write_text("original")
    stamp = 1798477966582787211
    os.utime(build / "binary", ns=(stamp, stamp))
    archive = tmp_path / "cache"
    archive.mkdir()
    digest = verifier["snapshot"](build, archive).split()[-1]
    (build / "binary").write_text("changed during testing")
    (build / "result.xml").write_text("old output")
    restored = tmp_path / "fresh"
    with pytest.raises(SystemExit) as error:
        verifier["snapshot"](restored, archive, digest)
    assert error.value.code == 125

    command = [
        "bwrap",
        "--ro-bind",
        "/",
        "/",
        "--bind",
        str(tmp_path),
        str(tmp_path),
        "--ro-bind",
        str(archive),
        str(archive),
        "python3",
        "-I",
        "-c",
        "import runpy, sys; from pathlib import Path; "
        "runpy.run_path(sys.argv[1])['snapshot'](Path(sys.argv[2]),Path(sys.argv[3]),sys.argv[4])",
        verifier["__file__"],
        str(restored),
        str(archive),
    ]
    assert subprocess.run([*command, "0" * 64], capture_output=True).returncode == 125
    assert not restored.exists()
    subprocess.run([*command, digest], check=True)
    assert (restored / "binary").read_text() == "original"
    assert (restored / "binary").stat().st_mtime_ns == stamp
    assert not (restored / "result.xml").exists()


def test_select_changed_modules_and_new_tests(tmp_path):
    new = "zmkernel/test/mass_property/new test.cpp"
    (tmp_path / new).parent.mkdir(parents=True)
    (tmp_path / new).touch()
    suites, sources = verifier["scope"](
        [
            "zmkernel/src/io/step/import.cpp",
            "zmkernel/include/zmkernel/algorithm/wire/a.h",
            "zmkernel/test/diagnostic/removed.cpp",
            new,
            "zmverifier/src/verify.cpp",
        ],
        tmp_path,
    )
    assert set(suites) == {
        "zmkernel/test/step-io",
        "zmkernel/test/mass_property",
        "zmkernel/test/topology",
        "zmkernel/test/diagnostic",
        "zmverifier/test",
    }
    assert sources == {new}
    assert verifier["scope"]([], tmp_path) == ([], set())
    with pytest.raises(ValueError):
        verifier["scope"](["../../bad"], tmp_path)


def test_native_ctest_requires_real_changed_target(tmp_path):
    src = tmp_path / "src"
    build = tmp_path / "build"
    module = Path("zmkernel/test/step-io")
    folder = src / module
    folder.mkdir(parents=True)
    (src / "CMakeLists.txt").write_text(
        f"cmake_minimum_required(VERSION 3.24)\nproject(sample)\nenable_testing()\nadd_subdirectory({module})\n"
    )
    (folder / "CMakeLists.txt").write_text(
        "add_executable(suite a.cpp b.cpp)\nadd_test(NAME check COMMAND suite)\n"
        "add_executable(unregistered extra.cpp)\n"
    )
    (folder / "a.cpp").write_text("int run(); int main() { return run(); }")
    (folder / "b.cpp").write_text("int run() { return 0; }")
    (folder / "extra.cpp").write_text("int main() { return 0; }")
    query = build / ".cmake/api/v1/query/codemodel-v2"
    query.parent.mkdir(parents=True)
    query.touch()
    subprocess.run(["cmake", "-S", src, "-B", build, "-G", "Ninja"], check=True)
    subprocess.run(["cmake", "--build", build, "--target", str(module / "all")], check=True)
    with pytest.raises(ValueError, match="missing from CMake"):
        verifier["owners"](build, {str(module / "omitted.cpp")})
    wanted = {str(module / "b.cpp"), str(module / "extra.cpp")}
    binaries = verifier["owners"](build, wanted)
    verifier["run_tests"](build / module, binaries, tmp_path / "tests.log")
    assert not binaries[str(module / "b.cpp")]
    assert binaries[str(module / "extra.cpp")]
    # A different registered case in the same binary does not prove the new case ran.
    regression = {"new.cpp": {str(build / module / "suite"): {"new test": True}}}
    with pytest.raises(ValueError, match="Missing or skipped Catch2 cases"):
        verifier["run_tests"](build / module, regression, tmp_path / "sibling.log")
    assert verifier["catch_argument"]("a,b[1]") == r"a\,b\[1\]"
    (folder / "b.cpp").write_text("int run() { return 1; }")
    subprocess.run(["cmake", "--build", build, "--target", "suite"], check=True)
    with pytest.raises(SystemExit) as exc:
        verifier["run_tests"](build / module, binaries, tmp_path / "fail.log")
    assert exc.value.code == 101


def test_skips_are_checked_against_regression_source(tmp_path):
    (tmp_path / "CTestTestfile.cmake").write_text(
        'add_test("prefix.existing" "/bin/true" "existing")\n'
        'set_tests_properties("prefix.existing" PROPERTIES SKIP_RETURN_CODE 0)\n'
        'add_test("prefix.added" "/bin/true" "added")\n'
    )
    changed = {"test.cpp": {"/bin/true": {"existing": False, "added": True}}}
    verifier["run_tests"](tmp_path, changed, tmp_path / "first.log")
    assert not changed["test.cpp"]
    changed = {"test.cpp": {"/bin/true": {"existing": True, "added": False}}}
    with pytest.raises(ValueError, match="Missing or skipped Catch2 cases"):
        verifier["run_tests"](tmp_path, changed, tmp_path / "second.log")


def test_parallel_ctest_uses_prior_costs_and_keeps_every_case(tmp_path, monkeypatch):
    import json
    import os
    import re

    from kernel_lab import timings

    # One static test, two cases discovered at test time and a new case.
    src = tmp_path / "src"
    directory = src / "step-io"
    directory.mkdir(parents=True)
    (src / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.24)\nproject(test NONE)\nenable_testing()\n"
        "add_subdirectory(step-io)\n"
    )
    (directory / "CMakeLists.txt").write_text(
        'set_property(DIRECTORY APPEND PROPERTY TEST_INCLUDE_FILES "${CMAKE_CURRENT_SOURCE_DIR}/discover.cmake")\n'
        'add_test(NAME "static test" COMMAND "/bin/true")\n'
    )
    (directory / "discover.cmake").write_text(
        'add_test("new case" "/bin/true")\n'
        'add_test("fast test" "/bin/true")\n'
        'add_test([==[slow ]=] test]==] "/bin/true")\n'
    )
    folder = tmp_path / "cache"
    timings.publish(
        folder,
        "step-io",
        [
            dict(name=name, seconds=n, status="passed")
            for name, n in [("fast test", 1), ("static test", 2), ("slow ]=] test", 3), ("gone", 4)]
        ],
    )
    history = tmp_path / "history.json"
    history.write_text(json.dumps(timings.history(folder)))
    for key in ("KL_CTEST_INCLUDE", "KL_CTEST_HISTORY", "KL_CTEST_SUITES"):
        monkeypatch.setenv(key, "")
    build = tmp_path / "build"
    costs = verifier["configure_costs"](build, ["step-io"], history)
    subprocess.run(
        [
            "cmake",
            "-S",
            src,
            "-B",
            build,
            "-DCMAKE_PROJECT_TOP_LEVEL_INCLUDES=" + os.environ["KL_CTEST_INCLUDE"],
        ],
        check=True,
    )
    log = tmp_path / "ctest-step-io.log"
    verifier["run_tests"](build / "step-io", {}, log, costs)
    starts = re.findall(r"^\s*Start\s+\d+: (.*)$", log.read_text(), re.M)
    assert starts[:2] == ["slow ]=] test", "static test"]
    assert set(starts) == {"slow ]=] test", "static test", "new case", "fast test"}
    assert len(list(timings.cases(log.with_suffix(".xml").read_bytes(), "ctest", "step-io"))) == 4


def test_native_targeted_runs_regressions_and_controls_but_full_exposes_unrelated_failure(tmp_path):
    import xml.etree.ElementTree as ET

    (tmp_path / "CTestTestfile.cmake").write_text(
        'add_test("unrelated" "/bin/false")\n'
        'add_test("step curve 1" "/bin/true" "step curve 1")\n'
        'add_test("step curve 2" "/bin/true" "step curve 2")\n'
        'add_test("new, [case]" "/bin/true" "new")\n'
        'add_test("changed" "/bin/true" "body")\n'
        'add_test("old" "/bin/true" "old")\n'
    )
    name = "zmkernel/test/step-io/step_curve.cpp"
    changes = {name: [(12, 1), (30, 1)]}
    expected = verifier["changed_cases"](
        [(name, 10, "body"), (name, 20, "old"), (name, 30, "new")], name, changes[name]
    )
    assert expected == {"body": True, "old": False, "new": True}
    binaries = {name: {"/bin/true": expected}}
    log = tmp_path / "ctest-step-io.log"
    verifier["run_tests"](tmp_path, binaries, log, changes=changes, full=False)
    assert not binaries[name]
    result = ET.parse(log.with_suffix(".xml"))
    assert {case.get("name") for case in result.iter("testcase")} == {
        "step curve 1",
        "step curve 2",
        "new, [case]",
        "changed",
    }
    with pytest.raises(SystemExit) as exc:
        verifier["run_tests"](tmp_path, {}, tmp_path / "full.log", changes=changes)
    assert exc.value.code == 101
    with (tmp_path / "CTestTestfile.cmake").open("a") as f:
        f.write('set_tests_properties("new, [case]" PROPERTIES SKIP_RETURN_CODE 0)\n')
    with pytest.raises(ValueError, match="Missing or skipped"):
        verifier["run_tests"](
            tmp_path, {name: {"/bin/true": expected}}, log, changes=changes, full=False
        )


def test_full_ctest_excludes_only_proven_cases_and_checks_new_failures(tmp_path):
    import xml.etree.ElementTree as ET

    module = tmp_path / "CTestTestfile.cmake"
    module.write_text(
        'add_test("already, [covered]" "/bin/true" "covered")\n'
        'add_test("new (test)" "/bin/true" "new")\n'
    )
    log = tmp_path / "ctest-sample.log"
    previous = {"already, [covered]", "no longer registered"}
    changed = {"test.cpp": {"/bin/true": {"covered": True}}}
    used = verifier["run_tests"](tmp_path, changed, log, previous=previous)
    assert used == {"already, [covered]"} and not changed["test.cpp"]
    xml = ET.parse(log.with_suffix(".xml"))
    assert [c.get("name") for c in xml.iter("testcase")] == ["new (test)"]
    with module.open("a") as f:
        f.write('add_test("fresh failure" "/bin/false")\n')
    with pytest.raises(SystemExit) as exc:
        verifier["run_tests"](tmp_path, {}, log, previous=previous)
    assert exc.value.code == 101


def test_full_ctest_keeps_fixtures_and_handles_all_covered(tmp_path):
    module = tmp_path / "CTestTestfile.cmake"
    module.write_text('add_test("setup" "/bin/true")\n')
    log = tmp_path / "ctest-sample.log"
    run = verifier["run_tests"]
    assert run(tmp_path, {}, log, previous={"setup"}) == {"setup"}
    assert not log.exists()
    with module.open("a") as f:
        f.write('set_tests_properties("setup" PROPERTIES FIXTURES_SETUP data)\n')
        f.write('add_test("new" "/bin/true")\n')
        f.write('set_tests_properties("new" PROPERTIES FIXTURES_REQUIRED data)\n')
    assert not run(tmp_path, {}, log, previous={"setup"})
    assert "setup" in log.read_text()


def test_all_core_cases_selected_and_new_cmake_registration_required():
    cases = {str(i): ["/bin/vector_length_test", f"case{i}"] for i in range(20)}
    cases["new-static"] = ["/bin/true"]
    assert set(cases) <= verifier["targeted"](cases, {}, {})
    meta = {
        "tests": [{"name": "old-static", "backtrace": 0}, {"name": "new-static", "backtrace": 1}],
        "backtraceGraph": {
            "files": ["/work/test/CMakeLists.txt"],
            "nodes": [{"file": 0, "line": 8}, {"file": 0, "line": 12}],
        },
    }
    assert verifier["changed_registrations"](meta, {"test/CMakeLists.txt": [(11, 2)]}) == {"new-static"}


@pytest.mark.parametrize("executable", ["/usr/bin/true", "/usr/bin/false"])
def test_control_resolves_only_exact_baseline_registration(tmp_path, monkeypatch, executable, capsys):
    replay = verifier["replay_failures"]
    source = tmp_path / "work"
    build = tmp_path / "out/build"
    suite = "zmkernel/test/simple"
    label = suite.replace("/", ".")
    for root in (source, build):
        (root / suite).mkdir(parents=True)
    (source / suite / "CMakeLists.txt").touch()
    (build / suite / "CTestTestfile.cmake").write_text(
        'add_test("case 1" "/usr/bin/false")\n'
        f'add_test("case [1]" "{executable}")\n'
        'add_test("other" "/usr/bin/false")\n'
    )
    monkeypatch.setitem(replay.__globals__, "SOURCE", source)
    monkeypatch.setitem(replay.__globals__, "BUILD", build)
    monkeypatch.setattr(os, "environ", os.environ.copy())
    recipe = tmp_path / "build.sh"
    recipe.write_text('test "$1" = "zmkernel/test/simple/all"\n')
    mounts = {"build": dict(target=str(recipe))}
    if executable.endswith("true"):
        replay(mounts, [(label, "case [1]")])
    else:
        with pytest.raises(SystemExit) as error:
            replay(mounts, [(label, "case [1]")])
        assert error.value.code == 101
    assert "KL_CONTROL_COMPLETE" in capsys.readouterr().out.splitlines()
    xml = (build.parent / f"ctest-{label}.xml").read_text()
    assert 'name="case [1]"' in xml and 'name="case 1"' not in xml and 'name="other"' not in xml
    for selection in [[("..", "wrong")], [(label, "missing")], [(label, "case [1]")] * 2]:
        with pytest.raises(ValueError):
            replay(mounts, selection)


def test_prelink_selection_includes_always_on_tests_and_cuda_but_no_hooks():
    graph = "\n".join(
        [
            "zmkernel/CMakeFiles/zmkernel.dir/src/gpu.cu.o: CUDA_COMPILER__kernel",
            "zmkernel/test/diagnostic/CMakeFiles/diagnostic_detect_tests.dir/check.cpp.o: CXX_COMPILER__tests",
            "zmkernel/test/simple/CMakeFiles/test.dir/sample.cpp.o: CXX_COMPILER__sample",
            "vendor/CMakeFiles/dependency.dir/extra file.c.o: C_COMPILER__dependency",
            "zmkernel/test/other/CMakeFiles/ignore.dir/ignore.cpp.o: CXX_COMPILER__ignore",
            "zmkernel/test/simple/CMakeFiles/test.dir/side_effect.o: CUSTOM_COMMAND",
            "zmkernel/test/simple/CMakeFiles/test.dir/link.o: CXX_EXECUTABLE_LINKER__sample",
        ]
    )
    paths = [line.split(":")[0] for line in graph.splitlines()]
    inputs = "\n".join([*paths[:3], f"'{paths[3]}'", *paths[5:], "vendor/source.c"])
    assert verifier["compiler_targets"](graph, inputs) == paths[:4]


def test_standalone_evidence_follows_real_elf_inputs(tmp_path, monkeypatch):
    runtime = verifier["runtime_key"]
    build = tmp_path / "build"
    libs = build / "zmkernel"
    libs.mkdir(parents=True)
    monkeypatch.setitem(runtime.__globals__, "BUILD", build)
    binary = build / "native"
    library = libs / "libzmkernel.so"
    changes = {"zmkernel/test/other/case.cpp": []}

    def link(value):
        subprocess.run(
            ["gcc", "-shared", "-fPIC", "-x", "c", "-", "-o", library],
            input=f"int value(void){{return {value};}}",
            text=True,
            check=True,
        )

    def compile_main(value):
        subprocess.run(
            ["gcc", "-x", "c", "-", "-o", binary, f"-L{libs}", "-lzmkernel", f"-Wl,-rpath,{libs}"],
            input=f"int value(void); int main(void){{return value()+{value};}}",
            text=True,
            check=True,
        )

    link(1)
    compile_main(0)
    initial = runtime(binary, build, changes, {})
    assert initial and initial == runtime(binary, build, changes, {})
    link(2)
    linked = runtime(binary, build, changes, {})
    assert linked and initial != linked
    compile_main(1)
    rebuilt = runtime(binary, build, changes, {})
    assert rebuilt and rebuilt != linked
    assert not runtime(binary, build, {"fixtures/model.step": []}, {})
    library.unlink()
    assert not runtime(binary, build, changes, {})
