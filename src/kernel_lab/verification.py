"""Run trusted checks once and give independent reviewers the same frozen inputs."""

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
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

from . import ccache, feedback, local_inputs, pods, repo, samples, sandbox, timings
from .baseline import restore_command
from .oci import ImageInputs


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
    executor, pod, check, steps, candidate, suite_lanes, scope, workspace, *, build_key=None
):
    """One isolated Bash per check in the same prepared Pod, with one shared deadline."""
    steps = steps or (("main", check.command),)
    receipts = []
    output = []
    snapshot = {}
    export = ""
    if workspace:
        digest = workspace.prior["sha256"] if workspace.prior else ""
        export = f"export KL_BUILD_CACHE=/kl-build KL_BUILD_RESTORE={shlex.quote(digest)}\n"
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
            receipts.append(
                dict(
                    name=name,
                    lane=lane,
                    command_sha256=hashlib.sha256(command.encode()).hexdigest(),
                    exit=result["exit"],
                )
            )
            if len(steps) > 1:
                output.append(f"\n[{name} · {lane}]\n")
            output.append(result["output"])
            if result["exit"] != 0 or result.get("timeout"):
                return dict(result, output="".join(output)[-sandbox.MAX_OUTPUT :], stages=receipts)
            if name == "main" and workspace:
                # Later suites may fill the log buffer. Only the builder emits this receipt.
                snapshot["build_snapshot"] = snapshot_receipt(workspace, build_key, result["output"])
    return dict(result, output="".join(output)[-sandbox.MAX_OUTPUT :], stages=receipts, **snapshot)


def build_key(check, volumes, hashes, base_sha, revision):
    # A verifier opting in must build the same targets in both scopes. Test
    # ordering and reviewer attachments are not compiler inputs.
    inputs = {
        k: v
        for k, v in hashes.items()
        if k not in ("/tests/costs.json", "/tests/prior.zip") and not k.startswith("/tests/prior/")
    }
    spec = [
        base_sha,
        revision,
        volumes.reference,
        volumes.layout_id,
        volumes.build.reference if volumes.build else None,
        check.model_dump(mode="json"),
        inputs,
    ]
    return hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()


def snapshot_receipt(workspace, key, output):
    marker = "RESTORED" if workspace.prior else "SAVED"
    matches = re.findall(rf"^KL_BUILD_{marker} ([0-9a-f]{{64}})$", output, re.MULTILINE)
    if len(matches) != 1 or (workspace.prior and matches[0] != workspace.prior["sha256"]):
        raise RuntimeError("受控构建快照回执缺失或摘要不一致")
    return dict(key=key, mode=marker.lower(), sha256=matches[0])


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
        files["costs.json"] = json.dumps(timings.history(timings.scope(projection, check))).encode()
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


def stage(projection, volumes, check, changes, patch, baseline, attachments, manifest=None):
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
    # This is always the verified non-root sandbox container. No local shell.
    return pods.kubectl(
        executor, "exec", pod, "-c", "sandbox", "--", "bash", "-ec", "cd /work\n" + command
    )


async def execute(executor, pod, command, seconds=60, *, binary_limit=0):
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
                if proc.returncode or len(data) > binary_limit:
                    raise RuntimeError(f"Pod 产物读取失败或超限 {error[-300:]!r}")
                return data
            out, error = await asyncio.gather(sandbox.capture(proc.stdout), sandbox.capture(proc.stderr))
            code = await proc.wait()
            if code and f"command terminated with exit code {code}" not in error:
                raise RuntimeError(f"Pod 执行连接中断 {error[-400:]}")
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


async def archive_timings(box, executor, folder, destination, result):
    # The Pod disappears on stack exit. Keep completed reports even on cancellation.
    interrupted = "exit" not in result or result.get("timeout")
    logs = " -o -name 'ctest-*.log'" if interrupted else ""
    if interrupted:
        result["timing_error"] = "受控测试中断，仅显示已写出的记录。日志计时不作为验收依据。"
    try:
        async with asyncio.timeout(4 if interrupted else 25):
            manifest = await checked(
                executor,
                box.info["pod"],
                rf"find /out -maxdepth 1 -type f -links 1 \( -name 'ctest-*.xml' -o -name 'catch-*.xml' -o -name 'comparison-*.xml'{logs} \) "
                f"-size -{timings.LIMIT + 1}c -exec sha256sum -- {{}} +",
            )
            await timings.collect(box.files, manifest, destination, folder, result)
    except Exception as exc:
        result["timing_error"] = (result.get("timing_error", "") + (str(exc) or type(exc).__name__))[
            :300
        ]
    if "exit" not in result:
        with suppress(OSError):
            destination.mkdir(parents=True, exist_ok=True)
            (destination / "partial.json").write_text(json.dumps(result, ensure_ascii=False))


async def export_library(box, executor, path, target):
    source = shlex.quote("/out/" + path)
    digest = (
        await checked(
            executor,
            box.info["pod"],
            f"test -f {source} && test ! -L {source} || exit 1\nsha256sum < {source}",
        )
    ).split()[0]
    limit = 160 * 1024**2
    data = await box.files.read_bytes("/out/" + path, range_header=f"bytes=0-{limit}")
    if not 0 < len(data) <= limit or hashlib.sha256(data).hexdigest() != digest:
        raise RuntimeError("验收库传输校验失败")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    target.chmod(0o444)
    return dict(sha256=digest, size=len(data))


class ReviewTeam:
    """A read-only snapshot for one submission. No agent runs in the builder."""

    async def publish(self, settings, check, box, volumes, root, result, *, report_dir=None):
        self.settings, self.check = settings, check
        self.root = root
        self.volumes = replace(volumes, build=None) if isinstance(volumes, ImageInputs) else volumes
        info = result["executor"]
        self.revision, self.baseline = info["revision"], info["baseline"]
        self.hashes = info["input_sha256"].copy()
        if path := check.baseline_library:
            library = await export_library(box, settings.executor, path, root / "artifacts" / path)
            result["artifact"] = dict(path=path, **library)
            prior = info.get("workspace", {}).get("previous")
            if prior and prior["artifact"] != library["sha256"]:
                raise RuntimeError("整体验收的候选库与原始受控构建不一致")
            self.hashes["/tests/artifacts/" + path] = library["sha256"]
        data = json.dumps(result, ensure_ascii=False).encode()
        if report_dir:
            # Keep the exact bytes read by the peers. The command log later adds Pod release metadata.
            report_dir.mkdir(parents=True, exist_ok=True)
            (report_dir / "results.json").write_bytes(data)
        (root / "results.json").write_bytes(data)
        (root / "results.json").chmod(0o444)
        self.hashes["/tests/results.json"] = result["results_sha256"] = hashlib.sha256(data).hexdigest()

    def add_coverage(self, coverage, directory):
        """Extra evidence for the independent full reviewer, never a compiler or check input."""
        prior = directory / coverage["review"] / f"cmd-{coverage['command']}-tests"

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
    async def member(self, ttl, on_start):
        async with pods.allocate(self.settings, ttl, self.volumes, role="review") as box:
            info = box.info
            info.update(created=round(time.time(), 3), revision=self.revision, baseline=self.baseline)
            on_start(info)
            await prepare_inputs(self.settings.executor, info, self.volumes, self.check, self.hashes)
            yield info


async def prepare_inputs(executor, info, volumes, check, hashes):
    # The normal command check has a 60s deadline. This step also transfers
    # binaries, so use the artifact-read deadline.
    try:
        await checked(executor, info["pod"], validate(info, volumes, check, hashes), seconds=120)
    except TimeoutError as exc:
        raise RuntimeError("验收 Pod 读取并校验只读输入超时") from exc
    info.update(readonly=True, input_sha256=hashes, validated=round(time.time(), 3))


def validate(info, volumes, check, hashes):
    mounts = [*volumes.shared, *volumes.mounts] if isinstance(volumes, ImageInputs) else volumes
    paths = [v["mountPath"] for v in mounts]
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
actual = {{}}
for path, digest in {hashes!r}.items():
    source = Path(path)
    # Read each shared file once. Hash the private bytes the agent will use.
    for prefix, output in (('/tests/base', '/out/base'), ('/tests/artifacts', '/out'), ('/tests/prior', '/out')):
        if source.is_relative_to(prefix):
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
                target = Path('/out') / name
                target.write_bytes(archive.read(name))
                actual[name] = hashlib.sha256(target.read_bytes()).hexdigest()
    del data
if hashlib.sha256(json.dumps(actual, sort_keys=True).encode()).hexdigest() != {expected!r}:
    sys.exit('Attachment mismatch')
PY
test -w /out
""" + (samples.command() if "/tests/samples.json" in hashes else "")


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
    cache_dir=None,
    report_dir=None,
    on_start=None,
    revision=None,
    team=None,
    integrated=False,
    snapshot=None,
    workspaces=None,
    steps=(),
    suite_lanes=(),
):
    """A team retains the staged inputs only. A solo reviewer keeps the checked Pod."""
    if team is not None and live is None:
        raise ValueError("并行验收需要保留只读输入")
    settings = settings.model_copy(deep=True)
    executor = settings.executor
    if check:
        executor.image, executor.cpu, executor.memory_mb = check.image, check.cpu, check.memory_mb
    elif live is None or team or not revision:
        raise ValueError("自主验收需要独立的候选 Pod")
    async with AsyncExitStack() as stack:
        owner = live if team is not None else stack
        if projection:
            root, volumes, hashes = stage(
                projection, volumes, check, changes, patch, baseline, attachments, manifest
            )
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
        workspace = None
        options = {}
        if (
            team is not None
            and check.build_snapshot
            and workspaces
            and isinstance(volumes, ImageInputs)
            and revision != base_sha
        ):
            key = build_key(check, volumes, hashes, base_sha, revision)
            workspace = await stack.enter_async_context(
                workspaces.lease("build", key, restore=integrated, create=not integrated)
            )
            if workspace:
                options["workspace"] = workspace
        if isinstance(volumes, ImageInputs) and (not check or (workspace and workspace.prior)):
            volumes = replace(volumes, build=None)
        try:
            box = await stack.enter_async_context(
                pods.allocate(settings, ttl, volumes, role="review", **options)
            )
            info = box.info
            pod = info["pod"]
            info.update(created=round(time.time(), 3), revision=revision)
            if on_start:
                on_start(info)
            await prepare_inputs(executor, info, volumes, check, hashes)
            info.update(baseline=base_sha)
            if isinstance(volumes, ImageInputs) and volumes.build:
                artifact = volumes.build
                receipt = await checked(executor, pod, restore_command(artifact, "review"), seconds=180)
                info["baseline_build"] = dict(reference=artifact.reference, **json.loads(receipt))
        except Exception as exc:
            raise EnvironmentStartError(str(exc)) from exc
        if not check:
            await live.enter_async_context(stack.pop_all())
            return {"executor": info}
        info["test_started"] = round(time.time(), 3)
        scope = "full" if integrated or revision == base_sha else "targeted"
        result = {}
        try:
            result = await run_checks(
                executor,
                pod,
                check,
                steps,
                candidate,
                suite_lanes,
                scope,
                workspace,
                build_key=key if workspace else None,
            )
        finally:
            info["test_ended"] = round(time.time(), 3)
            if check.test_timings and report_dir:
                await archive_timings(
                    box,
                    executor,
                    timings.scope(projection, check) if scope == "full" else None,
                    report_dir,
                    result,
                )
        result["executor"] = info
        result["scope"] = scope
        if result["exit"] == 0 and revision == base_sha and live is None and check.baseline_library:
            path = check.baseline_library
            target = projection.root / ("lib-" + uuid4().hex) / Path(path).name
            result["library"] = dict(
                path=str(target.relative_to(projection.root)),
                **await export_library(box, executor, path, target),
            )
        if result["exit"] == 0 and revision == base_sha and live is None and cache_dir:
            try:
                command = (
                    "set -o pipefail\npython3 -I -c "
                    + shlex.quote(
                        ccache.export(
                            projection.project.target(key)
                            if (key := projection.inputs.ccache_seed)
                            and key in projection.project.resources
                            else None
                        )
                    )
                    + f" | head -c {ccache.MAX_ARCHIVE + 1}"
                )
                payload = await execute(executor, pod, command, 120, binary_limit=ccache.MAX_ARCHIVE)
                result["ccache_entries"] = await asyncio.to_thread(ccache.publish, cache_dir, payload)
            except Exception as exc:
                result["ccache_error"] = str(exc)[:300]
        if live is not None and result["exit"] == 0:
            if team is not None:
                await team.publish(settings, check, box, volumes, root, result, report_dir=report_dir)
                if workspace:
                    workspace.result = dict(
                        pod=pod,
                        sha256=result["build_snapshot"]["sha256"],
                        artifact=result.get("artifact", {}).get("sha256"),
                    )
            else:
                await live.enter_async_context(stack.pop_all())
        return result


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
