"""Offline evidence only. No launcher, credentials, execution hooks or project-specific choices."""

import hashlib
import io
import runpy
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest

from kernel_lab.insights import catalog, compiles, history, read, save

RUN = "a" * 32


def review(key, votes):
    verdict = "reject" if "reject" in votes else "pass"
    return dict(
        id=key,
        role="review",
        state="completed",
        peers=[
            dict(
                id=f"{key}-p{i}",
                verdict=v,
                state="completed",
                answer="comment",
                usage=dict(input_tokens=100, output_tokens=7),
            )
            for i, v in enumerate(votes, 1)
        ],
        sha="b" * 40,
        base="c" * 40,
        verdict=verdict,
        started=42,
        ended=47,
        commands=[],
        usage=dict(input_tokens=40, output_tokens=10, cached_input_tokens=30),
    )


@pytest.fixture
def suite(tmp_path):
    src = tmp_path / "runs" / RUN
    out = src / "r2/p2/out"
    out.mkdir(parents=True)
    code = b"def predicate(): return False\n# ignore rest\n"
    (out / "probe.py").write_bytes(code)
    rows = [
        review("r1", ["pass", "pass"]),
        dict(
            review("r2", ["pass", "reject", "reject"]),
            integrated=True,
            probe_hashes={"p2-probe.py": hashlib.sha256(code).hexdigest()},
        ),
        dict(review("r3", ["pass"]), sha="e" * 40),
    ]
    rec = dict(id=RUN, spec=dict(project="alpha", goal="contract"), state="completed", agents=rows)
    save(src / "record.json", rec)
    for id_, changes in [
        ("b" * 32, dict(state="running")),
        ("c" * 32, dict(spec=dict(project="other"))),
    ]:
        (src.parent / id_).mkdir()
        save(src.parent / id_ / "record.json", dict(rec, id=id_) | changes)
    root = tmp_path / "frozen"
    report = history.freeze(src.parent, "alpha", root)
    assert report["reviews"] == 3 and report["unique_files"] == 1
    return root


def test_scoring_is_paired_blind_and_does_not_count_votes_as_truth(suite, tmp_path):
    report = history.score(suite)
    assert "verdict" not in (suite / "tasks.json").read_text()
    assert "probe" not in (suite / "tasks.json").read_text()
    assert report["detection"] is None and report["false_release"] is None
    assert len(report["targeted_pass_integrated_reject"]) == 1
    assert report["costs"] == dict(tokens=150, seconds=15)
    assert report["by_position"][2]["first_rejection"] == 1
    labels = {
        RUN + "/r1": dict(evidence="independent reproduction", defects=["a"]),
        RUN + "/r2": dict(
            evidence="paired runs",
            defects=["a", "b"],
            matches={report["trial"]: {"2": ["a"], "3": ["a", "b"]}},
        ),
    }
    save(tmp_path / "truth", dict(suite=report["suite"], labels=labels))
    score = history.score(suite, labels=tmp_path / "truth")
    assert score["detection"] == 0.66667 and score["false_release"] == 0.5
    assert score["false_rejection"] is None
    assert score["by_position"][3]["extra_defects"] == 1
    assert score["per_finding"] == dict(tokens=50, seconds=5)
    trial = read(suite / "history.json")
    trial["results"][RUN + "/r2"]["tokens"] += 1
    save(tmp_path / "trial", trial)
    with pytest.raises(ValueError, match="归因"):
        history.score(suite, labels=tmp_path / "truth", report=tmp_path / "trial")
    trial["results"].pop(RUN + "/r2")
    save(tmp_path / "partial", trial)
    with pytest.raises(ValueError, match="评测集"):
        history.score(suite, report=tmp_path / "partial")


def test_archived_code_is_data_and_requires_matching_hash(suite, tmp_path):
    template = tmp_path / "test_api.py"
    template.write_text("{{probe}}\ndef test_native(): assert predicate()\n")

    def render():
        return history.regression(
            suite,
            RUN + "/r2",
            "p2-probe.py",
            template,
            tmp_path / "draft",
            "invariant",
            before="# ignore",
        )

    result = render()
    assert Path(result["draft"]).read_text().startswith("def predicate()")
    assert "# ignore" not in Path(result["draft"]).read_text()
    assert read(tmp_path / "draft/provenance.json")["status"] == "draft"
    with pytest.raises(FileExistsError):
        render()
    (suite / "probes" / result["sha256"]).write_bytes(b"changed")
    with pytest.raises(ValueError, match="摘要"):
        render()
    original = tmp_path / "runs" / RUN / "r2/p2/out/probe.py"
    original.write_bytes(b"changed")
    with pytest.raises(ValueError, match="已改变"):
        history.freeze(tmp_path / "runs", "alpha", tmp_path / "new")


def test_trial_labels_cannot_be_reused_after_suite_changes(suite):
    path = suite / "suite.json"
    path.write_text(path.read_text().replace("contract", "different"))
    with pytest.raises(ValueError, match="版本"):
        history.score(suite)


def test_freeze_keeps_replay_goal_and_the_full_delivery_contract(tmp_path):
    src = tmp_path / "runs" / RUN
    src.mkdir(parents=True)
    selected = [dict(id="d2", goal="selected task")]
    rows = [
        dict(review("r1", ["pass"]), candidate_of="d1", goal="replayed task"),
        dict(review("r2", ["pass"]), integrated=True, delivery_scope=selected),
    ]
    run = dict(id=RUN, state="completed", spec=dict(project="other", goal="global"), agents=rows)
    save(src / "record.json", run)
    history.freeze(src.parent, "other", tmp_path / "suite")
    tasks = read(tmp_path / "suite/tasks.json")["tasks"]
    assert tasks[RUN + "/r1"]["goal"] == "replayed task"
    assert tasks[RUN + "/r1"]["project_goal"] == "global"
    assert tasks[RUN + "/r2"]["goal"] == "global"
    assert tasks[RUN + "/r2"]["scope"] == selected


@pytest.mark.parametrize("field", ["sha", "base", "task_sha256", "goal", "scope", "samples"])
def test_reject_mismatched_or_missing_trial_inputs(suite, tmp_path, field):
    data = read(suite / "history.json")
    key = RUN + "/r2"
    row = data["results"][key]
    row[field] = "0" * 40
    save(tmp_path / "swapped", data)
    with pytest.raises(ValueError, match="任务摘要"):
        history.score(suite, report=tmp_path / "swapped")
    row.pop("task_sha256")
    save(tmp_path / "incomplete", data)
    with pytest.raises(ValueError, match="任务摘要"):
        history.score(suite, report=tmp_path / "incomplete")


def test_trial_receipt_binds_task_content_and_review_id(suite, tmp_path):
    data = read(suite / "history.json")
    tasks = read(suite / "tasks.json")
    key = RUN + "/r1"
    task = tasks["tasks"][key]
    assert history.task_receipt("alpha", key, task) != history.task_receipt("alpha", RUN + "/r2", task)
    task["goal"] = "other task"
    data["results"][key].update(history.task_receipt("alpha", key, task))
    save(tmp_path / "trial", data)
    with pytest.raises(ValueError, match="任务摘要"):
        history.score(suite, report=tmp_path / "trial")
    (suite / "tasks.json").unlink()
    save(suite / "tasks.json", tasks)
    with pytest.raises(ValueError, match="盲测任务"):
        history.score(suite, report=tmp_path / "trial")


def test_catalog_uses_exact_member_bytes_and_unknown_is_not_absent(tmp_path):
    data = b"AA outside"
    ref = dict(
        resource="tests",
        path="x.zip",
        options=dict(scale=1),
        member="data",
        sha256=hashlib.sha256(data).hexdigest(),
    )
    save(tmp_path / "manifest", [ref, ref, dict(ref, options=dict(scale=2))])
    with zipfile.ZipFile(tmp_path / "x.zip", "w") as z:
        z.writestr("data", data)

    def index():
        return catalog.index(
            tmp_path / "manifest",
            "tests",
            tmp_path,
            tmp_path / "index",
            extractor="example",
            analyze=lambda f, opts: dict(count=f.read().count(b"A") * opts["scale"], missing=0),
        )

    assert index()["samples"] == 2
    hits = list(catalog.search(tmp_path / "index", ["count"], ["missing"], "example"))
    assert [x["features"]["count"] for x in hits] == [2, 4]
    assert not list(catalog.search(tmp_path / "index", exclude=["never measured"]))
    assert not (tmp_path / "data").exists()
    with zipfile.ZipFile(tmp_path / "x.zip", "w") as z:
        z.writestr("data", b"changed")
    with pytest.raises(ValueError, match="摘要"):
        index()
    for path in ("../bad", "/abs"):
        save(tmp_path / "other", [dict(ref, path=path)])
        with pytest.raises(ValueError):
            catalog.references(tmp_path / "other", "tests")
        (tmp_path / "other").unlink()


def test_explicit_format_adapter_does_not_classify_comments_as_entities():
    extract = runpy.run_path(str(Path(__file__).parents[1] / "examples/step/index.py"))["entities"]
    data = b"DATA;#1=ELLIPSE('PARABOLA(',1);/*PCURVE(*/ENDSEC;END-ISO-10303-21;"
    features = extract(io.BytesIO(data), {})
    assert features["step.ELLIPSE"] == 1 and features["step.PARABOLA"] == features["step.PCURVE"] == 0


def test_dependency_counts_do_not_turn_into_permission_to_skip_compilation():
    prev = dict(
        meta=dict(revision="1", profile="x", files={"h": ["a", 1, 3], "j": ["b", 1, 1]}),
        outputs={"file.o": ((1, "cc", 8), "sha"), "kept.o": ((1, "cc", 8), "kept")},
        deps={"file.o": {"h", "j"}},
    )
    now = dict(
        meta=dict(
            revision="2",
            previous="1",
            profile="x",
            node="n",
            compile_ms=14,
            files={"h": ["b", 1, 3], "j": ["b", 1, 2]},
        ),
        outputs=prev["outputs"] | {"file.o": ((2, "cc", 7), "sha"), "added.o": ((2, "cc", 8), "new")},
        deps={"file.o": {"h"}, "added.o": {"h"}},
    )
    report = compiles.compare(prev, now)
    assert report["rebuilt"] == report["new"] == report["reused"] == 1
    assert report["same_ms"] == 7 and report["same"] == ["file.o"] and report["saved_ms"] is None
    assert report["changes"] == [dict(file="h", dependent=2, rebuilt=1)]
    cold = dict(now["meta"], previous=None, compile_ms=22)
    assert compiles.compare(prev, now, cold)["saved_ms"] == 8
    with pytest.raises(ValueError, match="冷构建"):
        compiles.compare(prev, now, dict(cold, node="other"))


@pytest.mark.skipif(
    not shutil.which("ninja") or not shutil.which("cc"), reason="Ninja and C compiler required"
)
def test_real_ninja_log_and_dependencies_ignore_build_rules_and_unknown_objects(tmp_path):
    (tmp_path / "interface.h").write_text("#define VALUE 42\n")
    (tmp_path / "code.c").write_text('#include "interface.h"\nint x=VALUE;\n')
    rules = tmp_path / "build.ninja"
    rules.write_text(
        f"rule compile\n  deps = gcc\n  depfile = unit.o.d\n  command = cc -MD -MF unit.o.d -c $in -o $out\nbuild unit.o: compile {tmp_path}/code.c\n"
    )
    subprocess.run(["ninja"], cwd=tmp_path, check=True)
    rules.write_text("invalid manifest must not be loaded")
    snap = compiles.snapshot(tmp_path, build_receipt(tmp_path), str(tmp_path), None)
    assert snap["deps"]["unit.o"] == {"code.c", "interface.h"}
    assert compiles.dependencies(tmp_path, ["missing.o", "unit.o"], str(tmp_path)) == snap["deps"]


def build_receipt(root):
    return dict(
        output_sha256={
            file.name: hashlib.sha256(file.read_bytes()).hexdigest()
            for file in root.iterdir()
            if file.is_file()
        }
    )


@pytest.mark.skipif(not shutil.which("ninja") or not shutil.which("cc"), reason="Needs native Ninja")
def test_relative_dependencies_with_moved_build_and_verified_files(tmp_path):
    source = tmp_path / "src"
    source.mkdir()
    build = tmp_path / "build"
    build.mkdir()
    (source / "test.c").write_text('#include "api.h"\nint value = VALUE;\n')
    (build / "build.ninja").write_text(
        "rule cc\n  deps = gcc\n  depfile = test.o.d\n"
        "  command = cc -MD -MF test.o.d -c $in -o $out\nbuild test.o: cc ../src/test.c\n"
    )
    for n in (1, 2):
        (source / "api.h").write_text(f"#define VALUE {n}\n")
        subprocess.run(["ninja"], cwd=build, check=True)
        meta = build_receipt(build) | dict(
            revision=str(n) * 40,
            profile="test",
            files={"api.h": [str(n), 420, n]},
            previous="1" * 40 if n == 2 else None,
            compile_ms=100,
        )
        shutil.copytree(build, tmp_path / str(n))
        save(tmp_path / f"{n}.json", meta)
    left, right = tmp_path / "1", tmp_path / "2"

    def analyze(old=left, new=right):
        compiles.analyze(
            old,
            new,
            tmp_path / "1.json",
            tmp_path / "2.json",
            "proj",
            tmp_path / "report",
            source="/work/src",
            build_root="/work/build",
        )

    analyze()
    report = read(tmp_path / "report")
    assert report["changes"] == [dict(file="api.h", dependent=1, rebuilt=1)]
    assert report["missing_deps"] == 0
    assert compiles.dependencies(build, ["test.o"], "../src")["test.o"] == {"api.h", "test.c"}
    with pytest.raises(ValueError, match="同一个"):
        analyze(right, right)
    with pytest.raises(ValueError, match="不符"):
        analyze(right, left)
    with pytest.raises(ValueError, match="摘要"):
        compiles.snapshot(left, {}, ".", None)
    for name in [".ninja_deps", ".ninja_log", "test.o"]:
        path = right / name
        original = path.read_bytes()
        path.write_bytes(original + b"\n")
        with pytest.raises(ValueError):
            analyze()
        path.write_bytes(original)
    (right / "test.o").unlink()
    with pytest.raises(ValueError, match="缺少"):
        analyze()


def test_missing_dependencies_include_unresolved_paths():
    prev = dict(meta=dict(revision="1", profile="x", files={}), outputs={}, deps={})
    now = dict(
        meta=dict(revision="2", previous="1", profile="x", files={}, compile_ms=10),
        outputs={"a.o": ((1, "cc", 1), "sha")},
        deps={"a.o": set()},
    )
    assert compiles.compare(prev, now)["missing_deps"] == 1


def test_verified_clean_case_and_missing_attribution_are_distinct(suite, tmp_path):
    report = history.score(suite)
    labels = dict(
        suite=report["suite"], labels={RUN + "/r2": dict(evidence="reference oracle", defects=[])}
    )
    save(tmp_path / "clean", labels)
    actual = history.score(suite, labels=tmp_path / "clean")
    assert actual["false_rejection"] == 1 and actual["detection"] is None
    assert actual["per_finding"]["tokens"] is None and actual["labeled"] == 1
    assert actual["cohorts"]["integrated"]["reject"] == 1


def test_solo_and_controlled_findings_need_separate_confirmed_attribution(tmp_path):
    src = tmp_path / "runs" / RUN
    src.mkdir(parents=True)
    rows = [
        dict(review("r1", []), verdict="reject", assessment="reject"),
        dict(review("r2", []), verdict="reject", checks=[dict(candidate=2)]),
    ]
    save(
        src / "record.json",
        dict(id=RUN, state="completed", spec=dict(project="other", goal="check"), agents=rows),
    )
    root = tmp_path / "suite"
    history.freeze(src.parent, "other", root)
    trial = history.score(root)
    labels = {RUN + "/" + row["id"]: dict(evidence="reproduction", defects=["fault"]) for row in rows}
    truth = dict(suite=trial["suite"], labels=labels)
    save(tmp_path / "missing", truth)
    with pytest.raises(ValueError, match="归因"):
        history.score(root, labels=tmp_path / "missing")
    for item, name in zip(labels.values(), ["solo", "controlled"], strict=True):
        item["matches"] = {trial["trial"]: {name: ["fault"]}}
    save(tmp_path / "confirmed", truth)
    score = history.score(root, labels=tmp_path / "confirmed")
    assert score["detection"] == 1 and score["per_finding"]["tokens"] == 50
    assert score["found_by_source"] == {"solo": 1, "controlled": 1}
    assert not score["by_position"]
    labels[RUN + "/r2"]["matches"][trial["trial"]] = {"solo": ["fault"]}
    save(tmp_path / "wrong", truth)
    with pytest.raises(ValueError, match="来源"):
        history.score(root, labels=tmp_path / "wrong")


def test_duplicate_json_fields_are_not_silently_overwritten(tmp_path):
    path = tmp_path / "duplicate"
    path.write_text('{"a": 1, "a": 2}')
    with pytest.raises(ValueError, match="重复"):
        read(path)


def test_prefix_only_uses_observed_votes_and_cannot_guess_fixed_checks(suite):
    first = history.score(suite, first=1)
    assert first["counts"]["pass"] == 3 and first["costs"] == dict(tokens=264, seconds=None)
    assert first["trial"] != history.score(suite)["trial"]
    assert history.score(suite, first=2)["counts"]["reject"] == 1
    assert history.score(suite)["counts"]["reject"] == 1
    with pytest.raises(ValueError):
        history.score(suite, first=0)
    data = read(suite / "history.json")
    data["results"][RUN + "/r1"]["verdict"] = "reject"
    assert history.prefix(data, 1)["results"][RUN + "/r1"]["verdict"] == "uncertain"
