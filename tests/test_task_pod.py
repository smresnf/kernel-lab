"""Native Git handoff, independent evidence, and lifetime of a K3s task."""

import asyncio
import json
import os
import subprocess
import tarfile
from types import SimpleNamespace

import pytest

from kernel_lab import (
    acceptance,
    agent,
    git_checkout,
    local_inputs,
    pods,
    repo,
    reviews,
    task_pod,
    task_review,
    verification,
    workspaces,
)


def test_handoff_uses_only_committed_files_and_preserves_unchanged_times(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    repo.git(source, "init", "-q", "-b", "main")

    def commit(value):
        (source / "edit").write_text(value)
        repo.git(source, "add", "-A")
        repo.git(source, "commit", "-qm", value)
        return repo.revision(source)

    (source / "keep").write_text("base file")
    base = commit("first")
    stage = tmp_path / "stage"
    stage.mkdir()
    (stage / "revision").write_text(base)
    marker = (stage / "revision").stat().st_ino
    work = stage / "work"
    work.mkdir()
    (tmp_path / "base.pack").write_bytes(
        repo.git(source, "pack-objects", "--stdout", "--revs", data=(base + "\n").encode(), binary=True)
    )
    repo.git(source, "--work-tree=" + str(work), "checkout-index", "-a")
    (stage / "index").write_bytes((source / ".git" / "index").read_bytes())
    for path in work.iterdir():
        os.utime(path, (1000, 1000))

    def change(head, delta):
        tree = repo.git(source, "rev-parse", head + "^{tree}").strip()
        cmd = (
            task_review.checkout(base, head, tree)
            .replace("/stage", str(stage))
            .replace("/base.pack", str(tmp_path / "base.pack"))
        )
        subprocess.run(["bash", "-ec", cmd], input=delta, check=True)
        assert (work / "keep").stat().st_mtime == 1000
        assert (stage / "revision").stat().st_ino == marker
        assert (stage / "revision").read_text().strip() == head
        assert not (work / ".git").exists()

    for text in ("second", "third"):
        head = commit(text)
        (source / "edit").write_text("uncommitted")
        change(head, repo.delta(source, base, head))
        assert (work / "edit").read_text() == text
    change(base, b"")
    assert (work / "edit").read_text() == "first"
    with pytest.raises(ValueError):
        task_review.checkout(base, "HEAD", base)


def test_only_an_empty_kubelet_directory_can_receive_a_seed(tmp_path):
    import hashlib

    archive = tmp_path / "build.tar"
    src = tmp_path / "obj"
    src.write_text("trusted")
    with tarfile.open(archive, "w") as stream:
        stream.add(src, arcname="obj")
    desc = {"sha256": hashlib.sha256(archive.read_bytes()).hexdigest()}
    dest = tmp_path / "build"
    dest.mkdir()
    before = dest.stat().st_ino
    git_checkout.extract(tmp_path, desc, dest)
    assert dest.stat().st_ino == before
    assert (dest / "obj").read_text() == "trusted"
    with pytest.raises(ValueError):
        git_checkout.extract(tmp_path, desc, dest)
    alias = tmp_path / "alias"
    alias.symlink_to(dest)
    with pytest.raises(ValueError):
        git_checkout.extract(tmp_path, desc, alias)


def actor(name):
    return dict(
        pod="task",
        sandbox="sandbox",
        uid="uid",
        container=name,
        container_id="containerd://" + name,
        execution="command-" + name,
        readonly=True,
        revision="sha",
        baseline="base",
    )


@pytest.fixture
def task(tmp_path):
    project = SimpleNamespace(
        pod_check=SimpleNamespace(parallel_review=True, baseline_library="bin/app")
    )
    pod = task_pod.TaskPod(
        SimpleNamespace(executor=None),
        SimpleNamespace(root=tmp_path, project=project),
        SimpleNamespace(revision="sha"),
        "f" * 32,
    )
    pod.root.mkdir()
    pod.published.mkdir()
    return pod


def test_task_shares_only_frozen_results_and_exported_artifact(task):
    for name in ("prior.zip", "change.patch", "verify.py", "samples.json"):
        (task.root / name).write_text("private")
    app = task.root / "artifacts/bin/app"
    app.parent.mkdir(parents=True)
    app.write_bytes(b"candidate")
    (task.root / "results.json").write_text("original")
    (task.root / "live-results.json").write_text("fresh")
    result = dict(
        executor=actor("tests"),
        exit=0,
        reused_check=dict(review="previous"),
        live_checks=dict(exit=0),
        artifact=dict(path="bin/app"),
    )
    task_review.publish(task, result)
    assert task.published_revision == "sha"
    assert {p.name for p in task.published.iterdir()} == {
        "results.json",
        "live-results.json",
        "artifacts",
    }
    for name in ("results.json", "live-results.json", "artifacts/bin/app"):
        assert (task.root / name).samefile(task.published / name)
    task_review.withdraw(task)
    assert not list(task.published.iterdir()) and task.published_revision is None
    assert app.read_bytes() == b"candidate"
    with pytest.raises(ValueError):
        task_review.publish(task, dict(result, artifact=dict(path="../private")))
    assert not list(task.published.iterdir())
    with pytest.raises(RuntimeError):
        task_review.publish(task, dict(result, executor=dict(revision="other")))
    assert not list(task.published.iterdir())


@pytest.mark.parametrize("role,code", [("builder", 100), ("tests", 101), ("tests", 124)])
def test_failure_never_offers_a_stale_success_or_partial_library(task, role, code):
    (task.root / "results.json").write_text("passed")
    task_review.publish(task, dict(exit=0, executor=actor("tests")))
    task_review.withdraw(task)
    result = dict(exit=code, executor=actor(role), output="error", timeout=code == 124)
    task_review.publish(task, result)
    assert [p.name for p in task.published.iterdir()] == ["failure.json"]
    assert json.loads((task.published / "failure.json").read_text()) == result


def test_development_receives_shared_check_for_matching_revision_only(task):
    async def healthy():
        pass

    task.check = healthy
    task.identity = dict(uid="uid", pod="pod")
    task.ids = {"developer": "dev"}
    task.images = {"developer": "tools"}
    task.dev_claim = "private"
    (task.root / "results.json").write_text("passed")
    task_review.publish(task, dict(exit=0, executor=actor("tests")))
    project = SimpleNamespace(
        name="demo", inputs=None, instructions=lambda: "", resource_names=[], pod_check=True
    )
    spec = SimpleNamespace(goal="demo", reviewers=1)

    async def run():
        for sha in ("sha", "other"):
            async with task.development(sha) as (box, _):
                assert box.info["shared_check"]
                row = dict(executor=box.info, name="dev", base=sha)
                prompt = agent.pod_prompt(project, spec, row)
                assert "统一构建" in prompt and "再增量构建" not in prompt
                assert ("/tests/results.json" in prompt) == (sha == "sha")
                assert (task.published / "results.json").exists() == (sha == "sha")

    asyncio.run(run())


def test_shared_uid_requires_different_verified_containers_and_a_fresh_execution():
    dev = dict(
        role="dev", id="d", state="completed", executor=actor("developer"), candidate=dict(sha="sha")
    )
    controlled = actor("tests")
    controlled.update(input_sha256={"/tests/change.patch": "p"}, builder=actor("builder"))
    check = dict(
        kind="verify",
        scope="targeted",
        executor=controlled,
        results_sha256="receipt",
        state="completed",
        exit=0,
        id=1,
    )
    peer = actor("reviewer")
    peer["input_sha256"] = {"/tests/results.json": "receipt"}
    command = dict(kind="pod", state="completed", exit=0, peer="p", **peer)
    review = dict(
        role="review",
        sha="sha",
        state="completed",
        base="base",
        verdict="pass",
        candidate_of="d",
        peers=[dict(id="p", executor=peer, state="completed", verdict="pass")],
        checks=[dict(base=0, candidate=0)],
        commands=[check, command],
    )
    record = dict(base="base", settings=dict(separate_review_pod=True))
    assert reviews.accepted(record, dev, review)
    for info, key, bad in [
        (command, "execution", "old"),
        (peer, "container_id", controlled["container_id"]),
        (controlled["builder"], "container_id", controlled["container_id"]),
        (controlled, "container", "developer"),
        (dev["executor"], "container_id", peer["container_id"]),
        (command, "container", "tests"),
    ]:
        orig = info[key]
        info[key] = bad
        assert not reviews.accepted(record, dev, review)
        info[key] = orig
    assert reviews.accepted(record, dev, review)


def test_rejection_uncertainty_and_recheck_keep_one_pod_until_pass(tmp_path):
    events = []

    class Resident:
        async def preserve_build(self, revision):
            assert revision == "sha"
            return False

        async def close(self, *, keep_build):
            assert not keep_build
            events.append("close")

    pod = Resident()

    async def run():
        owner = workspaces.Round(None, tmp_path)
        owner.tasks["d"] = pod
        service = acceptance.Acceptance(SimpleNamespace(workspaces=owner))

        async def review(row):
            assert owner.tasks["d"] is pod
            assert owner.lock("d").locked()
            events.append(row["verdict"])

        service._review = review
        for verdict in ["reject", "uncertain", "pass"]:
            await service.review(dict(lane="d", verdict=verdict, sha="sha"))
        assert not owner.tasks
        await owner.close()

    asyncio.run(run())
    assert events == ["reject", "uncertain", "pass", "close"]


def test_poststop_deletes_only_our_pods_before_network_policy_and_pvc(tmp_path, monkeypatch):
    calls = []

    async def kubectl(executor, *args):
        calls.append(args)

    monkeypatch.setattr(local_inputs, "kubectl", kubectl)
    marker = tmp_path / workspaces.MARKER
    owner = "a" * 32
    marker.write_text("tasks:" + owner)
    asyncio.run(workspaces.release(None, marker))
    assert all(f"{workspaces.OWNER}={owner}" in call for call in calls)
    assert [args[:2] for args in calls] == [
        ("delete", "batchsandbox"),
        ("wait", "--for=delete"),
        ("delete", "networkpolicy"),
        ("delete", "pvc"),
    ]
    assert not marker.exists()


def test_command_target_selects_only_the_assigned_container(tmp_path):
    executor = SimpleNamespace(
        kubectl=tmp_path / "kubectl", kubeconfig=tmp_path / "config", namespace="test"
    )
    for role in ("developer", "tests", "builder", "reviewer"):
        target = pods.target(actor(role))
        cmd = verification.exec_args(executor, target, "true")
        assert cmd[cmd.index("-c") + 1] == role
    cmd = verification.exec_args(executor, pods.target({"pod": "legacy"}), "true")
    assert cmd[cmd.index("-c") + 1] == "sandbox"


def test_failed_build_and_removed_additions_invalidate_resident_workspace():
    task = SimpleNamespace(build_claim="build", build_prior=None)

    async def run():
        async with task_review.build(task, ["new"]) as first:
            assert not first.prior
            first.result = dict(added=["new"])
        async with task_review.build(task, ["new"]) as second:
            assert second.prior == first.result
        assert task.build_prior is None
        task.build_prior = first.result
        async with task_review.build(task, []) as third:
            assert third.prior is None

    asyncio.run(run())


def test_only_trusted_output_can_survive_acceptance_for_integration(tmp_path):
    owner = workspaces.Round(None, tmp_path)

    class Resident:
        build_claim = "review-only"
        build_prior = dict(pod="p", node="n", build=dict(revision="passed"), added=[])

        async def preserve_build(self, revision):
            return revision == self.build_prior["build"]["revision"]

        async def close(self, *, keep_build):
            retained.append(keep_build)

    retained = []

    async def run():
        for lane, sha in [("d1", "passed"), ("d2", "unrelated"), ("d3", None)]:
            owner.tasks[lane] = Resident()
            await owner.finish(lane, accepted=sha)

    asyncio.run(run())
    assert retained == [True, False, False]
    assert owner.saved == {("build", "d1"): ("review-only", Resident.build_prior)}


def test_draft_only_belongs_to_the_original_live_developer():
    async def run():
        draft = {"draft": "b" * 40, "pod": "original"}
        for role, pod, sha in [
            ("tests", "original", "b" * 40),
            ("developer", "replacement", "b" * 40),
            ("developer", "original", "a" * 40),
        ]:
            info = dict(container=role, pod=pod, workspace=dict(previous=draft))
            with pytest.raises(RuntimeError, match="未提交"):
                await pods.prepare(
                    None,
                    info,
                    sha,
                    None,
                    "unused",
                    projection=SimpleNamespace(lfs=False, manifest=lambda _: None),
                )

    asyncio.run(run())


def test_unexpected_replacement_and_role_mismatch_abort_before_use(tmp_path):
    task = task_pod.TaskPod(
        SimpleNamespace(executor=None),
        SimpleNamespace(root=tmp_path),
        SimpleNamespace(revision="base"),
        "f" * 32,
    )
    task.identity = dict(pod="task", uid="uid", sandbox="sandbox")
    task.ids = {"reviewer": "containerd://reviewer", "developer": "containerd://developer"}
    task.identify(actor("reviewer"), ("reviewer",))
    with pytest.raises(RuntimeError):
        task.identify(actor("developer"), ("reviewer",))

    async def changed():
        return {"metadata": {"uid": "other"}}

    async def run():
        task.current = changed
        task.renewal = asyncio.create_task(asyncio.sleep(60))
        try:
            with pytest.raises(RuntimeError, match="替换"):
                async with task.use("developer"):
                    pytest.fail("replacement was used")
        finally:
            await task.stop_renewal()
        assert not task.tokens

    asyncio.run(run())
