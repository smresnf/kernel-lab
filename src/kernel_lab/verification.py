"""Run controlled checks and pass frozen inputs to the independent reviewer."""

import asyncio
import hashlib
import json
import os
import re
import secrets
import shlex
import shutil
import tempfile
import time
import zipfile
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext, suppress
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

from . import (
    check_cache,
    failure_control,
    feedback,
    local_inputs,
    pods,
    repo,
    review_compiler,
    samples,
    sandbox,
    task_review,
    timings,
    transfer,
)
from .baseline import restore_command
from .oci import ImageInputs
from .workspaces import Mount


class EnvironmentStartError(RuntimeError):
    """No controlled process ran. A baseline may retry allocation once."""


def check_steps(project, suite):
    steps = []
    if check := project.pod_check:
        steps.append(("main", check.command))
        if suite:
            steps.append(("suite/" + suite, check.suites[suite]))
    steps.extend(("check/" + name, cmd) for name, cmd in project.checks.items())
    return tuple(steps)


def script(steps):
    """Command text for receipts. The executor runs each step separately."""
    if len(steps) == 1:
        return steps[0][1]
    return "\n".join(shlex.join(["bash", "-eo", "pipefail", "-c", cmd]) for _, cmd in steps)


async def run_checks(
    executor,
    pod,
    check,
    steps,
    candidate,
    suite_lanes,
    scope,
    workspace,
    *,
    deadline=None,
):
    """One isolated Bash per check in the same prepared Pod, with one shared deadline."""
    steps = steps or (("main", check.command),)
    receipts = []
    output = []
    evidence = {}
    export = "export KL_BUILD_WORKSPACE=/kl-build\n" if workspace else ""
    if deadline is None:
        deadline = time.monotonic() + check.seconds
    for name, command in steps:
        lanes = suite_lanes if name.startswith("suite/") and suite_lanes else (candidate,)
        for lane in lanes:
            cmd = (
                export
                + f"export WORK_OUTPUT=/out LAB_CANDIDATE={shlex.quote(lane)} KL_TEST_SCOPE={scope}\n"
                + "set -o pipefail\n"
                + command
                + "\n"
            )
            try:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                result = await execute(executor, pod, cmd, remaining)
            except TimeoutError:
                result = dict(exit=124, timeout=True, output=f"受控测试超过 {check.seconds} 秒")
            receipts.append(dict(name=name, lane=lane, exit=result["exit"]))
            if len(steps) > 1:
                output.append(f"\n[{name} · {lane}]\n")
            output.append(result["output"])
            if result["exit"] != 0 or result.get("timeout"):
                return dict(result, output="".join(output)[-sandbox.MAX_OUTPUT :], stages=receipts)
            if name == "main":
                declarations = re.findall(r"^KL_SUITE_INPUTS (.+)$", result["output"], re.MULTILINE)
                if len(declarations) == 1:
                    evidence["suite_declaration"] = declarations[0]
                if "KL_TESTS_COMPLETE" in result["output"].splitlines():
                    evidence["tests_complete"] = True
                if reuse := re.search(
                    r"^KL_REUSED_TESTS ([1-9][0-9]*)$", result["output"], re.MULTILINE
                ):
                    evidence["reuse_count"] = int(reuse[1])
    return dict(result, output="".join(output)[-sandbox.MAX_OUTPUT :], stages=receipts, **evidence)


def review_box(settings, ttl, volumes, task, role, workspace=None):
    if task:
        if task.revision != volumes.revision:
            raise RuntimeError("任务容器当前提交不符")
        return task_review.container(task, role, workspace)
    options = dict(workspace=workspace) if workspace else {}
    return pods.allocate(settings, ttl, volumes, role="review", **options)


async def build_only(
    settings,
    check,
    volumes,
    workspace,
    *,
    ttl,
    hashes,
    on_start,
    candidate,
    scope,
    task=None,
    additions=None,
):
    """Only the operator's build phase may write to this lane's private output."""
    executor = settings.executor
    command = "export KL_TEST_PHASE=compile\n"
    if workspace.prior:
        volumes = replace(volumes, build=None)
    if additions and additions.required:
        # An old direct-mode entry cannot know about newly visible headers.
        # Let the real preprocessor resolve includes, including on subsequent edits.
        command += "export CCACHE_NODIRECT=1\n"
        if volumes.build and volumes.build.revision != volumes.revision:
            volumes = replace(volumes, build=None)
    async with review_box(settings, ttl, volumes, task, "builder", workspace) as box:
        info = box.info
        info.update(created=round(time.time(), 3), revision=volumes.revision, baseline=volumes.baseline)
        if additions and additions.required:
            info["workspace"]["dependency_inputs"] = list(additions.required)
        if on_start:
            on_start(info)
        await prepare_inputs(executor, info, volumes, check, hashes)
        await restore_build(executor, info, volumes)
        info["build_started"] = time.time()
        deadline = time.monotonic() + check.seconds
        result = await run_checks(
            executor,
            pods.target(info),
            check,
            (("compile", command + check.command),),
            candidate,
            (),
            scope,
            None,
            deadline=deadline,
        )
        info["build_ended"] = time.time()
        result.update(executor=info, scope=scope)
        lines = result["output"].splitlines()
        if not result["exit"] and lines.count("KL_COMPILER_READY") != 1:
            raise ValueError("受控脚本未确认构建完成")
    return result, deadline


async def restore_build(executor, info, volumes):
    if isinstance(volumes, ImageInputs) and volumes.build:
        artifact = volumes.build
        receipt = await checked(
            executor, pods.target(info), restore_command(artifact, "review"), seconds=180
        )
        info["baseline_build"] = dict(reference=artifact.reference, **json.loads(receipt))


async def run_live_checks(
    executor, info, check, candidate, ordinary, team, report_dir, *, deadline=None
):
    """Keep each attempt's live verdict out of the reusable test receipt."""
    steps = tuple(check.live_checks.items())
    start = time.monotonic()
    fresh = await run_checks(
        executor,
        pods.target(info),
        check,
        steps,
        candidate,
        (),
        ordinary["scope"],
        None,
        deadline=deadline,
    )
    fresh.update(seconds=round(time.monotonic() - start, 3), pod=info["pod"], uid=info["uid"])
    if "container" in info:
        fresh.update({key: info[key] for key in ("execution", "container", "container_id")})
    data = json.dumps(fresh, ensure_ascii=False).encode()
    if report_dir:
        report_dir.mkdir(parents=True, exist_ok=True)
        (report_dir / "live-results.json").write_bytes(data)
    if team:
        path = team.root / "live-results.json"
        path.write_bytes(data)
        path.chmod(0o444)
        team.hashes["/tests/live-results.json"] = hashlib.sha256(data).hexdigest()
    names = ", ".join(stage["name"] for stage in fresh["stages"])
    prior = "" if ordinary.get("reused_check") else ordinary["output"] + "\n"
    output = f"{prior}[实时测试 · {names}]\n{fresh.pop('output')}"
    return dict(
        ordinary,
        live_checks=fresh,
        exit=fresh["exit"],
        timeout=fresh.get("timeout", False),
        output=output[-sandbox.MAX_OUTPUT :],
    )


def materials(root, project, projection, check, changes, patch, baseline, attachments, manifest=None):
    files = {
        "changes.json": json.dumps(changes or {}).encode(),
        "change.patch": patch,
        "mounts.json": json.dumps(project.mount_manifest()).encode(),
    }
    if manifest:
        files["samples.json"] = samples.encode(manifest)
    if projection and (shared := projection.shared_manifest()):
        files["shared.json"] = json.dumps(shared).encode()
    if check and check.verifier:
        files["verify.py"] = check.verifier.read_bytes()
    if check and check.test_timings:
        files["costs.json"] = projection.test_costs(check)
    hashes = projection.pinned_paths() if projection else {}
    for name, data in files.items():
        (root / name).write_bytes(data)
        (root / name).chmod(0o444)
        hashes["/tests/" + name] = hashlib.sha256(data).hexdigest()
    if attachments:
        (root / "prior").mkdir()
        # Preserve the verifier's read-only paths. Transfer the private copies
        # in a single read, independent of the number of historical probes.
        archive = root / "prior.zip"
        with zipfile.ZipFile(archive, "x") as bundle:
            for name, data in sorted(attachments.items()):
                if not name or Path(name).name != name or name in (".", "..") or "\0" in name:
                    raise ValueError("非法的验收附件")
                (root / "prior" / name).write_bytes(data)
                hashes["/tests/prior/" + name] = hashlib.sha256(data).hexdigest()
                # Use the ZIP epoch so the same verified inputs have the same
                # archive digest even when the two checks run minutes apart.
                bundle.writestr(zipfile.ZipInfo(name), data)
        hashes["/tests/prior.zip"] = hashlib.sha256(archive.read_bytes()).hexdigest()
    if baseline:
        (root / "base").mkdir()
        src = projection.root / baseline["path"]
        os.link(src, root / "base" / src.name)
        hashes["/tests/base/" + src.name] = baseline["sha256"]
    return hashes


def stage(
    projection, volumes, check, changes, patch, baseline, attachments, manifest=None, *, task=None
):
    if task:
        root = task.root
        task_review.clear(root)
    else:
        root = projection.root / ("tests-" + uuid4().hex)
        root.mkdir()
    hashes = materials(
        root, projection.project, projection, check, changes, patch, baseline, attachments, manifest
    )
    entries = [(f"inputs/{projection.root.name}/{root.name}", "/tests")]
    if not projection.git_cache:
        entries.append((f"inputs/{projection.root.name}/baseline", "/base"))
    extra = [dict(v, name="review-" + v["name"]) for v in projection._volumes(entries)]
    if isinstance(volumes, ImageInputs):
        volumes = replace(volumes, shared=[*volumes.shared, *extra])
    else:
        volumes = [*volumes, *extra]
    return root, volumes, hashes


@asynccontextmanager
async def temporary_inputs(
    executor, project, source, base, volumes, changes, patch, attachments, manifest=None
):
    """Plain Git without a staging share. Mount only the snapshot made by the finished Job."""
    with tempfile.TemporaryDirectory(dir=source.parent) as temp:
        folder = Path(temp)
        root = folder / "tests"
        root.mkdir()
        hashes = materials(root, project, None, None, changes, patch, None, attachments, manifest)
        bundle = folder / "snapshot.tar.gz"
        entries = [("work", source), ("tests", root)]
        if source != base:
            entries.append(("base", base))
        digest = await asyncio.to_thread(
            local_inputs.archive, bundle, entries, omit={"work/.git", "base/.git"}
        )
        async with local_inputs.stage(executor, None, bundle, digest, ()) as (claim, _):
            inputs = [
                dict(
                    name="review-" + key,
                    pvc=dict(claimName=claim, createIfNotExists=False),
                    subPath=f"{digest}/{key}",
                    mountPath="/" + key,
                    readOnly=True,
                )
                for key, _ in entries
            ]
            if source == base:
                inputs.append(dict(inputs[0], name="review-base", mountPath="/base"))
            yield root, [*inputs, *volumes], hashes


def exec_args(executor, pod, command):
    name, container = (pod.pod, pod.container) if isinstance(pod, pods.Target) else (pod, "sandbox")
    return pods.kubectl(
        executor, "exec", name, "-c", container, "--", "bash", "-ec", "cd /work\n" + command
    )


async def execute(executor, pod, command, seconds=60, *, binary_limit=0, log_limit=0):
    proc = await asyncio.create_subprocess_exec(
        *exec_args(executor, pod, command),
        start_new_session=True,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env={"PATH": os.environ["PATH"], "HOME": os.environ["HOME"]},
    )
    try:
        async with asyncio.timeout(seconds):
            if binary_limit:
                data, error = await proc.communicate()
                if (
                    proc.returncode
                    and f"command terminated with exit code {proc.returncode}".encode() not in error
                ):
                    raise transfer.Interrupted(f"Pod 产物读取连接中断 {error[-300:]!r}")
                if proc.returncode or len(data) > binary_limit:
                    raise RuntimeError(f"Pod 产物读取失败或超限 {error[-300:]!r}")
                return data
            if log_limit:
                (out, out_size), (error, err_size) = await asyncio.gather(
                    sandbox.capture_log(proc.stdout, log_limit),
                    sandbox.capture_log(proc.stderr, log_limit),
                )
            else:
                out, error = await asyncio.gather(
                    sandbox.capture(proc.stdout), sandbox.capture(proc.stderr)
                )
            code = await proc.wait()
            if code and f"command terminated with exit code {code}" not in error:
                raise transfer.Interrupted(f"Pod 执行连接中断 {error[-400:]}")
            if log_limit:
                return dict(
                    exit=code,
                    output=out + ("\n[stderr]\n" + error if error else ""),
                    timeout=False,
                    truncated=out_size > log_limit or err_size > log_limit,
                    stdout_bytes=out_size,
                    stderr_bytes=err_size,
                )
            return dict(exit=code, output=(out + error)[-sandbox.MAX_OUTPUT :], timeout=False)
    finally:
        await sandbox.terminate(proc)


async def checked(executor, pod, command, *, seconds=60):
    result = await execute(executor, pod, command, seconds)
    if result["exit"]:
        raise RuntimeError("验收 Pod 校验失败 " + result["output"][-500:])
    return result["output"]


async def read(executor, pod, path, limit):
    file = shlex.quote(path)
    return await execute(
        executor,
        pod,
        f"test -f {file} && test ! -L {file} || exit 1\nhead -c {limit + 1} -- {file}",
        120,
        binary_limit=limit,
    )


async def archive_timings(box, executor, folder, destination, result, passed=None, offers=None):
    # The Pod disappears on stack exit. Keep completed reports even on cancellation.
    interrupted = "exit" not in result or result.get("timeout")
    logs = " -o -name 'ctest-*.log'" if interrupted else ""
    reused = " -o -name 'reused-tests.json'" if result.get("reuse_count") else ""
    if interrupted:
        result["timing_error"] = "受控测试中断，仅显示已写出的记录。日志计时不作为验收依据。"
    try:
        async with asyncio.timeout(4 if interrupted else 25):
            manifest = await transfer.retry_read(
                result,
                "reports",
                checked,
                executor,
                pods.target(box.info),
                rf"find /out -maxdepth 1 -type f -links 1 \( -name 'ctest-*.xml' -o -name 'catch-*.xml' -o -name 'comparison-*.xml'{logs}{reused} \) "
                f"-size -{timings.LIMIT + 1}c -exec sha256sum -- {{}} +",
            )
            await timings.collect(
                box.files, manifest, destination, folder, result, passed=passed, offers=offers
            )
    except Exception as exc:
        result["timing_error"] = (result.get("timing_error", "") + (str(exc) or type(exc).__name__))[
            :300
        ]
    # A required report is part of a successful check, regardless of Pod layout,
    # review phases or cache use. Preserve the native failure or cancellation.
    if result.get("timing_error") and result.get("exit") == 0:
        result.update(exit=125, error="受控测试的用例证据不完整 " + result["timing_error"])
    if "exit" not in result:
        with suppress(OSError):
            destination.mkdir(parents=True, exist_ok=True)
            (destination / "partial.json").write_text(json.dumps(result, ensure_ascii=False))


async def export_library(box, executor, path, target):
    source = shlex.quote("/out/" + path)
    digest = (
        await transfer.retry_read(
            box.info,
            "sha256:" + path,
            checked,
            executor,
            pods.target(box.info),
            f"test -f {source} && test ! -L {source} || exit 1\nsha256sum < {source}",
        )
    ).split()[0]
    limit = 160 * 1024**2
    try:
        data = await transfer.verified(box.files, "/out/" + path, digest, limit, box.info)
    except ValueError as exc:
        raise RuntimeError("验收库传输校验失败") from exc
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    target.chmod(0o444)
    return dict(sha256=digest, size=len(data))


class ReviewTeam:
    """A read-only snapshot for one submission. No agent runs in the builder."""

    flow = None
    task = None

    def prepare(self, settings, check, volumes, root, revision, baseline, hashes):
        self.revision, self.baseline = revision, baseline
        self.hashes = hashes.copy()
        self.settings, self.check = settings, check
        self.root = root
        self.volumes = replace(volumes, build=None) if isinstance(volumes, ImageInputs) else volumes

    def stage_result(self, settings, check, volumes, root, result, data, *, hashes=None):
        info = result["executor"]
        self.prepare(
            settings,
            check,
            volumes,
            root,
            info["revision"],
            info["baseline"],
            hashes if hashes is not None else info["input_sha256"],
        )
        # The ordinary receipt describes the original job. Reviewers always
        # receive today's samples and attachments, including on a cache hit.
        if hashes is not None and hashes != info["input_sha256"]:
            result["review_inputs_changed"] = True
        if artifact := result.get("artifact"):
            self.hashes["/tests/artifacts/" + artifact["path"]] = artifact["sha256"]
        (root / "results.json").write_bytes(data)
        (root / "results.json").chmod(0o444)
        self.hashes["/tests/results.json"] = result["results_sha256"]

    async def publish(self, settings, check, box, volumes, root, result, *, report_dir=None):
        if (path := check.baseline_library) and not result.get("artifact"):
            library = await export_library(box, settings.executor, path, root / "artifacts" / path)
            result["artifact"] = dict(path=path, **library)
        for source in result.get("reused_suites", {}).values():
            if source["library_sha256"] != result["artifact"]["sha256"]:
                raise ValueError("复用测试的候选库与本次构建不一致")
        data = json.dumps(result, ensure_ascii=False).encode()
        result["results_sha256"] = hashlib.sha256(data).hexdigest()
        if report_dir:
            # Keep the exact bytes read by the peers. The command log later adds Pod release metadata.
            report_dir.mkdir(parents=True, exist_ok=True)
            (report_dir / "results.json").write_bytes(data)
        self.stage_result(settings, check, volumes, root, result, data)

    def add_coverage(self, coverage, directory):
        """Extra evidence for the independent full reviewer, never a compiler or check input."""
        source = coverage.get("reused_check", coverage)
        prior = directory / source["review"] / f"cmd-{source['command']}-tests"

        def stage(name, data, expected=None):
            digest = hashlib.sha256(data).hexdigest()
            if expected is not None and digest != expected:
                raise ValueError(f"单项受控回执摘要不符 {name}")
            path = self.root / name
            path.write_bytes(data)
            path.chmod(0o444)
            self.hashes["/tests/" + name] = digest

        coverage = coverage.copy()
        digest = coverage.pop("results_sha256")
        stage("targeted-results.json", (prior / "results.json").read_bytes(), digest)
        coverage["receipts"] = {
            "targeted": dict(path="/tests/targeted-results.json", sha256=digest),
            "full": dict(path="/tests/results.json", sha256=self.hashes["/tests/results.json"]),
        }
        for name in {pair["report"] for pair in coverage["comparisons"]}:
            match = re.fullmatch(r"comparison-([0-9a-f]{64})\.xml", name)
            if not match:
                raise ValueError("无效的受控对照报告名")
            stage(name, (prior / name).read_bytes(), match[1])
        stage("coverage.json", json.dumps(coverage, ensure_ascii=False).encode())

    @asynccontextmanager
    async def member(self, ttl, on_start, *, live_only=False):
        role = "tests" if live_only else "reviewer"
        async with review_box(self.settings, ttl, self.volumes, self.task, role) as box:
            info = box.info
            info.update(created=round(time.time(), 3), revision=self.revision, baseline=self.baseline)
            if on_start:
                on_start(info)
            # Only the live command can opt out. Reviewers always get both
            # verified private copies, including after a live-only retry.
            hashes = self.hashes.copy()
            if live_only:
                for name, prefix in (("baseline", "/tests/base/"), ("candidate", "/tests/artifacts/")):
                    if name not in self.check.live_libraries:
                        hashes = {k: v for k, v in hashes.items() if not k.startswith(prefix)}
            await prepare_inputs(self.settings.executor, info, self.volumes, self.check, hashes)
            yield info


async def prepare_inputs(executor, info, volumes, check, hashes):
    # The normal command check has a 60s deadline. This step also transfers
    # binaries, so use the artifact-read deadline.
    try:
        inputs = hashes.copy()
        if digest := info.get("passed_tests_sha256"):
            # This is evidence from a previous command, not a new source input.
            inputs["/tests/passed-tests.json"] = digest
        if digest := info.get("suite_offers_sha256"):
            inputs["/tests/suite-offers.json"] = digest
        await checked(executor, pods.target(info), validate(info, volumes, check, inputs), seconds=120)
    except TimeoutError as exc:
        raise RuntimeError("验收 Pod 读取并校验只读输入超时") from exc
    info.update(readonly=True, input_sha256=hashes, validated=round(time.time(), 3))


def validate(info, volumes, check, hashes):
    mounts = [*volumes.shared, *volumes.mounts] if isinstance(volumes, ImageInputs) else volumes
    paths = [v["mountPath"] for v in mounts]
    role = info.get("workspace", {}).get("kind")
    if role == "tests":
        paths.append("/kl-build")
    markers = {}
    if isinstance(volumes, ImageInputs) and volumes.revision:
        markers = {"/kl-revision": volumes.revision, "/kl-base": volumes.baseline}
    # Keep hundreds of path/digest pairs out of kubectl's command line.
    prior = {}
    if "/tests/prior.zip" in hashes:
        hashes = hashes.copy()
        for path in list(hashes):
            if path.startswith("/tests/prior/"):
                prior[Path(path).name] = hashes.pop(path)
    expected = hashlib.sha256(json.dumps(prior, sort_keys=True).encode()).hexdigest()
    return f"""python3 -I - <<'PY'
import hashlib, io, json, os, shutil, socket, sys, zipfile
from pathlib import Path
if socket.gethostname() != {info["pod"]!r} or os.getuid() != {check.run_uid if check else 1000}:
    sys.exit('Unexpected Pod or user')
for path in ('/var/run/secrets/kubernetes.io/serviceaccount/token', str(Path.home()/'.codex/auth.json')):
    if os.path.lexists(path):
        sys.exit('Unexpected credentials')
for path in {paths!r}:
    if not os.statvfs(path).f_flag & os.ST_RDONLY:
        sys.exit('Writable input ' + path)
for path, sha in {markers!r}.items():
    if Path(path).read_text().strip() != sha:
        sys.exit('Revision mismatch')
# The builder never imports private probes or libraries into its persistent output.
materialize = {role != "build"!r}
actual = {{}}
for path, digest in {hashes!r}.items():
    source = Path(path)
    # Read each shared file once. Hash the private bytes the agent will use.
    for prefix, output in (('/tests/base', '/out/base'), ('/tests/artifacts', '/out'), ('/tests/prior', '/out')):
        if materialize and source.is_relative_to(prefix):
            target = Path(output) / source.relative_to(prefix)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
            source = target
            break
    data = source.read_bytes()
    if hashlib.sha256(data).hexdigest() != digest:
        sys.exit('Input mismatch ' + path)
    if path == '/tests/prior.zip':
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            for name in archive.namelist():
                if not name or Path(name).name != name or name in ('.', '..') or name in actual:
                    sys.exit('Invalid attachment name')
                blob = archive.read(name)
                if materialize:
                    target = Path('/out') / name
                    target.write_bytes(blob)
                    blob = target.read_bytes()
                actual[name] = hashlib.sha256(blob).hexdigest()
    del data
if hashlib.sha256(json.dumps(actual, sort_keys=True).encode()).hexdigest() != {expected!r}:
    sys.exit('Attachment mismatch')
PY
test -w /out
"""


async def run(
    settings,
    check,
    projection,
    volumes,
    candidate="base",
    *,
    live=None,
    ttl=None,
    changes=None,
    patch=b"",
    baseline=None,
    attachments=None,
    manifest=None,
    build_lane=None,
    report_dir=None,
    origin=None,
    on_start=None,
    revision=None,
    team=None,
    integrated=False,
    snapshot=None,
    workspaces=None,
    task=None,
    steps=(),
    suite_lanes=(),
    control_cases=(),
):
    """A team retains the staged inputs only. A solo reviewer keeps the checked Pod."""
    if team is not None and live is None:
        raise ValueError("独立验收 Pod 需要保留只读输入")
    settings = settings.model_copy(deep=True)
    executor = settings.executor
    if check:
        executor.image, executor.cpu, executor.memory_mb = check.image, check.cpu, check.memory_mb
    elif live is None or team or not revision:
        raise ValueError("自主验收需要独立的候选 Pod")
    if team:
        team.task = task
        if task:
            task_review.withdraw(task)

    def finish(result):
        if task and team:
            task_review.publish(task, result)
        return result

    async with AsyncExitStack() as producers, AsyncExitStack() as stack:
        owner = live if team is not None else stack
        if projection:
            root, volumes, hashes = stage(
                projection, volumes, check, changes, patch, baseline, attachments, manifest, task=task
            )
            if not task:
                owner.callback(shutil.rmtree, root, ignore_errors=True)
            base_sha = projection.revisions["baseline"]
        else:
            project, source, base = snapshot
            base_sha = repo.revision(base)
            if repo.revision(source) != revision:
                raise ValueError("验收源码版本不符")
            await asyncio.to_thread(repo.verify_inputs, source, {})
            root, volumes, hashes = await owner.enter_async_context(
                temporary_inputs(
                    executor, project, source, base, volumes, changes, patch, attachments, manifest
                )
            )
        revision = revision or base_sha
        if getattr(volumes, "revision", "") and volumes.revision != revision:
            raise RuntimeError("验收源码版本不符")
        if control_cases:
            if revision != base_sha or live or team or not check.compare_failures:
                raise ValueError("失败对照只能使用独立基线")
            manifest_path = root / "control.json"
            data = json.dumps(control_cases).encode()
            manifest_path.write_bytes(data)
            manifest_path.chmod(0o444)
            hashes["/tests/control.json"] = hashlib.sha256(data).hexdigest()
            steps = (("control", "export KL_TEST_PHASE=control\n" + check.command),)
        workspace = compiled = deadline = None
        passed = None
        offers = None
        options = {}
        identity = None
        scope = "full" if integrated or revision == base_sha else "targeted"
        if (
            team is not None
            and revision != base_sha
            and isinstance(volumes, ImageInputs)
            and check_cache.immutable_images(check, volumes)
        ):
            if check.reuse_test_results and check.test_timings and origin and report_dir:
                identity = check_cache.key(revision, scope, suite_lanes)
                cache = projection.results
                await producers.enter_async_context(cache.producer(identity))
                cached = await asyncio.to_thread(cache.restore, identity, root)
                if cached:
                    data, result = cached
                    team.stage_result(settings, check, volumes, root, result, data, hashes=hashes)
                    await producers.aclose()
                    if team.flow:
                        await team.flow.start(live, team)
                        team.flow.library(team.root, result["artifact"])
                    if not check.live_checks:
                        return finish(result)
                    # Only live tests need a Pod. The ordinary result and exported
                    # library are already staged in this submission's private root.
                    if team.flow:
                        team.flow.permit()
                    async with team.member(ttl, on_start, live_only=True) as info:
                        if team.flow:
                            team.flow.permit()
                        current = await run_live_checks(
                            executor, info, check, candidate, result, team, report_dir
                        )
                    return finish(current)
            if check.build_workspace and workspaces and origin:
                added = await asyncio.to_thread(
                    review_compiler.eligible, projection, check, volumes, origin["review"]
                )
                if added is not None:
                    workspace = await stack.enter_async_context(
                        task_review.build(task, added)
                        if task
                        else workspaces.lease(
                            "build", build_lane or candidate, restore=True, added=added
                        )
                    )
            if workspace:
                if team.flow:
                    team.prepare(settings, check, volumes, root, revision, base_sha, hashes)
                    await team.flow.start(live, team)
                compiled, deadline = await build_only(
                    settings,
                    check,
                    volumes,
                    workspace,
                    additions=added,
                    ttl=ttl,
                    hashes=hashes,
                    on_start=on_start,
                    candidate=candidate,
                    scope=scope,
                    task=task,
                )
                if compiled["exit"]:
                    return finish(compiled)
                builder = compiled["executor"]
                if not task:
                    await workspaces.wait_release(builder["pod"])
                builder["released"] = time.time()
                previous = workspace.prior and workspace.prior["build"]
                if (
                    previous
                    and previous["revision"] == revision
                    and "KL_BUILD_UNCHANGED" in compiled["output"].splitlines()
                ):
                    build = previous
                    if identity and scope == "full":
                        passed = await asyncio.to_thread(cache.passed, revision, suite_lanes, build)
                        if passed:
                            passed_digest = passed.stage(root)
                else:
                    build = dict(claim=workspace.claim, revision=revision, generation=uuid4().hex)
                options["workspace"] = Mount(workspace.claim, "tests")
            if identity and check.reuse_native_suites and not passed:
                offers = cache.suites(suite_lanes)
                offered_digest = offers.stage(root)
        if isinstance(volumes, ImageInputs) and (not check or workspace):
            volumes = replace(volumes, build=None)
        if team and team.flow:
            team.flow.permit()
        try:
            role = "reviewer" if task and not check.parallel_review else "tests"
            box = await stack.enter_async_context(
                review_box(settings, ttl, volumes, task, role, **options)
            )
            info = box.info
            pod = pods.target(info)
            info.update(created=round(time.time(), 3), revision=revision)
            if workspace:
                info["builder"] = builder
            if passed:
                info["passed_tests_sha256"] = passed_digest
            if offers:
                info["suite_offers_sha256"] = offered_digest
            if on_start:
                on_start(info)
            await prepare_inputs(executor, info, volumes, check, hashes)
            info.update(baseline=base_sha)
            await restore_build(executor, info, volumes)
        except Exception as exc:
            raise EnvironmentStartError(str(exc)) from exc
        if not check:
            await live.enter_async_context(stack.pop_all())
            return {"executor": info}
        info["test_started"] = round(time.time(), 3)
        deadline = deadline or time.monotonic() + check.seconds
        result = {}
        try:
            flow = team.flow if team else None
            if flow:
                if not workspace:
                    team.prepare(settings, check, volumes, root, revision, base_sha, hashes)
                    await flow.start(live, team)
                result = await flow.controlled(
                    team, box, steps, candidate, suite_lanes, workspace, deadline, report_dir
                )
            else:
                result = await run_checks(
                    executor,
                    pod,
                    check,
                    steps,
                    candidate,
                    suite_lanes,
                    scope,
                    workspace,
                    deadline=deadline,
                )
            if workspace:
                result["build_workspace"] = build
                result["output"] = (compiled["output"] + "\n" + result["output"])[-sandbox.MAX_OUTPUT :]
                workspace.result = dict(
                    pod=info["pod"], node=info["node"], build=build, added=list(added.paths)
                )
        finally:
            info["test_ended"] = round(time.time(), 3)
            if check.test_timings and report_dir:
                await archive_timings(
                    box,
                    executor,
                    timings.scope(projection, check) if scope == "full" and not control_cases else None,
                    report_dir,
                    result,
                    passed,
                    offers,
                )
        result["executor"] = info
        result["scope"] = scope
        if control_cases:
            return result
        if result["exit"] == 0 and revision == base_sha and live is None and check.baseline_library:
            path = check.baseline_library
            target = projection.root / ("lib-" + uuid4().hex) / Path(path).name
            result["library"] = dict(
                path=str(target.relative_to(projection.root)),
                **await export_library(box, executor, path, target),
            )
        if live is not None and result["exit"] == 0:
            if team is not None:
                if identity:
                    result["check_key"] = identity
                await team.publish(settings, check, box, volumes, root, result, report_dir=report_dir)
            # Freeze the ordinary evidence before a live failure can affect the answer.
            current = result
            if check.live_checks:
                if team and team.flow:
                    team.flow.permit()
                current = await run_live_checks(
                    executor, info, check, candidate, result, team, report_dir, deadline=deadline
                )
            if team is not None:
                # A failed Pod teardown must not publish a cache entry. Release
                # the builder and its write lease before another reader can hit.
                if identity:
                    await stack.aclose()
                    await asyncio.to_thread(cache.remember, identity, origin, report_dir, root, result)
            else:
                await live.enter_async_context(stack.pop_all())
            return finish(current)
        return finish(result)


async def compare_baseline(
    settings,
    check,
    projection,
    result,
    cases,
    directory,
    origin,
    *,
    ttl=None,
    on_start=None,
    stopped=None,
    task=None,
):
    """Use only the original source, verifier and native case names."""
    base = projection.revisions["baseline"]
    try:
        volumes = await asyncio.to_thread(projection.verification, projection.base, "baseline")
        context = (
            nullcontext(task.frozen)
            if task
            else local_inputs.localize(settings.executor, projection, volumes)
        )
        async with context as frozen:

            async def execute_control():
                if stopped and stopped():
                    raise RuntimeError("正在排空，跳过基线对照")
                # An intact cached control needs no change to the candidate checkout.
                inputs = await task_review.select(task, "baseline", base) if task else frozen
                return await run(
                    settings,
                    check,
                    projection,
                    inputs,
                    revision=base,
                    ttl=ttl,
                    report_dir=directory,
                    on_start=on_start,
                    control_cases=cases,
                    **({"task": task} if task else {}),
                )

            await failure_control.compare(
                projection,
                check,
                frozen,
                result,
                cases,
                origin,
                directory,
                execute_control,
            )
    except Exception as exc:
        # A diagnostic error must not replace the failed candidate receipt.
        control = result.setdefault("failure_control", dict(revision=base))
        control["error"] = (str(exc) or type(exc).__name__)[:300]


@asynccontextmanager
async def reviewer(executor, pod):
    token = secrets.token_hex(32)
    process = await asyncio.create_subprocess_exec(
        *exec_args(executor, pod, pods.executor_command(token)),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
        start_new_session=True,
        env={"PATH": os.environ["PATH"], "HOME": os.environ["HOME"]},
    )
    try:
        await checked(executor, pod, pods.WAIT_EXECUTOR)
        async with pods.tunnel(executor, pod) as (url, forward):
            yield url, forward, token
    finally:
        await sandbox.terminate(process)


async def collect(executor, pod, output, reproduction=""):
    """Only return small text counterexamples, never build trees or binaries."""
    names = await checked(
        executor,
        pod,
        f"find /out -maxdepth 1 -type f -links 1 -size -{feedback.PROBE_BYTES + 1}c -printf '%f\\n'",
    )
    remaining = feedback.PROBE_BYTES
    count = 0
    for group in feedback.probe_groups(names.splitlines(), reproduction):
        if count + len(group) > feedback.MAX_PROBES:
            continue
        pending = {}
        budget = remaining
        for name in group:
            data = await read(executor, pod, "/out/" + name, feedback.PROBE_BYTES)
            if not data or b"\0" in data or len(data) > budget:
                break
            try:
                data.decode()
            except UnicodeDecodeError:
                break
            pending[name] = data
            budget -= len(data)
        else:
            output.mkdir(exist_ok=True)
            for name, data in pending.items():
                (output / name).write_bytes(data)
            remaining = budget
            count += len(group)
        if count == feedback.MAX_PROBES or not remaining:
            break
