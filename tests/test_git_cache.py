"""Shallow Git inputs share object storage, but never expose another checkout to a sandbox."""

import asyncio
import json
import subprocess
import tarfile
from contextlib import closing
from pathlib import Path

import pytest

from kernel_lab import git_cache, git_checkout, local_inputs, oci, repo
from kernel_lab.config import CacheRelease, ImageCache, PodCheck, PodInputs, Project
from kernel_lab.inputs import Projection


def commit(path):
    repo.git(path, "add", "-A")
    repo.git(path, "commit", "-qm", "update")
    return repo.revision(path)


@pytest.fixture
def project(tmp_path):
    src = tmp_path / "git"
    src.mkdir()
    repo.git(src, "init", "-q", "-b", "main")
    (src / "keep").write_text("same")
    (src / "remove").write_text("only reachable in old history")
    first = commit(src)
    (src / "remove").unlink()
    (src / "skip").write_text("intermediate")
    mid = commit(src)
    (src / "skip").unlink()
    (src / "run").write_text("modified")
    (src / "run").chmod(0o755)
    (src / "alias").symlink_to("keep")
    last = commit(src)
    (src / "untracked").write_text("local secret")
    tool = tmp_path / "tool"
    tool.write_text("readonly")
    inp = PodInputs(
        image="tools", claim="share", staging=tmp_path, aliases={"tool": "/work/tools/extra"}
    )
    project = Project(
        name="example",
        repo=src,
        brief="b",
        pod_development=True,
        inputs=inp,
        resources={"tool": tool, "other": tmp_path},
        pod_check=PodCheck(image="verify", command="true", run_uid=1000),
    )
    with closing(Projection(project, tmp_path / "tmp", src, {})) as pr:
        release = CacheRelease(
            sha256="1" * 64,
            dependencies=pr.dependency_key(),
            resources=["tool"],
            claims={"worker": "kl-cache-" + "b" * 32},
        )
    inp.node_cache = tmp_path / "release"
    inp.node_cache.write_text(release.model_dump_json())
    inp.image_inputs = ImageCache(
        publisher="127.0.0.1:1/test",
        reader="127.0.0.1:2/test",
        crane=tmp_path / "crane",
        auth=tmp_path,
        base="sha256:" + "a" * 64,
        cache_sha256=release.sha256,
        git_cache=True,
    )
    return project, first, mid, last


def test_layer_reconstructs_exact_shallow_tree_without_history(tmp_path, project):
    p, first, mid, last = project
    image = tmp_path / "image"
    image.mkdir()
    (image / "refs").mkdir()
    (image / "refs/tool").write_text("readonly")
    for sha in (first, last):
        source = tmp_path / sha
        repo.prepare(p.repo, source, sha)
        work = tmp_path / (sha + ".tmp")
        work.mkdir()
        previous = (p.repo, first) if sha == last else None
        bundle, info = git_cache.layer(source, sha, previous, work, local_inputs.archive, 1000)
        if previous:
            # Commit, tree, executable and symlink. Unchanged file comes from the first pack.
            assert info["objects"] == 4
        with tarfile.open(bundle) as tar:
            tar.extractall(image, filter="data")
    bare = image / "repo.git"
    assert repo.revision(bare) == last
    assert repo.git(bare, "rev-list", "--count", "HEAD") == "1"
    assert len(list((bare / "objects/pack").glob("*.pack"))) == 2
    repo.git(bare, "fsck", "--no-dangling")
    with pytest.raises(RuntimeError):
        repo.git(bare, "cat-file", "-e", mid)
    with pytest.raises(RuntimeError, match="read-only"):
        git_checkout.checkout(image, tmp_path, {}, last)
    for developer in (False, True):
        stage = tmp_path / str(developer)
        stage.mkdir()
        opts = dict(
            developer=developer, directories=[], files={"tool": "tools/extra"}, build_workspace=True
        )
        command = [
            "bwrap",
            "--unshare-all",
            "--die-with-parent",
            "--ro-bind",
            "/usr",
            "/usr",
            "--symlink",
            "usr/lib",
            "/lib",
            "--symlink",
            "usr/lib64",
            "/lib64",
            "--symlink",
            "usr/bin",
            "/bin",
            "--dev",
            "/dev",
            "--proc",
            "/proc",
            "--ro-bind",
            str(image),
            "/snapshot",
            "--bind",
            str(stage),
            "/stage",
            "--chdir",
            "/stage",
            "python3",
            "-I",
            "-c",
            Path(git_checkout.__file__).read_text(),
            json.dumps(opts),
        ]
        bad = subprocess.run([*command, first], capture_output=True)
        assert bad.returncode and b"revision mismatch" in bad.stderr
        (stage / "work").rmdir()
        # Provide the same termination message file as kubelet.
        log = tmp_path / "log"
        log.touch()
        command[command.index("--chdir") : command.index("--chdir")] = [
            "--bind",
            str(log),
            "/dev/termination-log",
        ]
        if not developer:
            volume = tmp_path / "build"
            seed = tmp_path / "seed"
            volume.mkdir()
            seed.mkdir()
            (seed / "baseline.json").write_text(
                json.dumps(dict(revision=first, files={"keep": ["same", 0o644, 100]}))
            )
            command[-1] = json.dumps(opts | {"build_baseline": True})
            command[1:1] = ["--bind", str(volume), "/kl-private", "--ro-bind", str(seed), "/kl-baseline"]
        subprocess.run([*command, last, *([] if developer else [first])], check=True)
        assert json.loads(log.read_text())["tree"] == repo.git(p.repo, "rev-parse", "HEAD^{tree}")
        assert (stage / "work/tools/extra").read_text() == "readonly"
        target = stage / "work"
        if developer:
            target = tmp_path / "sandbox"
            target.mkdir()
            repo.git(target, "init", "-q")
            repo.git(target, "index-pack", "--stdin", data=(stage / "base.pack").read_bytes())
            (target / ".git/shallow").write_text(last + "\n")
            repo.git(target, "checkout", "-q", "--detach", last)
            with pytest.raises(RuntimeError):
                repo.git(target, "cat-file", "-e", first)
        else:
            assert not (target / ".git").exists()
            stamp = (target / "run").stat().st_mtime_ns
            assert (target / "keep").stat().st_mtime == 100
            assert stamp > 100 * 10**9
            restored = tmp_path / "restore"
            restored.mkdir()
            command[command.index(str(stage))] = str(restored)
            command[1:7] = ["--bind", str(volume), "/kl-private"]
            subprocess.run([*command, last, first], check=True)
            assert (restored / "work/keep").stat().st_mtime == 100
            assert (restored / "work/run").stat().st_mtime_ns == stamp
            assert (restored / "work/alias").is_symlink()
            assert (target / "tools/extra").stat().st_mtime_ns == (
                image / "refs/tool"
            ).stat().st_mtime_ns
            assert (stage / "baseline").read_text().strip() == first
            assert (stage / "base/remove").read_text() == "only reachable in old history"
            assert not (stage / "base/.git").exists()
            assert not (stage / "base/run").exists()
            # Git can compare these two shallow trees with no intervening history.
            git = ["git", "--git-dir=" + str(bare), "--work-tree=" + str(target)]
            files = {"keep": ["same", 0o644, 100], "run": ["changed", 0o755, 100]}
            assert (
                git_checkout.source_times(
                    target, files, first, git=git, env={"GIT_INDEX_FILE": str(stage / "index")}
                )
                == 1
            )
            assert (target / "keep").stat().st_mtime == 100
            assert (target / "run").stat().st_mtime_ns == stamp
            # A trusted build of the candidate covers its changed files too.
            # The original source in /base must remain available for comparison.
            exact_stage = tmp_path / "exact"
            exact_stage.mkdir()
            command[command.index(str(restored))] = str(exact_stage)
            command[1:4] = ["--ro-bind", str(seed), "/kl-baseline"]
            (seed / "baseline.json").write_text(
                json.dumps(dict(revision=last, files={"run": ["changed", 0o755, 500]}))
            )
            subprocess.run([*command, last, first], check=True)
            assert (exact_stage / "work/run").stat().st_mtime == 500
            assert (exact_stage / "baseline").read_text() == first + "\n"
            assert (exact_stage / "base/remove").read_text() == "only reachable in old history"
        assert (target / "keep").read_text() == "same"
        assert (target / "alias").is_symlink() and (target / "run").stat().st_mode & 0o100
        assert not any((target / name).exists() for name in ("remove", "untracked", "skip"))


def test_shared_publication_and_candidate_isolation(tmp_path, project, monkeypatch):
    p, old, _, new = project
    images = {}
    parents = []

    async def registry(config, verb, *args, missing=False):
        if verb == "ls":
            return [t.rsplit(":", 1)[1] for t in images]
        if verb == "digest":
            assert missing
            return images.get(args[0])
        if verb == "manifest":
            return {"layers": [{}, {}]}
        assert verb == "append"
        parents.append(args[1].split("@")[-1])
        digest = "sha256:" + str(len(parents)) * 64
        images[args[-1]] = digest
        return digest

    monkeypatch.setattr(oci, "crane", registry)

    async def test():
        for sha in (old, new):
            base = tmp_path / sha
            repo.prepare(p.repo, base, sha)
            with closing(Projection(p, tmp_path / (sha + "test"), base, {})) as pr:

                async def use(vols, node=None):
                    data = {}
                    async with local_inputs.localize(None, pr, vols, node=node, receipt=data) as v:
                        assert all(m["readOnly"] for m in v.mounts)
                        assert not any("repo.git" in m["subPath"] for m in v.mounts)
                        return v, data["local_inputs"]

                dev, check = await asyncio.gather(
                    use(pr.development(None)), use(pr.verification(base, "baseline"), "worker")
                )
                assert (
                    dev[0].reference == check[0].reference
                    and dev[0].revision == check[0].revision == sha
                )
                assert "kl-node" not in dev[0].labels() and check[0].labels()["kl-node"] == "worker"
                assert dev[0].layout_id != check[0].layout_id
                assert sum(not v[1]["cache_hit"] for v in (dev, check)) == 1
                tag = p.inputs.image_inputs.publisher + ":" + dev[1]["source_key"]
                with monkeypatch.context() as patch:
                    patch.setitem(images, tag, "sha256:" + "f" * 64)
                    pinned, _ = await use(pr.verification(base, "baseline"))
                    assert pinned.reference == dev[0].reference
                assert not (pr.root / "base.pack").exists()
                if sha == old:
                    fork = tmp_path / "candidate"
                    repo.branch(base, fork)
                    (fork / "test").write_text("candidate")
                    candidate_sha = commit(fork)
                    candidate, info = await use(pr.verification(fork, "d1"))
                    assert candidate.revision == candidate_sha and info["previous"] == old
                    assert candidate.baseline == old
                    assert candidate.labels()["kl-base-a"] + candidate.labels()["kl-base-b"] == old
                    assert "kl-base-a" not in dev[0].labels()
                    assert {m["mountPath"] for m in candidate.mounts} >= {"/work", "/base", "/kl-base"}
                    assert candidate.reference != check[0].reference
                    assert candidate.layout_id == check[0].layout_id
                else:
                    assert dev[1]["previous"] == old and dev[1]["objects"] == 4
                with pytest.raises(ValueError, match="预置缓存"):
                    await use(pr.development(None), "unapproved")
        assert parents == [p.inputs.image_inputs.base, "sha256:" + "1" * 64, "sha256:" + "1" * 64]

    asyncio.run(test())


def test_frozen_reference_changes_without_republishing_git(tmp_path, project, monkeypatch):
    p, _, _, sha = project
    p.inputs.frozen_refs = ["tool"]
    base = tmp_path / "base"
    repo.prepare(p.repo, base, sha)
    original = p.resources["tool"]
    images = {}
    uploaded = []

    async def registry(config, verb, *args, missing=False):
        if verb == "digest":
            if ":git-v1-" in args[0]:
                return "sha256:" + "f" * 64
            return images.get(args[0])
        assert verb == "append" and args[1].endswith("f" * 64)
        with tarfile.open(args[3]) as layer:
            assert layer.getnames() == ["refs/tool"]
            uploaded.append(layer.extractfile("refs/tool").read())
        images[args[-1]] = "sha256:" + str(len(uploaded)) * 64
        return images[args[-1]]

    monkeypatch.setattr(oci, "crane", registry)

    async def check():
        refs = []
        for index, expected in enumerate((b"readonly", b"updated", b"updated")):
            with closing(Projection(p, tmp_path / "runs" / f"run{index}", base, {})) as projection:
                original.write_bytes(b"updated")
                assert projection.project.resources["tool"].read_bytes() == expected
                assert p.resources["tool"] == original
                hashes = projection.pinned_paths()
                assert hashes["/refs/tool"] == hashes["/work/tools/extra"]
                metadata = {}
                async with local_inputs.localize(
                    None, projection, projection.development(None), receipt=metadata
                ) as dev:
                    refs.append(dev.reference)
                async with local_inputs.localize(
                    None, projection, projection.verification(base, "baseline")
                ) as check:
                    assert dev.reference == check.reference
                    assert json.loads(projection.manifest(check.mounts))["refs"] == hashes
                    assert metadata["local_inputs"]["ref_sha256"] == projection.ref_hashes
        assert refs[0] != refs[1] == refs[2]
        assert uploaded == [b"readonly", b"updated"]

    asyncio.run(check())


def test_changes_include_all_paths_hunks_and_prior_rounds(tmp_path):
    repo.git(tmp_path, "init", "-qb", "main")
    f = tmp_path / "some spaces\nand 换行.cpp"
    f.write_text("a\nb\nc\nd\ne\n")
    (tmp_path / "removed").write_text("old\n")
    base = commit(tmp_path)
    assert not repo.changed_lines(tmp_path, base, base)
    f.write_text("x\nb\nc\nd\nnew\nend\n")
    (tmp_path / "removed").rename(tmp_path / "renamed")
    commit(tmp_path)
    for n in range(125):
        (tmp_path / str(n)).write_text("diff --git\n@@ -1 +1 @@")
    (tmp_path / "binary").write_bytes(b"\x00")
    current = commit(tmp_path)
    changes = repo.changed_lines(tmp_path, base, current)
    assert len(changes) == 129
    assert changes[f.name] == [(1, 1), (5, 2)]
    assert changes["124"] == [(1, 2)]
    assert changes["removed"] == [(0, 0)]
    assert changes["renamed"] == [(1, 1)]
    assert changes["binary"] == []


def test_only_the_pinned_build_image_can_seed_private_workspaces(tmp_path, project, monkeypatch):
    from kernel_lab import baseline, volume_policy
    from kernel_lab.config import BuildBaseline

    p, first, _, last = project
    p.inputs.ccache_ref = "refs/heads/main"
    p.inputs.baseline = BuildBaseline(script="tool", targets=["test"])
    p.inputs.image = p.pod_check.image = "runtime@sha256:" + "a" * 64
    root = tmp_path / "base"
    repo.prepare(p.repo, root, first)
    head = tmp_path / "clean-candidate"
    repo.prepare(p.repo, head, last)
    hit = True

    async def registry(*args, **kwargs):
        return "sha256:" + "1" * 64, dict(cache_hit=True)

    async def resolve(projection, label, **kwargs):
        if not hit:
            return None
        return oci.BuildArtifact("r@sha256:" + "b" * 64, last, "profile")

    monkeypatch.setattr(git_cache, "publish", registry)
    monkeypatch.setattr(baseline, "resolve", resolve)

    async def load(pr, volumes, **kw):
        async with local_inputs.localize(None, pr, volumes, **kw) as data:
            return data

    with closing(Projection(p, tmp_path / "round", root, {})) as pr:
        dev = asyncio.run(load(pr, pr.development(None), checkout=(p.repo, last)))
        assert dev.build.revision == last and dev.checkout_revision == last and dev.revision == first
        assert "kl-compiler" not in dev.labels()
        assert "kl-node" not in dev.labels()

        volumes = pr.verification(head, "d")

        def candidate():
            return asyncio.run(load(pr, volumes))

        assert candidate().build.revision == last
        hit = False
        assert candidate().build is None
        pr.inputs.node_ccache = True
        assert "kl-compiler" not in json.dumps(volume_policy.policy(pr))
        pr.project.pod_check.build_workspace = True
        spec = json.dumps(volume_policy.policy(pr))
        assert "/kl-private" in spec and "/out" in spec
        assert "kl-compiler" not in spec


def test_two_checkouts_rebuild_only_the_changed_translation_unit(tmp_path):
    """Use real Git and Ninja with the fresh checkout path mounted at the same location."""
    import os
    import shutil

    src, output = tmp_path / "src", tmp_path / "out"
    output.mkdir()
    src.mkdir()
    repo.git(src, "init", "-qb", "main")
    graph = output / "build.ninja"
    graph.write_text(
        "rule cc\n  command = cc -c $in -o $out\nbuild a.o: cc ../src/a.c\nbuild b.o: cc ../src/b.c\n"
    )
    for index, expected in enumerate([2, 1, 0]):
        if index:
            shutil.rmtree(src)
            src.mkdir()
            repo.git(src, "init", "-qb", "main")
        (src / "a.c").write_text("int a = 1;")
        (src / "b.c").write_text(f"int b = {min(index, 1)};")
        head = commit(src)
        git_checkout.workspace_times(src, ["git", "-C", str(src)], os.environ, output, head)
        built = subprocess.check_output(["ninja", "-C", output], text=True)
        assert built.count("cc -c ") == expected
        if index == 1:
            assert "b.c" in built and "a.c" not in built


def test_task_pod_private_volumes_and_one_resource_budget(tmp_path, project):
    from copy import deepcopy
    from types import SimpleNamespace

    from kernel_lab import task_pod

    config, _, _, head = project
    config.pod_check.parallel_review = True
    settings = SimpleNamespace(executor=SimpleNamespace(image="dev"), pod_cpu=4, pod_memory_mb=4096)
    with closing(Projection(config, tmp_path / "round", config.repo, {})) as pr:
        key, mounts, _ = git_cache.layout(pr, True)
        seed = oci.BuildArtifact("build@sha256:" + "2" * 64, head, "release")
        image = oci.ImageInputs([], mounts, key, "test@sha256:" + "1" * 64, head, build=seed)
        task = task_pod.TaskPod(settings, pr, image, "f" * 32)
        task.dev_claim, task.build_claim = "dev-pvc", "review-pvc"
        manifest = task_pod.template(task)
        assert manifest["spec"]["replicas"] == 1
        spec = manifest["spec"]["template"]["spec"]
        assert (
            spec["resources"]["requests"] == spec["resources"]["limits"] == {"cpu": "4", "memory": "4Gi"}
        )
        assert not spec["automountServiceAccountToken"]
        assert all("resources" not in c for c in spec["containers"])
        mounts = {c["name"]: {v["mountPath"]: v for v in c["volumeMounts"]} for c in spec["containers"]}
        assert not mounts["developer"]["/work"]["readOnly"]
        assert mounts["developer"]["/tests"]["readOnly"]
        assert mounts["developer"]["/tests"]["subPath"].endswith("/" + task.published.name)
        assert mounts["developer"]["/tests"] != mounts["reviewer"]["/tests"]
        assert mounts["reviewer"]["/tests"] == mounts["tests"]["/tests"]
        assert {"/kl-build", "/kl-baseline"}.isdisjoint(mounts["developer"])
        assert "artifacts" not in {m["name"] for m in mounts["developer"].values()}
        assert mounts["builder"]["/kl-baseline"]["readOnly"]
        assert not mounts["source"]["/stage"]["readOnly"]
        assert set(mounts["source"]) == {"/stage", "/base.pack"}
        assert not mounts["builder"]["/out"]["readOnly"]
        assert mounts["tests"]["/kl-build"]["readOnly"]
        assert "/kl-build" not in mounts["reviewer"]
        for name in ("builder", "tests", "reviewer"):
            assert mounts[name]["/work"]["readOnly"]
            assert mounts[name]["/tests"]["readOnly"]
            assert "development" not in [m["name"] for m in mounts[name].values()]
        assert task.tokens["developer"] != task.tokens["reviewer"]
        assert not any(t in json.dumps(manifest) for t in task.tokens.values())

        pod = dict(
            metadata=dict(ownerReferences=[dict(uid="task", controller=True)]), spec=deepcopy(spec)
        )
        task_pod.validate_pod(pod, spec, "task")
        with pytest.raises(RuntimeError):
            task_pod.validate_pod(pod, spec, "other")
        for key, value in (("shareProcessNamespace", True), ("resources", {}), ("hostNetwork", True)):
            with pytest.raises(RuntimeError):
                task_pod.validate_pod(dict(pod, spec=dict(spec, **{key: value})), spec, "task")
        role = next(c for c in pod["spec"]["containers"] if c["name"] == "reviewer")
        next(m for m in role["volumeMounts"] if m["mountPath"] == "/work")["readOnly"] = False
        with pytest.raises(RuntimeError):
            task_pod.validate_pod(pod, spec, "task")
