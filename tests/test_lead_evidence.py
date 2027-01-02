"""The lead sees costs and observations without changing any review decisions."""

import copy
from types import SimpleNamespace

from kernel_lab import agent, feedback, review_findings
from kernel_lab.progress import Progress


def finding(**overrides):
    return dict(
        dict(case="boundary", previous=0, source="", scope="goal", baseline="pass", candidate="fail"),
        **overrides,
    )


def test_findings_use_explicit_review_history_and_exact_sources_only():
    assert agent.REVIEW_SCHEMA["properties"]["counterexamples"] == review_findings.SCHEMA
    row = dict(integrated=True, delivery_scope=[dict(id="d1v2"), dict(id="d2")])
    history = [(dict(sha="original"), {})]
    report = dict(
        counterexamples=[
            finding(previous=1, candidate="pass", source="d1v2"),
            finding(previous=1, baseline="fail", source="d1", scope="outside"),
            finding(previous=True, source="d2", scope="direct_impact"),
            finding(candidate="unknown", previous=99),
            None,
            {"case": "   "},
        ]
    )
    measured = review_findings.collect(report, row, history)
    assert len(measured) == 4
    assert measured[0]["previous_sha"] == "original" and measured[0]["source"] == "d1v2"
    assert "source" not in measured[1]
    assert "previous_sha" not in measured[2] and "previous_sha" not in measured[3]
    review = dict(peers=[dict(state="completed", counterexamples=measured)])
    assert review_findings.summary(review) == dict(
        now_passing=1,
        still_failing=1,
        regressions=1,
        failing=2,
        outside=1,
        direct_impact=1,
        unverified=1,
    )
    assert not review_findings.collect({}, row, history)
    assert not review_findings.summary(dict(state="completed", answer="Definitely fixed"))
    assert not review_findings.summary(dict(peers=[dict(state="interrupted", counterexamples=measured)]))


def dev(task, *files, lane=None, attempt=1):
    return dict(
        id=task,
        lane=lane or task,
        attempt=attempt,
        role="dev",
        state="completed",
        started=1,
        ended=3,
        candidate=dict(sha=task, files=list(files)),
        usage=dict(input_tokens=12, cached_input_tokens=7, output_tokens=1),
    )


def review(task, verdict="pass", **kwargs):
    return dict(
        id="r" + task[1:],
        role="review",
        candidate_of=task,
        sha=task,
        lane=task.split("v")[0],
        state="completed",
        verdict=verdict,
        started=4,
        ended=9,
        usage=dict(input_tokens=30, cached_input_tokens=11, output_tokens=2),
        **kwargs,
    )


def view(rows, publications=None):
    data = dict(id="run", agents=rows, publications=publications or [])
    run = SimpleNamespace(
        data=data,
        prior=None,
        remaining_seconds=None,
        lab=SimpleNamespace(records={}),
        delivery=SimpleNamespace(approved=lambda *args: False),
    )
    return Progress(run, {})


def test_feedback_uses_stage_usage_and_records_paths_and_resolved_cases():
    rows = [
        dev("d1", "a"),
        review(
            "d1", "reject", answer="first", peers=[dict(state="completed", usage=dict(input_tokens=999))]
        ),
        dev("d1v2", "a", "b", lane="d1", attempt=2),
        review(
            "d1v2",
            "reject",
            counterexamples=[dict(finding(candidate="pass"), previous_sha="d1"), finding()],
        ),
        dev("d2", "z"),
        review("d2"),
    ]
    before = copy.deepcopy(rows)
    p = view(rows)
    finished = p.update(["d1"], 1)["finished"][0]
    assert finished["observations"] == dict(now_passing=1, regressions=1, failing=1, goal=1)
    assert (
        finished["repair"]
        == p.brief(rows[2])["repair"]
        == dict(
            attempts=2,
            rejections=2,
            noncached_tokens=54,
            seconds=dict(dev=4, review=10),
            file_counts=[1, 2],
        )
    )
    h = feedback.repair_history([p.lab_run.data], "d1", details=True)
    assert h["stages"]["dev"]["noncached_tokens"] == 12
    assert h["stages"]["review"]["noncached_tokens"] == 42
    assert h["timeline"][-2]["new_paths"] == ["b"]
    assert h["timeline"][-1]["observations"][0]["previous_sha"] == "d1"
    assert rows == before


def test_lead_sees_exact_candidate_risks_and_overlapping_paths_before_any_delivery():
    rows = [
        dev("d1", "a"),
        review("d1", "reject"),
        dev("d1v2", "a", "b", lane="d1", attempt=2),
        review("d1v2"),
        dev("d2", "b", "c"),
        review("d2"),
        dev("d3", "a"),
        review("d3", "reject"),
        dict(id="d4", lane="d4", role="integration", sources=["d1v2", "d2"], candidate=dict(sha="d4")),
        review(
            "d4",
            "reject",
            integrated=True,
            counterexamples=[
                finding(source="d2"),
                finding(source="d1"),
                finding(source="d1v2", scope="outside"),
            ],
        ),
    ]
    untouched = copy.deepcopy(rows)
    p = view(rows)
    result = p.update(["d4"], 0)
    assert not result["deliverable"]
    candidates = result["integration_candidates"]
    assert list(candidates) == ["d1v2", "d2"]
    assert candidates["d1v2"]["prior_rejections"] == 1
    assert candidates["d2"]["prior_rejections"] == 0
    assert result["combinations"][0]["reported_failures"] == ["d2"]
    assert result["shared_paths"] == [dict(path="b", versions=["d1v2", "d2"])]
    assert rows == untouched


def test_delivery_candidates_exclude_published_scope_and_stale_versions():
    rows = [
        dev("d1", "x"),
        review("d1"),
        dev("d2", "x", "y"),
        review("d2"),
        dev("d3", "y"),
        review("d3"),
        dev("d4", "z"),
        review("d4"),
        dev("d4v2", "z", lane="d4", attempt=2),
        review("d4v2", "uncertain"),
        dev("d5", "other"),
        review("d5"),
        dev("d6", "y"),
        review("d6"),
        dict(id="d7", lane="d7", role="integration", sources=["d3", "d5"], candidate=dict(sha="d7")),
        review("d7", "reject", integrated=True),
    ]
    rows[2]["covers"] = ["d1"]
    next(row for row in rows if row["id"] == "r5")["sha"] = "wrong"
    p = view(rows, [dict(task="d8", sha="delivery", sources=["d2"])])
    result = p.delivery_view(p.latest())
    assert set(result["integration_candidates"]) == {"d3", "d6"}
    assert result["shared_paths"] == [dict(path="y", versions=["d2", "d3", "d6"])]
    assert result["combinations"][0]["reported_failures"] == []
