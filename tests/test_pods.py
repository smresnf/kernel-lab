"""Remote workspace boundaries, Git integrity and Codex event routing."""

import asyncio
import json
import os
import secrets
from contextlib import AsyncExitStack
from pathlib import Path
from types import SimpleNamespace

import pytest

from kernel_lab import appserver, pods, repo
from kernel_lab.config import Project, Settings


def test_pod_requires_explicit_configuration(tmp_path):
    entry = dict(name="example", repo=tmp_path, brief="work", pod_development=True)
    with pytest.raises(ValueError, match="executor"):
        Settings(projects={"x": entry})
    with pytest.raises(ValueError, match="资料挂载"):
        Project(**entry, resources={"models": tmp_path})


def test_missing_pod_name_blocks_delivery(monkeypatch):
    async def incomplete_receipt(*args, **kwargs):
        return "a" * 40 + "\n0\n" + "b" * 64

    monkeypatch.setattr(pods, "run", incomplete_receipt)
    with pytest.raises(RuntimeError, match="Pod 名"):
        asyncio.run(pods.collect(None, {"pod": "developer"}, "c" * 40))


def test_history_only_keeps_git_delta_and_restores_without_live_alternates(tmp_path):
    repo.git(tmp_path, "init", "-qb", "main")
    (tmp_path / "payload").write_bytes(os.urandom(2**20))
    repo.git(tmp_path, "add", "payload")
    repo.git(tmp_path, "commit", "-qm", "base")
    sha = repo.revision(tmp_path)
    base, work = tmp_path / "base", tmp_path / "candidate"
    repo.prepare(tmp_path, base, sha)
    repo.branch(base, work)
    (work / "change").write_text("fix")
    assert not repo.compact(work, sha, base)
    assert (work / "change").read_text() == "fix"
    candidate = repo.freeze(work, sha, tmp_path / "change.patch", "fix")
    head = candidate["sha"]
    with pytest.raises(ValueError):
        repo.compact(work, sha, base)
    assert repo.compact(work, head, base)
    assert {p.name for p in work.iterdir()} == {".git"}
    assert sum(p.stat().st_size for p in work.rglob("*") if p.is_file()) < 256 * 1024
    assert repo.revision(work, "HEAD^") == sha
    dest = tmp_path / "restored"
    repo.branch(work, dest)
    assert not (dest / ".git/objects/info/alternates").exists()
    assert (dest / "change").read_text() == "fix"
    assert (dest / "payload").read_bytes() == (tmp_path / "payload").read_bytes()
    assert repo.revision(dest) == head and not repo.git(dest, "status", "--porcelain")


@pytest.mark.parametrize("failure", ["repack", "fsck"])
def test_compaction_preserves_files_on_failure(tmp_path, monkeypatch, failure):
    repo.git(tmp_path, "init", "-qb", "main")
    (tmp_path / "source").write_text("original")
    repo.git(tmp_path, "add", "source")
    repo.git(tmp_path, "commit", "-qm", "base")
    sha = repo.revision(tmp_path)
    base, work = tmp_path / "base", tmp_path / "candidate"
    repo.prepare(tmp_path, base, sha)
    repo.branch(base, work)
    git = repo.git

    def fail(path, command, *args, **kwargs):
        if command == failure:
            raise RuntimeError(failure)
        return git(path, command, *args, **kwargs)

    monkeypatch.setattr(repo, "git", fail)
    if failure == "fsck":
        with pytest.raises(RuntimeError, match="fsck"):
            repo.compact(work, sha, base)
    else:
        assert not repo.compact(work, sha, base)
    assert (work / "source").read_text() == "original"
    assert git(work, "show", "HEAD:source") == "original"


def test_pack_and_patch_boundary(tmp_path):
    original = tmp_path / "original"
    original.mkdir()
    repo.git(original, "init", "-q")
    (original / "file").write_text("old")
    repo.git(original, "add", ".")
    repo.git(original, "commit", "-qm", "previous")
    old = repo.revision(original)
    (original / "file").write_text("base")
    repo.git(original, "commit", "-qam", "base")
    (original / "private").write_text("not tracked")
    sha = repo.revision(original)
    base = tmp_path / "base"
    repo.prepare(original, base, sha)
    pack = tmp_path / "snapshot"
    repo.export_pack(base, sha, pack)
    pod = tmp_path / "pod"
    pod.mkdir()
    repo.git(pod, "init", "-q")
    repo.git(pod, "unpack-objects", data=pack.read_bytes())
    (pod / ".git/shallow").write_text(sha + "\n")
    repo.git(pod, "checkout", "-q", "--detach", sha)
    assert not (pod / "private").exists()
    with pytest.raises(RuntimeError):
        repo.git(pod, "cat-file", "-e", old)
    (pod / "file").unlink()
    (pod / "new").write_bytes(b"\x00binary\xff")
    repo.git(pod, "add", "-A")
    tree = repo.git(pod, "write-tree")
    patch = repo.git(pod, "diff", "--cached", "--binary", sha, binary=True)
    for x in ("good", "bad", "empty"):
        (tmp_path / x).mkdir()
    c = repo.import_patch(base, sha, tmp_path / "good", patch, tree, "import")
    assert repo.revision(tmp_path / "good/work") == c["sha"]
    assert (tmp_path / "good/work/new").read_bytes() == b"\x00binary\xff"
    delta = repo.delta(tmp_path / "good/work", sha, c["sha"])
    repo.git(pod, "unpack-objects", data=delta)
    repo.git(pod, "merge-base", "--is-ancestor", sha, c["sha"])
    assert repo.git(pod, "rev-parse", c["sha"] + "^{tree}") == tree
    with pytest.raises(RuntimeError):
        repo.git(pod, "cat-file", "-e", old)
    with pytest.raises(ValueError, match="Git 树"):
        repo.import_patch(base, sha, tmp_path / "bad", patch, "0" * 40, "mismatch")
    assert not (tmp_path / "bad/change.patch").exists()
    assert (
        repo.import_patch(base, sha, tmp_path / "empty", b"", repo.git(base, "write-tree"), "empty")
        is None
    )
    assert repo.revision(original) == sha and (original / "file").read_text() == "base"


class Protocol:
    """A local JSON-RPC peer. Reply to the second turn before the first."""

    def __init__(self):
        self.stdout = asyncio.StreamReader()
        self.stdin = self
        self.turns = []
        self.local = False
        self.wrong = False

    async def drain(self):
        pass

    def emit(self, **msg):
        self.stdout.feed_data(json.dumps(msg).encode() + b"\n")

    def write(self, data):
        msg = json.loads(data)
        if "id" not in msg:
            return
        p = msg["params"]
        reply = {}
        if msg["method"] == "account/read":
            reply = {"account": {"type": "chatgpt"}}
        if msg["method"] == "environment/info":
            if p["environmentId"] == "local" and not self.local:
                self.emit(id=msg["id"], error={"message": "unknown environment id local"})
                return
            reply = {"cwd": "file:///work"}
        if msg["method"] == "thread/start":
            assert p["ephemeral"] and len(p["environments"]) == 1
            name = p["environments"][0]["environmentId"]
            reply = {"thread": {"id": name, "environments": [] if self.wrong else p["environments"]}}
        if msg["method"] == "turn/start":
            key = p["threadId"]
            assert p["environments"] == [dict(environmentId=key, cwd="/work")]
            self.turns.append(key)
            reply = {"turn": {"id": key}}
            if len(self.turns) == 2:
                for name in reversed(self.turns):
                    self.emit(
                        method="item/completed",
                        params=dict(
                            threadId=name,
                            turnId=name,
                            item={"type": "agentMessage", "text": "only " + name},
                        ),
                    )
                    self.emit(
                        method="turn/completed",
                        params=dict(threadId=name, turn={"id": name, "status": "completed"}),
                    )
        self.emit(id=msg["id"], result=reply)


def test_threads_demultiplex_and_fail_closed():
    async def run():
        peer = Protocol()
        app = appserver.AppServer(peer)

        def start(name):
            return app.develop(name, "ws://127.0.0.1:1234", "dummy", None, "test", lambda *_: None)

        try:
            await app.initialize()
            assert await asyncio.wait_for(asyncio.gather(start("one"), start("two")), 2) == [
                "only one",
                "only two",
            ]
            peer.wrong = True
            with pytest.raises(RuntimeError, match="指定工作区"):
                await start("three")
            assert len(peer.turns) == 2
            peer.local = True
            with pytest.raises(RuntimeError, match="本机工作区"):
                await app.initialize()
        finally:
            peer.stdout.feed_eof()
            await app.reader

    asyncio.run(run())


def test_disconnect_cancels_only_remote_work():
    async def run():
        cancelled = asyncio.Event()

        async def work():
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        with pytest.raises(RuntimeError, match="转发中断"):
            await pods.watch_forward(SimpleNamespace(wait=lambda: asyncio.sleep(0)), work())
        assert cancelled.is_set()

    asyncio.run(run())


@pytest.mark.skipif(not os.getenv("KERNEL_LAB_PODS"), reason="Needs OpenSandbox K8s and Codex auth")
def test_two_live_pods(tmp_path, monkeypatch):
    from opensandbox import Sandbox

    settings = Settings.load(Path(os.environ["KERNEL_LAB_PODS"]))
    project = settings.projects["vector"]
    sha = repo.revision(project.repo)
    base = tmp_path / "base"
    assert project.pod_development and not repo.prepare(project.repo, base, sha)
    pack = tmp_path / "base.pack"
    repo.export_pack(base, sha, pack)

    renewed = set()
    both_renewed = asyncio.Event()
    renew = Sandbox.renew

    async def observe(box, duration):
        before = (await box.get_info()).expires_at
        result = await renew(box, duration)
        if (await box.get_info()).expires_at > before:
            renewed.add(str(box.id))
            if len(renewed) == 2:
                both_renewed.set()
        return result

    monkeypatch.setattr(pods, "RENEW_SECONDS", 2)
    monkeypatch.setattr(Sandbox, "renew", observe)

    async def run():
        async with AsyncExitStack() as stack:
            app = await stack.enter_async_context(appserver.connect())
            boxes = []
            for seconds in (None, 3600):
                boxes.append(await stack.enter_async_context(pods.allocate(settings, seconds)))
            info = [b.info for b in boxes]
            assert len({i["uid"] for i in info}) == 2
            if required := os.getenv("KERNEL_LAB_REQUIRED_NODES"):
                expected = set(required.split(","))
                assert len(expected) == 2 and {i["node"] for i in info} == expected
            tunnels = []
            for n, (b, i) in enumerate(zip(boxes, info, strict=True)):
                token = secrets.token_hex(32)
                await pods.prepare(b, i, sha, pack, token)
                url, proc = await stack.enter_async_context(pods.tunnel(settings.executor, i["pod"]))
                tunnels.append(proc)
                await app.call(
                    "environment/add",
                    environmentId=f"test-{n}",
                    execServerUrl=url,
                    authBearerToken=token,
                )
                await pods.run(b, f"echo {n} >same-path; echo {n} >/out/same-path; touch only-{n}")
            for n, (b, i) in enumerate(zip(boxes, info, strict=True)):
                assert (await app.call("environment/info", environmentId=f"test-{n}"))[
                    "cwd"
                ] == "file:///work"
                assert (
                    await pods.run(b, f"test ! -e only-{1 - n} && cat same-path /out/same-path")
                    == f"{n}\n{n}"
                )
                patch, tree = await pods.collect(b, i, sha)
                folder = tmp_path / f"dev-{n}"
                folder.mkdir()
                candidate = repo.import_patch(base, sha, folder, patch, tree, "check")
                assert set(candidate["files"]) == {f"only-{n}", "same-path"}
            tunnels[0].terminate()
            with pytest.raises(RuntimeError, match="转发中断"):
                await pods.watch_forward(tunnels[0], asyncio.sleep(4))
            assert (await app.call("environment/info", environmentId="test-1"))["cwd"] == "file:///work"
            with pytest.raises(appserver.RpcError, match="unknown environment"):
                await app.call("environment/info", environmentId="local")
            async with asyncio.timeout(15):
                await both_renewed.wait()
            assert renewed == {i["sandbox"] for i in info}

    asyncio.run(run())


def test_resume_rebinds_only_requested_thread_to_new_pod():
    async def run():
        peer = Protocol()
        app = appserver.AppServer(peer, persistent=True)
        wrong_id = False
        events = {}

        async def call(method, **params):
            if method == "environment/add":
                assert params["environmentId"] == "d1v2"
                return {}
            if method == "environment/info":
                return {"cwd": "/work"}
            if method == "thread/resume":
                assert params["threadId"] == "old"
                return {
                    "thread": {
                        "id": "wrong" if wrong_id else "old",
                        "environments": [dict(environmentId="d1", cwd="/work")],
                    }
                }
            assert method == "turn/start"
            assert params["threadId"] == "old"
            assert params["environments"] == [dict(environmentId="d1v2", cwd="/work")]
            peer.emit(
                method="item/completed",
                params=dict(threadId="old", turnId="new", item={"type": "agentMessage", "text": "ok"}),
            )
            peer.emit(
                method="turn/completed",
                params=dict(threadId="old", turn={"id": "new", "status": "completed"}),
            )
            return {"turn": {"id": "new"}}

        app.call = call

        async def resume():
            return await app.develop(
                "d1v2",
                "ws://127.0.0.1:1234",
                "dummy",
                None,
                "feedback",
                events.__setitem__,
                resume="old",
            )

        try:
            assert await asyncio.wait_for(resume(), 2) == "ok"
            assert events["thread"] == events["resumed_thread"] == "old"
            assert events["turn"] == "new"
            wrong_id = True
            with pytest.raises(RuntimeError, match="没有恢复"):
                await resume()
        finally:
            peer.stdout.feed_eof()
            await app.reader

    asyncio.run(run())


def test_zm_development_checks_avoid_only_duplicate_verification(tmp_path):
    import subprocess
    import tomllib

    from kernel_lab import agent

    project = tomllib.loads((Path(__file__).parents[1] / "examples/zmproject/project.toml").read_text())
    zm = Project(**project["projects"]["zm"])
    row = {"name": "agent", "base": "d5" * 20}
    spec = SimpleNamespace(goal="task", reviewers=1)
    assert "不重复跑整个模块" in agent.pod_prompt(zm, spec, row)
    spec.reviewers = 0
    assert "不重复跑整个模块" not in agent.pod_prompt(zm, spec, row)
    build = tmp_path / "mock build.sh"
    build.write_text('KL_BUILD_SCRIPT="${BASH_SOURCE[0]}"\n')
    manifest = tmp_path / "inputs.json"
    manifest.write_text(json.dumps({"mounts": {"build": {"target": str(build)}}}))
    setup, separator, _ = zm.inputs.before_commit.partition('bash "$KL_BUILD_SCRIPT"')
    assert separator
    shell = (
        setup.replace("/tmp/lab-inputs.json", str(manifest)) + 'printf "target=%s\\n" "${targets[@]}"'
    )

    def targets(enabled, *, shared=False):
        out = subprocess.check_output(
            ["bash", "-ec", shell],
            cwd=tmp_path,
            env={
                **os.environ,
                "KL_INDEPENDENT_CHECK": str(enabled),
                "KL_SHARED_CHECK": str(int(shared)),
            },
            text=True,
        )
        return [s.split("=")[1] for s in out.splitlines() if s.startswith("target=")]

    assert not targets(1)
    assert not targets(1, shared=True)
    assert len(targets(0)) == 4
    extra = tmp_path / "zmkernel/test/simple/tri_contact_degenerate_test.cpp"
    extra.parent.mkdir(parents=True)
    extra.touch()
    assert targets(1) == ["tri_contact_degenerate_test"]
    assert targets(1, shared=True) == ["tri_contact_degenerate_test"]
    assert len(targets(0)) == 5
