"""Exercise the real review pipeline without a cluster, network or model.

Replace Pod transport with ephemeral, isolated bubblewrap roots. Ninja, GCC, private
workspace reuse, CTest, JUnit collection and the reviewer probes are real.
"""

import asyncio
import hashlib
import json
import os
import shutil
import subprocess
import time
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from kernel_lab import (
    check_cache,
    continuation,
    feedback,
    local_inputs,
    oci,
    pods,
    repo,
    reviews,
    task_pod,
    verification,
)
from kernel_lab.acceptance import Acceptance
from kernel_lab.config import Launch, Settings
from kernel_lab.inputs import Projection
from kernel_lab.runtime import Lab, Run

IMAGE = "tools@sha256:" + "1" * 64
VERIFY = Path(__file__).resolve().parents[1] / "examples/zmproject/verify.py"
COMMAND = """
cd /out
if test -n "${KL_BUILD_WORKSPACE:-}"; then
    test ! -w /kl-build
    cp -a /kl-build build
    echo PRIVATE_TEST_COPY
else
    if test ! -d build; then
    mkdir build
    cat >build/build.ninja <<'NINJA'
rule cc
  command = gcc -c $in -o $out -MD -MF $out.d
  depfile = $out.d
  deps = gcc
  description = COMPILED $in
rule link
  command = gcc $in -o $out
build test.o: cc /work/test.c
build probe: link test.o
NINJA
    fi
    ninja -C build probe | tee compile.log
    if test "${KL_TEST_PHASE:-}" = compile; then
        grep -q 'no work to do' compile.log && echo KL_BUILD_UNCHANGED
        echo KL_COMPILER_READY
        exit 0
    fi
fi
echo 'add_test(smoke /out/build/probe)' > CTestTestfile.cmake
if test "$KL_TEST_SCOPE" = full; then
    echo 'add_test(extra /out/build/probe extra)' >> CTestTestfile.cmake
fi
ctest --no-tests=error --output-junit ctest-demo.xml
"""


class Boxes:
    def __init__(self, root):
        self.root = root
        self.active = {}
        self.checks = []
        self.builds = []
        self.claims = {}
        self.probes = []
        self.interrupt = set()

    async def kubectl(self, executor, *args, body=None):
        if args[0] == "create":
            name = body["metadata"]["name"]
            self.claims[name] = dict(metadata=body["metadata"], status=dict(phase="Bound"))
            (self.root / name).mkdir()
        elif args[:2] == ("get", "pvc"):
            return self.claims[args[2]] if (self.root / args[2]).is_dir() else None
        elif args[:2] == ("get", "node"):
            return dict(spec={}, status=dict(conditions=[dict(type="Ready", status="True")]))
        elif args[0] == "delete":
            paths = self.root.glob("kl-build-*") if args[2] == "-l" else [self.root / args[2]]
            for path in paths:
                shutil.rmtree(path)
        else:
            assert args[0] == "wait" and args[2].split("/")[1] not in self.active

    @asynccontextmanager
    async def localize(self, executor, projection, volumes, *, receipt):
        label = volumes[0]["subPath"].split("/")[-1]
        sha = projection.revisions[label]
        image = "src@sha256:" + hashlib.sha256(sha.encode()).hexdigest()
        yield oci.ImageInputs([], [], "tools", image, sha, baseline=projection.revisions["baseline"])

    @asynccontextmanager
    async def allocate(self, settings, ttl, volumes, *, role, workspace=None):
        assert role == "review" and settings.pod_cpu == 4
        uid = uuid4().hex
        directory = self.root / uid
        out = directory / "out"
        out.mkdir(parents=True)
        info = dict(pod=uid, uid=uid, sandbox=uid, image=settings.executor.image, node="local")
        args = [
            "bwrap",
            "--unshare-all",
            "--die-with-parent",
            "--hostname",
            uid,
            "--ro-bind",
            "/usr",
            "/usr",
            "--symlink",
            "usr/bin",
            "/bin",
            "--symlink",
            "usr/lib",
            "/lib",
            "--symlink",
            "usr/lib64",
            "/lib64",
            "--proc",
            "/proc",
            "--dev",
            "/dev",
            "--tmpfs",
            "/tmp",
            "--clearenv",
            "--setenv",
            "HOME",
            "/tmp",
            "--setenv",
            "PATH",
            "/usr/bin:/bin",
            "--bind",
            out,
            "/out",
        ]
        for sub in ("revision", "base"):
            marker = directory / sub
            sha = volumes.revision if sub == "revision" else volumes.baseline
            marker.write_text(sha)
            args.extend(["--ro-bind", marker, "/kl-" + sub])
        args.extend(["--ro-bind", self.sources[volumes.revision], "/work"])
        for v in volumes.shared:
            assert v["readOnly"]
            path = self.root / "staging" / v["subPath"].removeprefix("inputs/")
            args.extend(["--ro-bind", path, v["mountPath"]])
        if workspace:
            info["workspace"] = dict(
                claim=workspace.claim, kind=workspace.kind, previous=workspace.prior
            )
            (mount,) = workspace.volumes(role)
            src = self.root / workspace.claim / mount.get("subPath", "")
            if mount["readOnly"]:
                args.extend(["--ro-bind", src, mount["mountPath"]])
            else:
                assert mount["mountPath"] == "/out"
                args[args.index(out)] = src
        self.active[uid] = [*args, "--chdir", "/work", "bash", "-ec"]

        async def read_bytes(path, **kwargs):
            return (out / path.removeprefix("/out/")).read_bytes()

        try:
            yield SimpleNamespace(info=info, files=SimpleNamespace(read_bytes=read_bytes))
        finally:
            del self.active[uid]
            shutil.rmtree(directory)

    async def execute(self, executor, pod, command, seconds=60):
        result = await asyncio.to_thread(
            subprocess.run, [*self.active[pod], command], text=True, capture_output=True, timeout=seconds
        )
        if "export KL_TEST_PHASE=compile" in command:
            self.builds.append(result.stdout)
        elif "export WORK_OUTPUT" in command:
            self.checks.append(result.stdout)
        return dict(exit=result.returncode, output=result.stdout + result.stderr, timeout=False)

    async def review(self, row, result, member):
        uid = member["executor"]["uid"]
        assert result["executor"]["uid"] not in self.active
        assert uid not in self.probes
        self.probes.append(uid)
        if row["id"] in self.interrupt:
            raise ConnectionError("simulated interruption")
        probe = "test ! -w /tests/results.json && test ! -e /kl-build && test ! -e /out/mine && touch /out/mine && chmod +x /out/build/probe && /out/build/probe"
        receipt = await self.execute(None, uid, probe)
        assert receipt["exit"] == 0, receipt
        row["commands"].append(
            dict(
                id=len(row["commands"]) + 1,
                kind="pod",
                command=probe,
                state="completed",
                exit=receipt["exit"],
                peer=member["id"],
                sandbox=uid,
            )
        )
        return dict(verdict="pass", summary="checked", reproduction=probe)


async def simulation(tmp_path, monkeypatch):
    folder = tmp_path / "round"
    folder.mkdir()
    base = folder / "base"
    base.mkdir()
    repo.git(base, "init", "-qb", "main")
    (base / "test.c").write_text("int main(void){ return 0; }")
    repo.git(base, "add", ".")
    repo.git(base, "commit", "-qm", "base")
    settings = Settings(
        pool=dict(domain="127.0.0.1:1", key_file=tmp_path / "unused", image=IMAGE),
        executor=dict(image=IMAGE, kubectl="/unused", kubeconfig="/unused", cpu=4),
        projects=dict(
            x=dict(
                name="native",
                repo=base,
                brief="test",
                pod_development=True,
                inputs=dict(staging=tmp_path, claim="read-only"),
                pod_check=dict(
                    image=IMAGE,
                    cpu=4,
                    run_uid=os.getuid(),
                    command=COMMAND,
                    verifier=VERIFY,
                    test_timings=True,
                    parallel_review=True,
                    build_workspace=True,
                    compiler_inputs=[r"test\.c"],
                    baseline_library="build/probe",
                ),
            )
        ),
    )
    project = settings.projects["x"]
    lab = Lab(settings, tmp_path)
    spec = Launch(request_id=uuid4(), project="x", goal="test", slots=4)
    data = dict(
        id=folder.name,
        baseline_run=folder.name,
        base=repo.revision(base),
        continued_from=None,
        drain=False,
        replay=None,
        agents=[],
        settings=dict(
            separate_review_pod=True,
            role_models={k: v.model_dump() for k, v in lab.role_models("x").items()},
        ),
    )
    run = Run(lab, spec, project, data, folder, None, [])
    project.inputs.staging = tmp_path / "staging"
    project.inputs.staging.mkdir()
    run.projection = Projection(project, folder, base, {})
    dev = run.new("dev", 11)
    work = folder / dev["id"] / "work"
    repo.branch(base, work)
    (work / "test.c").write_text("int main(int n, char **v){ return n > 2; }")
    repo.git(work, "commit", "-qam", "candidate")
    dev.update(state="completed", candidate=dict(sha=repo.revision(work)))
    combined = run.new("integration", 13)
    combined.update(state="completed", candidate=dev["candidate"], sources=[dev["id"]])
    repo.branch(work, folder / combined["id"] / "work")
    boxes = Boxes(tmp_path)
    boxes.sources = {repo.revision(base): base, repo.revision(work): work}
    monkeypatch.setattr(local_inputs, "kubectl", boxes.kubectl)
    monkeypatch.setattr(local_inputs, "localize", boxes.localize)
    monkeypatch.setattr(pods, "allocate", boxes.allocate)
    monkeypatch.setattr(verification, "execute", boxes.execute)
    monkeypatch.setattr(run.acceptance, "pod_review", boxes.review)

    async def review(index=13, *, reviewers=None):
        row = run.new("review", index, "d" + str(index), reviewers=reviewers)
        run.history[row["lane"]] = []
        row.update(state="running", started=time.time())
        await run.acceptance.review(row)
        row.update(state="completed", ended=time.time())
        return row

    return run, boxes, review


def test_same_review_schema_for_all_turns_only_final_answer_counts(tmp_path, monkeypatch):
    from kernel_lab import agent, review_flow

    @asynccontextmanager
    async def reviewer(executor, pod):
        yield "url", asyncio.Event(), "token"

    async def test():
        run, _, _ = await simulation(tmp_path, monkeypatch)
        (run.directory / "project.json").write_text(run.project.model_dump_json())
        row = run.new("review", 13, "d13")
        row["sha"] = run.candidate("d13")["candidate"]["sha"]
        run.history[row["lane"]] = []
        member = dict(id="r13-p1", index=1, focus="test", executor={"pod": "test"})
        row["peers"] = [member]
        flow = review_flow.Flow(run, row)
        schemas = []

        async def develop(name, url, token, choice, text, event, *, schema, **kwargs):
            assert kwargs == (dict(resume="thread", existing=True) if schemas else {})
            event("thread", "thread")
            event("turn", uuid4().hex)
            schemas.append(schema)
            return json.dumps(
                dict(
                    verdict="reject" if len(schemas) == 3 else "pass",
                    summary=text,
                    reproduction="",
                    scenarios=[],
                )
            )

        async def noop(*args):
            pass

        run.server = SimpleNamespace(develop=develop)
        monkeypatch.setattr(verification, "reviewer", reviewer)
        monkeypatch.setattr(verification, "collect", noop)
        flow.deliver = noop
        flow.library_hashes = flow.result = {}
        flow.built.set()
        flow.checked.set()
        try:
            answer = await Acceptance.pod_review(run.acceptance, row, flow, member)
            assert schemas == [agent.REVIEW_SCHEMA] * 3
            assert answer["verdict"] == "reject"
        finally:
            await run.workspaces.close()
            run.projection.close()

    asyncio.run(test())


def test_same_commit_after_two_model_interruptions(tmp_path, monkeypatch):
    async def test():
        run, boxes, review = await simulation(tmp_path, monkeypatch)
        boxes.interrupt = {"r13", "r13x2"}
        targeted = await review(11)
        assert targeted["verdict"] == "pass", (
            targeted.get("answer"),
            targeted["commands"][-1].get("error"),
        )
        first, second, last = [await review() for _ in range(3)]
        assert [r["verdict"] for r in (first, second, last)] == ["uncertain", "uncertain", "pass"]
        assert reviews.valid_team(run.data, last)
        assert len(boxes.checks) == 3  # baseline, targeted and full
        assert sum("COMPILED" in log for log in boxes.builds + boxes.checks) == 2
        assert "KL_BUILD_UNCHANGED" in boxes.builds[-1]
        assert "no work to do" in boxes.builds[-1]
        assert len(boxes.probes) == 4
        assert first["commands"][0]["scope"] == "full"
        for retry in second, last:
            command = retry["commands"][0]
            assert command["reused_check"]["review"] == first["id"]
            assert command["results_sha256"] == first["commands"][0]["results_sha256"]
            assert "executor" not in retry and "sandbox" not in command
            assert retry["reused_review"] == targeted["id"]
        assert not boxes.active
        first["commands"][0]["results_sha256"] = "lost"
        assert not reviews.valid_team(run.data, last)
        await run.workspaces.close()
        assert not list(boxes.root.glob("kl-build-*"))
        run.projection.close()
        assert not run.projection.root.exists()

    asyncio.run(test())


@pytest.mark.parametrize("damage", ["results.json", "ctest-demo.xml", "library"])
def test_corruption_forces_real_tests_instead_of_reusing_success(tmp_path, monkeypatch, damage):
    async def test():
        run, boxes, review = await simulation(tmp_path, monkeypatch)
        first = await review()
        assert first["verdict"] == "pass"
        (entry,) = run.projection.results.entries.values()
        path = entry.library if damage == "library" else entry.directory / damage
        path.chmod(0o600)
        path.write_bytes(b"broken")
        another = await review()
        assert another["verdict"] == "pass"
        assert not any("reused_check" in c for c in another["commands"])
        assert len(boxes.checks) == 3 and "KL_BUILD_UNCHANGED" in boxes.builds[-1]
        retry = await review()
        assert retry["commands"][0]["reused_check"]["review"] == another["id"]
        assert len(boxes.checks) == 3

    asyncio.run(test())


@pytest.mark.parametrize("stage", ["baseline", "targeted", "full"])
def test_broken_report_cannot_approve_a_standalone_check(tmp_path, monkeypatch, stage):
    async def test():
        run, boxes, review = await simulation(tmp_path, monkeypatch)
        reads = []

        @asynccontextmanager
        async def damaged(settings, ttl, volumes, **options):
            async with boxes.allocate(settings, ttl, volumes, **options) as box:
                read = box.files.read_bytes

                async def truncated(path, **kwargs):
                    data = await read(path, **kwargs)
                    if path.endswith(".xml") and (volumes.revision == volumes.baseline) == (
                        stage == "baseline"
                    ):
                        reads.append(path)
                        return data[:10]
                    return data

                box.files.read_bytes = truncated
                yield box

        monkeypatch.setattr(pods, "allocate", damaged)
        try:
            row = await review(11 if stage == "targeted" else 13)
            assert reads == ["/out/ctest-demo.xml"] * 3
            assert row["verdict"] == "uncertain" and row["checks"][0]["incomplete"]
            assert row["commands"][-1]["exit"] == 125
            assert not row.get("peers") and not run.projection.results.entries
            assert not reviews.valid_team(run.data, row)
            assert len(boxes.checks) == (1 if stage == "baseline" else 2)
        finally:
            await run.workspaces.close()
            run.projection.close()

    asyncio.run(test())


def test_concurrent_checks_share_only_the_producer(tmp_path, monkeypatch):
    async def test():
        run, boxes, review = await simulation(tmp_path, monkeypatch)
        rows = await asyncio.gather(review(), review())
        assert {r["verdict"] for r in rows} == {"pass"}
        assert len(boxes.checks) == 2  # one base, one combined
        assert len(set(boxes.probes)) == 2
        assert len(run.projection.results.entries) == 1
        original, reused = sorted(rows, key=lambda r: "executor" not in r)
        (shared,) = (c for c in reused["commands"] if c.get("reused_check"))
        (producer,) = (c for c in original["commands"] if c.get("results_sha256"))
        assert shared["reused_check"]["review"] == original["id"]
        assert shared["reused_check"]["command"] == producer["id"]
        assert not boxes.active

    asyncio.run(test())


def test_scopes_are_distinct_and_new_counterexamples_go_to_current_reviewers(tmp_path, monkeypatch):
    async def test():
        run, boxes, review = await simulation(tmp_path, monkeypatch)
        boxes.interrupt.add("r11")
        first = await review(11)
        assert first["verdict"] == "uncertain"
        retry = await review(11)
        assert retry["verdict"] == "pass" and retry["commands"][0]["reused_check"]["review"] == "r11"
        full = await review()
        assert full["reused_review"] == retry["id"]
        assert full["verdict"] == "pass"
        assert len(boxes.checks) == 3 and len(list(run.projection.root.glob("checked-*"))) == 1
        monkeypatch.setattr(continuation, "attachments", lambda *_: {"new-probe.cpp": b"int main(){}"})
        changed = await review()
        assert changed["verdict"] == "pass" and "reused_review" not in changed
        command = changed["commands"][0]
        assert command["reused_check"]["review"] == full["id"]
        assert command["review_inputs_changed"]
        assert len(boxes.checks) == 3 and len(changed["peers"]) == 1
        for peer in changed["peers"]:
            assert "/tests/prior/new-probe.cpp" in peer["executor"]["input_sha256"]
        assert reviews.valid_team(run.data, changed)

    asyncio.run(test())


PARTIAL = COMMAND.replace(
    "ctest --no-tests=error --output-junit ctest-demo.xml",
    """
if test -f /tests/passed-tests.json; then
    test ! -w /tests/passed-tests.json
    ctest -R '^extra$' --no-tests=error --output-junit ctest-demo.xml
    cp /tests/passed-tests.json /out/reused-tests.json
    echo KL_REUSED_TESTS 1
else
    ctest --no-tests=error --output-junit ctest-demo.xml
fi
""",
)


@pytest.mark.parametrize("broken", [False, True])
def test_full_combines_real_reports_without_reexecuting_targeted_cases(tmp_path, monkeypatch, broken):
    async def test():
        monkeypatch.setitem(globals(), "COMMAND", PARTIAL)
        run, boxes, review = await simulation(tmp_path, monkeypatch)
        first = await review(11)
        attempts = []

        @asynccontextmanager
        async def allocate(*args, **kwargs):
            async with boxes.allocate(*args, **kwargs) as box:
                original = box.files.read_bytes

                async def read(path, **kw):
                    data = await original(path, **kw)
                    if path == "/out/reused-tests.json":
                        attempts.append(path)
                        if broken and len(attempts) == 1:
                            return data[:3]
                    return data

                box.files.read_bytes = read
                yield box

        monkeypatch.setattr(pods, "allocate", allocate)
        full = await review()
        assert len(attempts) == 1 + int(broken)
        assert full["verdict"] == "pass" and full["reused_review"] == first["id"]
        entry = run.projection.results.entries[check_cache.key(full["sha"], "full")]
        data = json.loads((entry.directory / "results.json").read_bytes())
        assert data["reused_tests"]["review"] == first["id"]
        assert {(r["name"], r.get("reused", False)) for r in data["test_timings"]} == {
            ("extra", False),
            ("smoke", True),
        }
        assert b"smoke" not in (entry.directory / "ctest-demo.xml").read_bytes()
        source = entry.directory / "targeted/ctest-demo.xml"
        assert b"smoke" in source.read_bytes()
        again = await review()
        assert again["commands"][0]["reused_check"]["review"] == full["id"]
        assert len(boxes.checks) == 3 and reviews.valid_team(run.data, again)
        source.write_bytes(b"lost")
        fresh = await review()
        assert fresh["verdict"] == "pass"
        assert "reused_check" not in fresh["commands"][0]
        assert "smoke" in boxes.checks[-1] and "extra" in boxes.checks[-1]

    asyncio.run(test())


@pytest.mark.parametrize("names", ['[["demo","unseen"]]', '[["demo","extra"]]', "[]"])
def test_verifier_cannot_claim_unproven_cases(tmp_path, monkeypatch, names):
    async def test():
        cmd = PARTIAL.replace("cp /tests/passed-tests.json", f"echo '{names}' >")
        monkeypatch.setitem(globals(), "COMMAND", cmd)
        run, _, review = await simulation(tmp_path, monkeypatch)
        await review(11)
        full = await review()
        assert full["verdict"] == "uncertain" and not full.get("peers")
        assert check_cache.key(full["sha"], "full") not in run.projection.results.entries

    asyncio.run(test())


def test_broken_build_cannot_produce_a_pass(tmp_path, monkeypatch):
    async def test():
        run, boxes, review = await simulation(tmp_path, monkeypatch)
        targeted = await review(11)
        assert targeted["verdict"] == "pass"
        (archive,) = boxes.root.glob("kl-build-*/build/build.ninja")
        archive.write_bytes(b"corrupt")
        interrupted = await review()
        assert interrupted["verdict"] != "pass" and not interrupted.get("peers")
        assert not archive.exists()
        assert len(run.projection.results.entries) == 1
        recovered = await review()
        assert "COMPILED" in boxes.builds[-1]
        assert recovered["verdict"] == "pass" and "executor" in recovered
        assert len(run.projection.results.entries) == 2

    asyncio.run(test())


def test_disabled_reuse_does_not_join_an_inflight_check(tmp_path, monkeypatch):
    async def test():
        run, _, _ = await simulation(tmp_path, monkeypatch)
        run.project.pod_check.reuse_test_results = False
        gate = asyncio.Barrier(2)

        async def command(row, *args, **kwargs):
            await asyncio.wait_for(gate.wait(), 3)
            return dict(exit=0, producer=row["id"])

        monkeypatch.setattr(run, "command", command)
        rows = [dict(id=name, commands=[]) for name in ("r1", "r2")]
        results = await asyncio.gather(
            *(run.acceptance.baseline(row, "main", "test", "verify") for row in rows)
        )
        assert [r["producer"] for r in results] == ["r1", "r2"]
        assert not run.acceptance.baselines

    asyncio.run(test())


async def simulation_with_share(tmp_path, monkeypatch):
    run, boxes, review = await simulation(tmp_path, monkeypatch)
    models = tmp_path / "staging/models"
    models.mkdir()
    (models / "status").write_text("ok\n")

    @asynccontextmanager
    async def shared(*args, **kwargs):
        async with boxes.localize(*args, **kwargs) as inputs:
            inputs.shared.append(
                dict(
                    name="share",
                    mountPath="/models",
                    subPath="models",
                    readOnly=True,
                    pvc=dict(claimName="shared"),
                )
            )
            yield inputs

    monkeypatch.setattr(local_inputs, "localize", shared)
    return run, boxes, review, models


LIVE = """echo LIVE
test -s /out/base/probe && test -s /out/build/probe || exit 27
grep -qx ok /models/status || { echo 'new counterexample'; exit 26; }
"""


@pytest.mark.parametrize("damaged", [False, True])
def test_one_task_check_feeds_both_readers_and_rechecks_live_data(tmp_path, monkeypatch, damaged):
    async def test():
        run, boxes, _, models = await simulation_with_share(tmp_path, monkeypatch)
        check = run.project.pod_check
        check.live_checks = {"data": "grep -qx ok /models/status || exit 26"}
        if damaged:
            check.command += "\necho '<broken>' >ctest-demo.xml"
        pr = run.projection
        settings = run.lab.settings.development_settings(run.project)
        volumes = pr.verification(run.directory / "d11/work", "r11")

        def container(settings, ttl, inputs, task, role, workspace=None):
            return boxes.allocate(settings, ttl, inputs, role="review", workspace=workspace)

        monkeypatch.setattr(verification, "review_box", container)
        async with local_inputs.localize(settings.executor, pr, volumes, receipt={}) as inputs:
            task = task_pod.TaskPod(settings, pr, inputs, run.workspaces.owner)
            task.root.mkdir()
            task.published.mkdir()
            task.build_claim = await run.workspaces.create("build")
            for attempt, status in enumerate(("ok", "failed", "ok")):
                (models / "status").write_text(status)
                team = verification.ReviewTeam()
                async with AsyncExitStack() as owner:
                    result = await verification.run(
                        settings,
                        check,
                        pr,
                        inputs,
                        "d11",
                        revision=inputs.revision,
                        origin=dict(review="r11", command=attempt + 1),
                        report_dir=tmp_path / f"attempt-{attempt}",
                        task=task,
                        team=team,
                        workspaces=run.workspaces,
                        live=owner,
                    )
                    assert bool(result.get("reused_check")) == bool(attempt)
                    receipt = task.published / "results.json"
                    library = task.published / "artifacts/build/probe"
                    failure = task.published / "failure.json"
                    if damaged:
                        assert result["exit"] == 125 and result["timing_error"]
                        assert not receipt.exists() and not library.exists()
                        assert json.loads(failure.read_bytes())["exit"] == 125
                        assert not pr.results.entries
                        return
                    if status == "failed":
                        assert result["exit"] == 26 and not receipt.exists() and not library.exists()
                        assert json.loads(failure.read_bytes())["live_checks"]["exit"] == 26
                        continue
                    assert result["exit"] == 0 and not failure.exists()
                    assert receipt.samefile(team.root / "results.json")
                    assert library.samefile(team.root / "artifacts/build/probe")
                    assert (task.published / "live-results.json").samefile(
                        team.root / "live-results.json"
                    )
                    async with team.member(60, None) as peer:
                        assert peer["input_sha256"]["/tests/results.json"] == result["results_sha256"]
                        probe = "test ! -w /tests/results.json && chmod +x /out/build/probe && /out/build/probe"
                        assert (await boxes.execute(None, peer["pod"], probe))["exit"] == 0
            assert len(boxes.builds) == 1 and len(boxes.checks) == 4

    asyncio.run(test())


@pytest.mark.parametrize("libraries", [set(), {"candidate"}, {"baseline"}])
def test_live_only_pod_copies_requested_libraries_but_reviewers_keep_both(
    tmp_path, monkeypatch, libraries
):
    async def test():
        run, boxes, review, models = await simulation_with_share(tmp_path, monkeypatch)
        check = run.project.pod_check
        check.live_libraries = libraries
        check.live_checks = {
            "data": "grep -qx ok /models/status\nls -1 /out/base/probe /out/build/probe 2>/dev/null || true"
        }
        assert (await review())["verdict"] == "pass"
        retry = await review()
        assert retry["verdict"] == "pass" and reviews.valid_team(run.data, retry)
        command = retry["commands"][0]
        assert command["reused_check"]
        for key, path in (("baseline", "/out/base/probe"), ("candidate", "/out/build/probe")):
            assert (path in boxes.checks[-1]) == (key in libraries)
        for peer in retry["peers"]:
            inputs = peer["executor"]["input_sha256"]
            assert "/tests/base/probe" in inputs and "/tests/artifacts/build/probe" in inputs

    asyncio.run(test())


def test_live_checks_see_current_data_even_after_interrupted_review(tmp_path, monkeypatch):
    async def test():
        run, boxes, review, models = await simulation_with_share(tmp_path, monkeypatch)
        run.project.pod_check.live_checks = {"model": LIVE}
        targeted = await review(11)
        assert targeted["verdict"] == "pass", targeted.get("answer")
        boxes.interrupt.add("r13")
        first = await review()
        assert first["verdict"] == "uncertain" and first["reused_review"] == targeted["id"]
        (models / "status").write_text("changed\n")
        retry = await review()
        assert retry["verdict"] == "reject" and not retry.get("peers"), retry.get("answer")
        command = retry["commands"][0]
        assert command["reused_check"]["review"] == first["id"]
        assert command["live_checks"]["exit"] == 26
        assert "new counterexample" in retry["answer"] and retry["reproduction"] == LIVE
        assert command["live_checks"]["uid"] != command["executor"]["uid"]
        receipt = json.loads((run.directory / retry["id"] / "cmd-1.json").read_bytes())
        assert receipt["command"] == LIVE and "COMPILED" not in receipt["output"]
        (models / "status").write_text("ok\n")
        recovered = await review()
        assert recovered["verdict"] == "pass" and reviews.valid_team(run.data, recovered)
        assert recovered["reused_review"] == targeted["id"]
        current = recovered["commands"][0]
        assert current["reused_check"]["review"] == first["id"]
        assert current["live_checks"]["uid"] != command["live_checks"]["uid"]
        assert "/tests/live-results.json" in recovered["peers"][0]["executor"]["input_sha256"]
        assert sum("COMPILED" in log for log in boxes.builds + boxes.checks) == 2
        assert sum("KL_BUILD_UNCHANGED" in log for log in boxes.builds) == 1
        assert sum("LIVE" in log for log in boxes.checks) == 4
        assert len(boxes.checks) == 7 and not boxes.active
        current["live_checks"] = first["commands"][0]["live_checks"]
        assert not reviews.valid_team(run.data, recovered)

    asyncio.run(test())


def test_single_reviewer_uses_the_checked_pod_after_live_tests(tmp_path, monkeypatch):
    async def test():
        run, boxes, review, _ = await simulation_with_share(tmp_path, monkeypatch)
        run.project.pod_check.parallel_review = run.data["settings"]["separate_review_pod"] = False
        run.project.pod_check.live_checks = {"model": LIVE}

        async def probe(row, result):
            pod = row["executor"]["pod"]
            assert result["live_checks"]["pod"] == pod
            receipt = await boxes.execute(None, pod, "/out/build/probe")
            assert receipt["exit"] == 0
            row["commands"].append(dict(kind="pod", exit=0, state="completed"))
            return dict(verdict="pass", summary="ok", reproduction="/out/build/probe")

        monkeypatch.setattr(run.acceptance, "pod_review", probe)
        row = await review()
        assert row["verdict"] == "pass" and reviews.valid_team(run.data, row)
        assert len(boxes.checks) == 3 and not boxes.active

    asyncio.run(test())


def test_live_timeout_keeps_ordinary_results_but_cannot_pass(tmp_path, monkeypatch):
    async def test():
        run, boxes, review, _ = await simulation_with_share(tmp_path, monkeypatch)
        run.project.pod_check.live_checks = {"model": LIVE}

        async def interrupt_live(executor, pod, command, seconds):
            if "echo LIVE" in command:
                raise TimeoutError
            return await boxes.execute(executor, pod, command, seconds)

        monkeypatch.setattr(verification, "execute", interrupt_live)
        failed = await review()
        assert failed["verdict"] == "uncertain" and not failed.get("peers")
        assert failed["commands"][-1]["live_checks"]["timeout"]
        monkeypatch.setattr(verification, "execute", boxes.execute)
        row = await review()
        assert row["commands"][0]["reused_check"]["review"] == failed["id"]
        assert reviews.valid_team(run.data, row) and len(boxes.checks) == 3

    asyncio.run(test())


def test_new_binary_after_incremental_build_gets_fresh_full_review(tmp_path, monkeypatch):
    async def test():
        # Change the link options on a restored build. Ninja should relink, and the
        # review must cover the binary that the full test actually used.
        command = COMMAND.replace("gcc $in", "gcc $flags $in").replace(
            "if test ! -d build; then",
            'if test -d build; then echo "  flags = -s" >>build/build.ninja; else',
        )
        monkeypatch.setitem(globals(), "COMMAND", command)
        run, boxes, review = await simulation(tmp_path, monkeypatch)
        targeted = await review(11)
        full = await review()
        assert targeted["verdict"] == full["verdict"] == "pass"
        assert "KL_BUILD_UNCHANGED" not in boxes.builds[-1] and "gcc -s" in boxes.builds[-1]
        assert "reused_review" not in full and len(full["peers"]) == 1
        assert reviews.valid_team(run.data, full)

    asyncio.run(test())


def test_live_failure_on_first_attempt_does_not_discard_ordinary_tests(tmp_path, monkeypatch):
    async def test():
        run, boxes, review, models = await simulation_with_share(tmp_path, monkeypatch)
        run.project.pod_check.live_checks = {"model": LIVE, "more": "echo NEXT"}
        (models / "status").write_text("changed\n")
        first = await review()
        assert first["verdict"] == "reject"
        command = first["commands"][-1]
        evidence = run.directory / first["id"] / f"cmd-{command['id']}-tests"
        assert json.loads((evidence / "results.json").read_bytes())["exit"] == 0
        assert json.loads((evidence / "live-results.json").read_bytes())["exit"] == 26
        (models / "status").write_text("ok\n")
        passed = await review()
        assert passed["verdict"] == "pass" and reviews.valid_team(run.data, passed)
        assert passed["commands"][0]["reused_check"]["review"] == first["id"]
        assert len(boxes.checks) == 5 and boxes.checks[-1].strip() == "NEXT"
        assert sum("LIVE" in log for log in boxes.checks) == 2
        assert not boxes.active and len(boxes.probes) == 1

    asyncio.run(test())


@pytest.mark.parametrize("persistent", [False, True])
def test_unrelated_files_on_shared_mount_do_not_trigger_work(tmp_path, monkeypatch, persistent):
    async def test():
        run, boxes, review, models = await simulation_with_share(tmp_path, monkeypatch)
        run.project.pod_check.build_workspace = persistent
        first = await review()
        assert first["verdict"] == "pass"
        (models / "unrelated").write_text("unrelated")
        again = await review()
        assert again["commands"][0]["reused_check"]["review"] == first["id"]
        assert "executor" not in again and reviews.valid_team(run.data, again)
        assert len(boxes.checks) == 2 and len(boxes.probes) == 2

    asyncio.run(test())


def test_result_scope_uses_commit_and_numbered_suite_lanes():
    check = SimpleNamespace(image=IMAGE)
    volumes = oci.ImageInputs([dict(mountPath="/ref", readOnly=True)], [], "layout", IMAGE)
    assert check_cache.immutable_images(check, volumes)
    assert not check_cache.immutable_images(SimpleNamespace(image="tools:latest"), volumes)
    assert not check_cache.immutable_images(check, oci.ImageInputs([], [], "layout", "src:latest"))
    identity = check_cache.key("commit", "full")
    assert identity != check_cache.key("other", "full")
    assert identity != check_cache.key("commit", "targeted")
    assert identity != check_cache.key("commit", "full", ["d1"])
    assert check_cache.key("commit", "full", ["d1"]) != check_cache.key("commit", "full", ["d2"])


@pytest.mark.parametrize(
    "issue", ["timeout", "timing_error", "skipped", "failure", "partial", "stage", "writable"]
)
def test_failed_or_incomplete_evidence_is_not_cacheable(tmp_path, issue):
    cache = check_cache.Results(tmp_path)
    result = dict(
        exit=0,
        report_sha256={"report": "original"},
        test_timings=[{"status": "passed"}],
        stages=[dict(exit=0)],
        executor={"readonly": True},
        results_sha256="test",
    )
    if issue in ("timeout", "timing_error"):
        result[issue] = True
    elif issue == "stage":
        result["stages"][0]["exit"] = 7
    elif issue == "writable":
        result["executor"]["readonly"] = False
    elif issue == "failure":
        result["exit"] = 2
    else:
        result["test_timings"][0]["status"] = issue
    cache.remember("key", {}, tmp_path, tmp_path, result)
    assert not cache.entries


def test_library_and_index_cleanup_preserves_archives_and_active_mounts(tmp_path, monkeypatch):
    cache = check_cache.Results(tmp_path)
    monkeypatch.setattr(check_cache, "MAX_BYTES", 8)
    monkeypatch.setattr(check_cache, "MAX_ENTRIES", 2)

    def add(key, data):
        out = tmp_path / key
        (out / "artifacts").mkdir(parents=True)
        (out / "artifacts/probe").write_bytes(data)
        archive = tmp_path / ("report-" + key)
        archive.mkdir()
        (archive / "ctest.xml").write_bytes(b"report")
        result = dict(
            exit=0,
            test_timings=[{"status": "passed"}],
            stages=[dict(exit=0)],
            executor={"readonly": True},
            report_sha256={"ctest.xml": hashlib.sha256(b"report").hexdigest()},
            artifact=dict(path="probe", size=len(data), sha256=hashlib.sha256(data).hexdigest()),
        )
        result["check_key"] = key
        raw = json.dumps(result).encode()
        (archive / "results.json").write_bytes(raw)
        result["results_sha256"] = hashlib.sha256(raw).hexdigest()
        cache.remember(key, dict(review=key, command=1), archive, out, result)
        shutil.rmtree(out)

    add("a", b"AAAA")
    add("b", b"AAAA")
    assert len(list(tmp_path.glob("checked-*"))) == 1
    active = tmp_path / "active"
    assert cache.restore("a", active)
    add("c", b"CCCC")
    assert list(cache.entries) == ["a", "c"]
    add("d", b"DDDDD")
    assert list(cache.entries) == ["d"]
    assert len(list(tmp_path.glob("checked-*"))) == 1
    assert len(list(tmp_path.glob("report-*/results.json"))) == 4
    assert (active / "artifacts/probe").read_bytes() == b"AAAA"


def test_missing_baseline_library_is_replaced_once(tmp_path, monkeypatch):
    async def test():
        run, boxes, review = await simulation(tmp_path, monkeypatch)
        first = await review()
        assert first["verdict"] == "pass"
        lib = run.projection.root / first["commands"][0]["library"]["path"]
        lib.unlink()
        again, other = await asyncio.gather(review(), review())
        assert again["verdict"] == other["verdict"] == "pass"
        assert (
            len(boxes.checks) == 3
        )  # second baseline had to be regenerated, identical candidate reused
        assert sum(1 for row in (again, other) for c in row["commands"] if c.get("reused_check")) == 2

    asyncio.run(test())


def test_lost_workspace_keeps_exact_result_without_another_build(tmp_path, monkeypatch):
    async def test():
        run, boxes, review = await simulation(tmp_path, monkeypatch)
        first = await review()
        assert first["verdict"] == "pass"
        assert len(boxes.builds) == 1
        shutil.rmtree(tmp_path / first["executor"]["workspace"]["claim"])
        assert not list(tmp_path.glob("kl-build-*"))
        retry = await review()
        assert retry["verdict"] == "pass" and "executor" not in retry
        assert len(boxes.builds) == 1
        assert len(boxes.checks) == 2 and len(list(run.projection.root.glob("checked-*"))) == 1
        run.project.pod_check.reuse_test_results = False
        repeat = await review()
        assert repeat["verdict"] == "pass" and len(boxes.checks) == 4
        assert not repeat.get("baseline_sources")
        assert not any(c.get("reused_check") for c in repeat["commands"])

    asyncio.run(test())


@pytest.mark.parametrize("accept", [True, False])
def test_phased_full_review_requires_independent_commands_and_final_evidence(
    tmp_path, monkeypatch, accept
):
    """Execute actual builds and checks with isolated early readers and cancellation."""

    async def test():
        run, boxes, review = await simulation(tmp_path, monkeypatch)
        run.data["spec"] = run.spec.model_dump(mode="json")
        other = run.new("dev", 12)
        other.update(state="completed", candidate=run.candidate("d11")["candidate"])
        run.candidate("d13")["sources"].append(other["id"])
        checks = run.project.pod_check
        checks.phased_review = True
        native = "ctest --no-tests=error --output-junit ctest-demo.xml"
        checks.command = f"""
cd /out
if [[ "$KL_TEST_PHASE" == test ]]; then
  test -f build/probe
  {native}
  echo KL_TESTS_COMPLETE
  exit {0 if accept else 4}
fi
{COMMAND.rstrip().removesuffix(native)}
if [[ "$KL_TEST_PHASE" == build ]]; then
  echo KL_BUILD_READY
  exit 0
fi
{native}
"""
        started = asyncio.Event()
        check_started = asyncio.Event()
        can_finish = asyncio.Event()
        initial = boxes.execute

        async def execute(executor, pod, cmd, seconds=60):
            if "export KL_TEST_PHASE=compile" in cmd or "export KL_TEST_PHASE=build " in cmd:
                await started.wait()
            if "export KL_TEST_PHASE=test " in cmd:
                check_started.set()
                await can_finish.wait()
            return await initial(executor, pod, cmd, seconds)

        monkeypatch.setattr(verification, "execute", execute)
        plans = set()
        probes = set()
        concluded = set()

        async def judge(row, flow, member):
            folder = tmp_path / member["id"]
            folder.mkdir()
            (folder / "instruction.txt").write_text("prepare")
            info = member["executor"]
            uid = info["uid"]

            async def turn(text, *, final=False):
                member["turn"] = uuid4().hex
                if text == "prepare":
                    proof = await initial(
                        None,
                        uid,
                        "test ! -e /out/build/probe && test ! -e /kl-build && test ! -e /tests/results.json",
                    )
                    assert proof["exit"] == 0
                    plans.add(uid)
                    started.set()
                elif not final:
                    await check_started.wait()
                    cmd = (
                        "test ! -e /tests/results.json && chmod +x /out/build/probe && "
                        "echo /out/build/probe >/out/repro.sh"
                    )
                    proof = await initial(None, uid, cmd)
                    assert proof["exit"] == 0
                    row["commands"].append(
                        dict(
                            id=len(row["commands"]) + 1,
                            kind="pod",
                            state="completed",
                            exit=0,
                            sandbox=uid,
                            peer=member["id"],
                        )
                    )
                    probes.add(uid)
                    can_finish.set()
                else:
                    assert "/tests/results.json" in info["input_sha256"]
                    assert flow.checked.is_set()
                    concluded.add(uid)
                return json.dumps(dict(verdict="pass", summary="independent", reproduction="run"))

            return json.loads(await flow.judge(member, folder, turn))

        monkeypatch.setattr(run.acceptance, "pod_review", judge)
        async with asyncio.timeout(20):
            row = await review()
        assert len(probes) == 1 and probes == plans
        assert row["verdict"] == ("pass" if accept else "reject"), row.get("answer")
        assert not boxes.active
        if accept:
            assert concluded == plans and reviews.valid_team(run.data, row)
            measurement = next(c for c in row["commands"] if c.get("measurement"))
            measurement["measurement"] = False
            assert not reviews.valid_team(run.data, row)
            measurement["measurement"] = True
            # Only an already published, pre-upgrade receipt may use legacy evidence.
            row["pipeline"].pop("independent_probe")
            measurement["measurement"] = False
            assert not reviews.valid_team(run.data, row)
            assert reviews.valid_team(run.data, row, published=True)
            row["pipeline"]["independent_probe"] = True
            measurement["measurement"] = True
            # An ordinary result hit still requires fresh three-turn reviews.
            plans.clear()
            probes.clear()
            concluded.clear()
            repeat = await asyncio.wait_for(review(), 20)
            assert len(plans) == 1 and plans == probes == concluded
            assert any(c.get("reused_check") for c in repeat["commands"])
            assert reviews.valid_team(run.data, repeat), repeat.get("answer")
            start = row["peers"][0]["phases"][-1]
            stamp = start["started"]
            start["started"] = 0
            assert not reviews.valid_team(run.data, row)
            start["started"] = stamp
            row["peers"][0]["executor"]["input_sha256"].pop("/tests/results.json")
            assert not reviews.valid_team(run.data, row)
        else:
            assert not concluded and row["pipeline"]["aborted"]
            evidence, _ = feedback.evidence(run.directory, row)
            assert "退出码 4" in evidence["summary"]
            assert evidence["reproduction"] == row["reproduction"] and row["reproduction"]
        await run.workspaces.close()
        run.projection.close()

    asyncio.run(test())


@pytest.mark.parametrize("before", [True, False])
def test_checkout_cleanup_error_does_not_override_review(tmp_path, monkeypatch, before):
    async def test():
        run, _, review = await simulation(tmp_path, monkeypatch)
        real = shutil.rmtree

        def fail_cleanup(path, *args, **kwargs):
            if Path(path) == run.directory / "r13" / "work":
                raise OSError("checkout busy")
            return real(path, *args, **kwargs)

        monkeypatch.setattr(shutil, "rmtree", fail_cleanup)
        if before:

            async def incomplete(*args):
                raise RuntimeError("no evidence")

            monkeypatch.setattr(run.acceptance, "verify_candidate", incomplete)
            with pytest.raises(RuntimeError, match="no evidence"):
                await review()
            row = run.data["agents"][-1]
            assert not feedback.decided(row)
        else:
            row = await review()
            assert row["verdict"] == "pass" and feedback.decided(row)
        assert "checkout busy" in row["cleanup_errors"][0]
        await run.workspaces.close()
        run.projection.close()

    asyncio.run(test())


def test_one_reviewer_per_submission_with_fresh_evidence(tmp_path, monkeypatch):
    async def test():
        run, boxes, review = await simulation(tmp_path, monkeypatch)
        try:
            for count in [0, 2, 3, 4, True, 1.0, -1]:
                with pytest.raises(ValueError):
                    reviews.validate_request(count)
            reviews.validate_request(0, defer=True)
            for count in [2, 3, 4]:
                with pytest.raises(ValueError):
                    reviews.validate_request(count, defer=True)
            with pytest.raises(ValueError):
                await review(11, reviewers=2)
            assert not boxes.checks and not boxes.probes
            targeted = await review(11, reviewers=1)
            full = await review(reviewers=1)
            assert targeted["verdict"] == full["verdict"] == "pass"
            assert len(targeted["peers"]) == len(full["peers"]) == 1
            assert len(set(boxes.probes)) == 2 and len(boxes.checks) == 3
            dev = run.candidate("d11")
            assert reviews.accepted(run.data, dev, targeted)
            assert reviews.valid_team(run.data, full)
            assert full["reused_review"] == targeted["id"]
            for change in (dict(peers=[]), dict(reviewers=2), dict(commands=[])):
                assert not reviews.accepted(run.data, dev, targeted | change)
                assert not reviews.valid_team(run.data, full | change)
            assert not reviews.accepted(run.data, dev, dict(targeted, peers=targeted["peers"] * 2))
            assert not reviews.valid_team(run.data, dict(full, peers=full["peers"] * 2))
            assert not reviews.valid_team(run.data, dict(full, peers=targeted["peers"]))
            assert not boxes.active
        finally:
            await run.workspaces.close()
            run.projection.close()

    asyncio.run(test())


NATIVE = COMMAND.replace(
    "ctest --no-tests=error --output-junit ctest-demo.xml",
    """
key=$(sha256sum build/probe CTestTestfile.cmake | sha256sum | cut -d' ' -f1)
if test -f /tests/suite-offers.json && grep -q "$key" /tests/suite-offers.json; then
    reused=true
else
    ctest --no-tests=error --output-junit ctest-demo.xml
    reused=false
fi
printf 'KL_SUITE_INPUTS {"demo":["%s",%s]}\\n' "$key" "$reused"
""",
)


@pytest.mark.parametrize("change", ["docs", "program", "damaged", "library"])
def test_reuse_only_identical_native_inputs_across_commits(tmp_path, monkeypatch, change):
    async def test():
        monkeypatch.setitem(globals(), "COMMAND", NATIVE)
        run, boxes, review = await simulation(tmp_path, monkeypatch)
        run.project.pod_check.reuse_native_suites = True
        first = await review(11)
        assert first["verdict"] == "pass", first.get("answer")
        entry = run.projection.results.entries[check_cache.key(first["sha"], "targeted")]
        assert entry.suites
        if change == "damaged":
            (entry.directory / "ctest-demo.xml").write_bytes(b"damaged")
        dev = run.new("dev", 12)
        work = run.directory / "d12/work"
        repo.branch(run.directory / "d11/work", work)
        if change == "program":
            (work / "test.c").write_text("int main(int n, char **v){ return n > 3; }")
        else:
            (work / "doc").write_text("no change to the executable")
        repo.git(work, "add", "-A")
        repo.git(work, "commit", "-qm", "next")
        sha = repo.revision(work)
        boxes.sources[sha] = work
        dev.update(state="completed", candidate=dict(sha=sha))
        if change == "library":
            # A stale declaration must never hide a different exported library.
            export = verification.export_library

            async def changed(*args):
                return (await export(*args)) | dict(sha256="0" * 64)

            monkeypatch.setattr(verification, "export_library", changed)
        second = await review(12, reviewers=1)
        if change in ("damaged", "library"):
            assert second.get("verdict") != "pass"
            assert check_cache.key(sha, "targeted") not in run.projection.results.entries
            return
        assert second["verdict"] == "pass" and reviews.accepted(run.data, dev, second)
        assert first["sha"] != second["sha"] and first["id"] != second["id"]
        entry = run.projection.results.entries[check_cache.key(sha, "targeted")]
        result = json.loads((entry.directory / "results.json").read_bytes())
        assert ("smoke" in boxes.checks[-1]) == (change == "program")
        if change == "docs":
            assert result["reused_suites"]["demo"]["review"] == first["id"]
            assert result["test_timings"][0]["reused"]
            assert (entry.directory / "previous/ctest-demo.xml").is_file()
            assert not entry.suites
        else:
            assert "reused_suites" not in result
        assert len(boxes.probes) == 2
        await run.workspaces.close()
        run.projection.close()

    asyncio.run(test())


@pytest.mark.parametrize("marker", ["", "echo KL_COMPILER_READY; echo KL_COMPILER_READY"])
def test_require_one_builder_receipt_before_running_tests(tmp_path, monkeypatch, marker):
    async def test():
        run, boxes, review = await simulation(tmp_path, monkeypatch)
        run.project.pod_check.command = COMMAND.replace("echo KL_COMPILER_READY", marker)
        row = await review(11)
        assert row["verdict"] == "uncertain" and not boxes.probes
        assert len(boxes.builds) == 1 and len(boxes.checks) == 1  # Only the baseline
        assert not list(tmp_path.glob("kl-build-*"))
        assert not run.projection.results.entries

    asyncio.run(test())
