"""Private OpenSandbox workspaces. The Codex login never crosses this boundary."""

import asyncio
import hashlib
import json
import logging
import os
import re
import shlex
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta

from .baseline import restore_command
from .config import POD_START_SECONDS
from .inputs import VERIFY
from .oci import CHECKOUT, ImageInputs
from .sandbox import terminate

PORT = 4600
MAX_PATCH = 16 * 1024**2
LEASE = timedelta(minutes=30)
RENEW_SECONDS = LEASE.total_seconds() / 3


class Unavailable(ConnectionError):
    """Temporary sandbox transport or readiness failure."""


async def connect(operation, *args, **kwargs):
    from opensandbox.exceptions.sandbox import (
        SandboxConnectionException,
        SandboxReadyTimeoutException,
        SandboxTimeoutException,
        SandboxUnhealthyException,
    )

    try:
        return await operation(*args, **kwargs)
    except (
        SandboxConnectionException,
        SandboxReadyTimeoutException,
        SandboxTimeoutException,
        SandboxUnhealthyException,
    ) as exc:
        raise Unavailable(str(exc)) from exc


class ForwardLost(RuntimeError):
    """An unavailable port forward is distinct from an agent or provider failure."""


async def run(box, command, *, background=False, seconds=60):
    if isinstance(getattr(box, "target", None), Target):
        if background:
            raise ValueError("任务容器由 Kubernetes 管理后台进程")
        return await box.run(command, seconds)
    from opensandbox.models.execd import RunCommandOpts

    res = await box.commands.run(
        command,
        opts=RunCommandOpts(
            working_directory="/work",
            background=background,
            timeout=None if background else timedelta(seconds=seconds),
        ),
    )
    if background and not res.error:
        return
    if res.exit_code != 0 or res.error:
        text = "".join(item.text for item in [*res.logs.stdout, *res.logs.stderr])
        raise RuntimeError(f"Pod 初始化或交付失败 {res.exit_code} {text[-400:]} {str(res.error)[:180]}")
    return "".join(item.text for item in res.logs.stdout).strip()


async def install_attachments(box, files):
    """Check the developer's private copies before handing control to Codex."""
    hashes = {}
    for name, data in files.items():
        await box.files.write_file("/out/" + name, data, mode=600)
        hashes[name] = hashlib.sha256(data).hexdigest()
    manifest = "".join(f"{digest}  {name}\n" for name, digest in hashes.items())
    await box.files.write_file("/out/.attachments.sha256", manifest.encode(), mode=600)
    await run(box, "cd /out && sha256sum --check --status .attachments.sha256 && rm .attachments.sha256")
    return hashes


@dataclass(frozen=True)
class Target:
    pod: str
    container: str


def target(info):
    if info.get("container"):
        return Target(info["pod"], info["container"])
    return info["pod"]


def kubectl(executor, *args):
    return [
        str(executor.kubectl),
        "--kubeconfig",
        str(executor.kubeconfig),
        "--namespace",
        executor.namespace,
        *args,
    ]


def verify_volumes(spec, expected, private=(), *, initialize=False, builder=False):
    # OpenSandbox folds identical PVCs into one Kubernetes volume name.
    claims = {}
    for v in spec.get("volumes", []):
        if "hostPath" in v:
            raise RuntimeError("禁止向Pod 直接挂载宿主目录")
        if pvc := v.get("persistentVolumeClaim"):
            writable = any(
                v["pvc"]["claimName"] == pvc["claimName"] and not v["readOnly"] for v in private
            )
            if not writable and pvc.get("readOnly") is not True:
                raise RuntimeError("PVC 必须是只读的")
            claims[v["name"]] = (pvc["claimName"], bool(pvc.get("readOnly")))
    wanted = [
        ("sandbox", v["pvc"]["claimName"], v.get("subPath", ""), v["mountPath"], v["readOnly"])
        for v in (*expected, *private)
    ]
    if initialize:
        wanted.extend(
            (CHECKOUT, v["pvc"]["claimName"], "", "/kl-private", False)
            for v in private
            if v["mountPath"] == "/work"
        )
    if builder:
        wanted.extend(
            (CHECKOUT, v["pvc"]["claimName"], "", "/kl-private", False)
            for v in private
            if v["mountPath"] == "/out"
        )
    actual = []
    for container in spec["containers"] + spec.get("initContainers", []):
        for mount in container.get("volumeMounts", []):
            if mount["name"] in claims:
                claim, readonly = claims[mount["name"]]
                if readonly != bool(mount.get("readOnly")) or "subPathExpr" in mount:
                    raise RuntimeError("PVC 挂载范围异常")
                actual.append(
                    (container["name"], claim, mount.get("subPath", ""), mount["mountPath"], readonly)
                )
    if sorted(actual) != sorted(wanted) or {v[0] for v in claims.values()} != {v[1] for v in wanted}:
        raise RuntimeError("Pod 的实际挂载与只读清单不一致")


async def identify(executor, sid, volumes=(), private=()):
    # The cluster identity comes from the control plane, never from user code.
    if not re.fullmatch("[a-z0-9-]{1,63}", sid):
        raise RuntimeError("无效 OpenSandbox ID")
    proc = await asyncio.create_subprocess_exec(
        *kubectl(
            executor,
            "get",
            "pods",
            "--request-timeout=10s",
            "-l",
            "opensandbox.io/id=" + sid,
            "-o",
            "json",
        ),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env={"PATH": os.environ["PATH"], "HOME": os.environ["HOME"]},
    )
    raw, _ = await proc.communicate()
    if proc.returncode:
        raise RuntimeError("无法核对 Pod 身份")
    items = json.loads(raw)["items"]
    if len(items) != 1:
        raise RuntimeError("沙箱没有唯一对应的 Pod")
    pod = items[0]
    meta = pod["metadata"]
    spec = pod["spec"]
    if isinstance(volumes, ImageInputs):
        volumes.verify(spec, private)
    else:
        verify_volumes(spec, volumes, private)
    worker = next(c for c in spec["containers"] if c["name"] == "sandbox")
    if (
        spec.get("hostNetwork")
        or spec.get("hostPID")
        or spec.get("hostIPC")
        or spec.get("automountServiceAccountToken") is not False
        or worker.get("securityContext", {}).get("privileged")
        or worker["image"] != executor.image
    ):
        raise RuntimeError("Pod 未满足工作区隔离要求")
    return dict(
        sandbox=sid, pod=meta["name"], uid=meta["uid"], node=spec["nodeName"], image=worker["image"]
    )


@asynccontextmanager
async def tunnel(executor, pod, port=PORT):
    # Both ends bind loopback. No external ingress and no credentials in the WS URL.
    proc = await asyncio.create_subprocess_exec(
        *kubectl(executor, "port-forward", "--address=127.0.0.1", "pod/" + pod, ":" + str(port)),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env={"PATH": os.environ["PATH"], "HOME": os.environ["HOME"]},
        start_new_session=True,
    )
    try:
        try:
            async with asyncio.timeout(15):
                line = await proc.stdout.readline()
        except TimeoutError as exc:
            raise ForwardLost("建立 Pod 本机转发超时") from exc
        match = re.match(rb"Forwarding from 127\.0\.0\.1:(\d+) -> (\d+)", line)
        if not match:
            raise ForwardLost("无法建立 Pod 本机转发")
        if int(match[2]) != port:
            raise RuntimeError("工作区转发端口不匹配")
        yield "ws://127.0.0.1:" + match[1].decode(), proc
    finally:
        await terminate(proc)


async def ready(executor, box):
    """Use the kubelet readiness probe, independent of the ingress HTTP proxy."""
    proc = await asyncio.create_subprocess_exec(
        *kubectl(
            executor,
            "get",
            "pods",
            "--request-timeout=5s",
            "-l",
            "opensandbox.io/id=" + str(box.id),
            "-o",
            'jsonpath={.items[*].status.conditions[?(@.type=="Ready")].status}',
        ),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        out, _ = await proc.communicate()
        return proc.returncode == 0 and out == b"True"
    finally:
        await terminate(proc)


@dataclass
class Workspace:
    info: dict
    commands: object
    files: object


@asynccontextmanager
async def services(executor, box, info):
    """Use OpenSandbox's execd adapters over a Pod-specific K3s port forward."""
    from opensandbox.adapters.factory import AdapterFactory
    from opensandbox.constants import DEFAULT_EXECD_PORT

    async with AsyncExitStack() as stack:
        url, _ = await stack.enter_async_context(tunnel(executor, info["pod"], DEFAULT_EXECD_PORT))
        address = (await connect(box.get_endpoint, DEFAULT_EXECD_PORT)).model_copy(
            update={"endpoint": url.removeprefix("ws://")}
        )
        # Direct mode does not send the lifecycle API key to execd.
        if box.connection_config.use_server_proxy:
            raise RuntimeError("直连执行器不能使用代理密钥")
        factory = AdapterFactory(box.connection_config)
        health = factory.create_health_service(address)
        stack.push_async_callback(health.aclose)
        try:
            async with asyncio.timeout(10):
                if not await connect(health.ping, box.id):
                    raise Unavailable("OpenSandbox 执行器未就绪")
        except TimeoutError as exc:
            raise Unavailable("OpenSandbox 执行器就绪超时") from exc
        commands = factory.create_command_service(address)
        stack.push_async_callback(commands.aclose)
        files = factory.create_filesystem_service(address)
        stack.push_async_callback(files.aclose)
        yield Workspace(info, commands, files)


async def maintain_lease(box):
    # kubectl exec and port-forward do not count as OpenSandbox API traffic.
    delay = RENEW_SECONDS
    while True:
        await asyncio.sleep(delay)
        try:
            async with asyncio.timeout(30):
                await box.renew(LEASE)
            delay = RENEW_SECONDS
        except Exception as exc:
            logging.getLogger(__name__).warning(
                "OpenSandbox renewal failed for %s (%s), retrying", box.id, type(exc).__name__
            )
            delay = 30


@asynccontextmanager
async def allocate(settings, seconds, volumes=(), *, role="developer", workspace=None):
    from opensandbox import Sandbox
    from opensandbox.config import ConnectionConfig
    from opensandbox.models.sandboxes import NetworkPolicy, Volume

    pool = settings.pool
    expected = volumes
    metadata = {"client": "kernel-lab", "role": role}
    if isinstance(volumes, ImageInputs):
        metadata.update(volumes.labels())
        volumes = volumes.shared
    private = workspace.volumes(role) if workspace else []
    renew = seconds is None or seconds + 120 > LEASE.total_seconds()
    box = await connect(
        Sandbox.create,
        settings.executor.image,
        volumes=[Volume(**v) for v in (*private, *volumes)],
        resource={"cpu": str(settings.pod_cpu), "memory": f"{settings.pod_memory_mb}Mi"},
        network_policy=NetworkPolicy(defaultAction="deny", egress=[]),
        timeout=LEASE if renew else timedelta(seconds=seconds + 120),
        ready_timeout=timedelta(seconds=POD_START_SECONDS),
        metadata=metadata,
        health_check=lambda box: ready(settings.executor, box),
        health_check_polling_interval=timedelta(seconds=1),
        connection_config=ConnectionConfig(
            domain=pool.domain,
            api_key=pool.key_file.read_text().strip(),
            protocol="http",
            use_server_proxy=False,
            request_timeout=timedelta(seconds=920 if volumes else POD_START_SECONDS),
            disable_metrics=True,
        ),
    )
    renewal = asyncio.create_task(maintain_lease(box)) if renew else None
    try:
        info = await identify(settings.executor, str(box.id), expected, private)
        if workspace:
            info["workspace"] = dict(
                kind=workspace.kind, claim=workspace.claim, resumed=bool(workspace.prior)
            )
            if workspace.prior:
                info["workspace"]["previous"] = workspace.prior
        async with services(settings.executor, box, info) as session:
            yield session
    finally:
        if renewal:
            renewal.cancel()
            await asyncio.gather(renewal, return_exceptions=True)
        try:
            await box.kill()
        finally:
            await box.close()


async def prepare(
    box,
    identity,
    sha,
    pack,
    token,
    projection=None,
    volumes=(),
    *,
    baseline=None,
    delta=None,
    project=None,
):
    baseline = baseline or sha
    build = volumes.build if isinstance(volumes, ImageInputs) else None
    if isinstance(volumes, ImageInputs):
        if volumes.revision != baseline:
            raise RuntimeError("开发镜像与基线不符")
        if build and build.revision not in (baseline, sha):
            raise RuntimeError("开发构建产物与检出提交不符")
        volumes = [*volumes.shared, *volumes.mounts]
    if not all(re.fullmatch("[a-f0-9]{40,64}", s) for s in (sha, baseline)):
        raise ValueError("需要固定的 Git 提交")
    workspace = identity.get("workspace", {})
    previous = workspace.get("previous")
    draft = previous and previous.get("draft")
    if draft:
        # Across Pod changes only a private PVC released by this task can
        # supply a draft. Also check the original Pod markers and Git tree below.
        restored = (
            workspace.get("kind") == "dev"
            and previous.get("revision") == sha
            and previous.get("claim")
            and previous["claim"] == workspace.get("claim")
        )
        if (
            identity.get("container") != "developer"
            or draft != sha
            or (previous["pod"] != identity["pod"] and not restored)
        ):
            raise RuntimeError("未提交的现场只能在原任务和原提交上继续")
        identity["resumed_draft"] = True
    if delta:
        await box.files.write_file("/tmp/lab-delta.pack", delta, mode=600)
    if not projection:
        await box.files.write_file("/tmp/lab.pack", pack.read_bytes(), mode=600)
        if project:
            manifest = json.dumps({"mounts": project.mount_manifest()}).encode()
            await box.files.write_file("/tmp/lab-inputs.json", manifest, mode=600)
    else:
        await box.files.write_file("/tmp/lab-inputs.json", projection.manifest(volumes), mode=600)
        if projection.lfs:
            await box.files.write_file(
                "/tmp/lab-lfs", b"".join(os.fsencode(p) + b"\0" for p in projection.lfs), mode=600
            )
    # Rebuild Git metadata from the controller's pinned objects. Keep source
    # mtimes, ignored files and /out intact so incremental builds stay valid.
    clean_checkout = (
        ""
        if draft
        else """status=$(git status --porcelain)
if test -n "$status"; then
    printf 'Unexpected changes in Pod checkout: %.300s\\n' "$status" >&2
    exit 1
fi
"""
    )
    reset = ""
    if workspace:
        # Kubelet creates PVC subPath directories as root. Only this Pod's
        # verified private checkout is trusted, never the shared inputs.
        reset = (
            'if test "$(stat -c %u /work)" = 0; then git config --global --add safe.directory /work; fi'
        )
    if previous:
        owner = shlex.quote(previous["pod"])
        reset += f"""
test -d .git && test ! -L .git || exit 1
test "$(cat .git/lab-id)" = {owner}
test "$(cat /out/.lab-id)" = {owner}
python3 -I -c 'import shutil; shutil.rmtree(".git")'
rm -f -- /out/.lab-id /out/commit-message /out/samples.json /out/prior-samples.json"""
    actual = await run(
        box,
        f"""set -eu
test "$(id -u)" != 0
test ! -e /var/run/secrets/kubernetes.io/serviceaccount/token
test ! -e "$HOME/.codex/auth.json"
{reset}
test ! -e /out/.lab-id
test ! -e /work/.git
git init -q --template=
git index-pack --stdin <{"/tmp/base.pack" if projection else "/tmp/lab.pack"} >/dev/null
echo {baseline} >.git/shallow
{"git unpack-objects -q </tmp/lab-delta.pack" if delta else ""}
git merge-base --is-ancestor {baseline} {sha}
git update-ref --no-deref HEAD {sha}
git read-tree {sha}
git config submodule.active .
{"git update-index --skip-worktree -z --stdin </tmp/lab-lfs" if projection and projection.lfs else ""}
{"" if previous else "git checkout-index -a"}
{clean_checkout}
test "$(git rev-parse HEAD)" = {sha}
uname -n | tee .git/lab-id /out/.lab-id
""",
        # Git scans every read-only submodule on the shared filesystem.
        seconds=300 if projection else 60,
    )
    if actual != identity["pod"]:
        raise RuntimeError("沙箱主机名与 K8s Pod 不符")
    identity["revision"] = sha
    identity["tree"] = await run(box, "git rev-parse HEAD^{tree}")
    if previous and identity["tree"] != previous["tree"]:
        raise RuntimeError("恢复的工作区与开发任务的 Git 树不一致")
    if volumes and not projection:
        paths = [v["mountPath"] for v in volumes]
        await run(
            box,
            f"""python3 -I - <<'PY'
import os
for path in {paths!r}:
    if not os.path.isdir(path) or not os.statvfs(path).f_flag & os.ST_RDONLY:
        raise RuntimeError("Expected a read-only directory")
PY""",
        )
        identity["inputs"] = dict(paths=paths, readonly=True)
    if projection:
        await run(box, "python3 - <<'PY'\n" + VERIFY + "\nPY", seconds=300)
        identity["inputs"] = projection.summary(volumes)
        identity["inputs"]["readonly"] = True
        if projection.inputs.probe:
            identity["inputs"]["probe"] = (
                await run(box, "set -eo pipefail\n" + projection.inputs.probe)
            )[-2000:]
        if projection.inputs.hooks:
            await run(box, "git config core.hooksPath " + shlex.quote(projection.inputs.hooks))
    if build and not previous and not identity.get("shared_check"):
        receipt = await run(box, restore_command(build, "developer"), seconds=180)
        identity["baseline_build"] = dict(reference=build.reference, **json.loads(receipt))
    if not identity.get("container"):
        await run(box, executor_command(token), background=True)
    await run(box, WAIT_EXECUTOR)


def executor_command(token, *, port=PORT):
    digest = hashlib.sha256(token.encode()).hexdigest()
    return f"""exec env -i HOME=/home/runner PATH=/usr/local/bin:/usr/bin:/bin SHELL=/bin/bash \
LANG=C.UTF-8 WORK_OUTPUT=/out codex-exec-server --listen ws://127.0.0.1:{port} \
--ws-auth capability-token --ws-token-sha256 {digest}"""


WAIT_EXECUTOR = f"""set -eu
for i in {{1..100}}; do
    if grep -qi '0100007F:{PORT:04X} .* 0A ' /proc/net/tcp; then exit 0; fi
    sleep 0.1
done
exit 1"""


async def collect(box, identity, sha, inputs=None, *, independent_check=False):
    commit = ""
    stage = "git -c core.hooksPath=/dev/null add -A"
    if inputs:
        tree_before = await run(
            box, f"set -eu; test $(git rev-parse HEAD) = {sha}; {stage}; git write-tree", seconds=300
        )
        if not re.fullmatch("[0-9a-f]{40,64}", tree_before):
            raise RuntimeError("无效的待测 Git 树")
        stage = f'git diff --quiet && test -z "$(git ls-files --others --exclude-standard)" && test "$(git write-tree)" = {tree_before} || exit 1'
        if await run(box, 'git diff --cached --quiet || { test "$?" = 1 && echo changed; }'):
            if inputs.before_commit:
                script = f"set -eo pipefail\nexport KL_INDEPENDENT_CHECK={int(independent_check)}\n"
                script += f"export KL_SHARED_CHECK={int(bool(identity.get('shared_check')))}\n"
                output = await run(box, script + inputs.before_commit, seconds=900)
                identity["before_commit"] = output[-3000:]
            hooks = inputs.hooks or "/dev/null"
            if inputs.hooks:
                await run(box, f"test -x {hooks}/pre-commit && git diff --quiet {sha} -- {hooks}")
            title = await run(
                box, "if test -f /out/commit-message; then head -c 180 /out/commit-message; fi"
            )
            if not re.fullmatch(r"[a-zA-Z][ -~]{3,119}", title):
                title = "Update project code and regression coverage"
            commit = f"""{inputs.hook_env or ":"} >&2
git -c core.hooksPath={hooks} -c user.name='Kernel Lab' -c user.email=lab@localhost commit -q -m {shlex.quote(title)} > /tmp/lab-commit.log 2>&1 || {{ tail -c 900 /tmp/lab-commit.log >&2; exit 1; }}
git diff --quiet HEAD
git cat-file commit HEAD >/tmp/lab-commit
"""
    result = await run(
        box,
        f"""set -eu
test ! -f "$HOME/.codex/auth.json"
test "$(git rev-parse HEAD)" = {sha}
test "$(cat .git/lab-id)" = "$(uname -n)"
test "$(cat /out/.lab-id)" = "$(uname -n)"
{stage}
{commit}
git diff --no-ext-diff --no-textconv --binary --cached {sha} >/tmp/lab.patch
uname -n
git write-tree
wc -c </tmp/lab.patch
sha256sum </tmp/lab.patch | cut -d' ' -f1
""",
        seconds=600 if inputs else 60,
    )
    fields = result.splitlines()
    if len(fields) != 4:
        raise RuntimeError("Pod 交付回执必须包含 Pod 名、Git 树、补丁大小和摘要")
    pod, tree, size, digest = fields
    if pod != identity["pod"] or not 0 <= int(size) <= MAX_PATCH:
        raise RuntimeError("Pod 身份异常或交付补丁超过 16 MiB")
    patch = (
        await box.files.read_bytes("/tmp/lab.patch", range_header=f"bytes=0-{MAX_PATCH}")
        if int(size)
        else b""
    )
    if len(patch) != int(size) or hashlib.sha256(patch).hexdigest() != digest:
        raise RuntimeError("Pod 补丁传输校验失败")
    if commit:
        identity["commit"] = await run(box, "git rev-parse HEAD")
        identity["commit_object"] = (
            await box.files.read_bytes("/tmp/lab-commit", range_header="bytes=0-4096")
        ).decode()
        identity["hooks"] = inputs.hooks
        identity["commit_log"] = await run(box, "tail -c 1200 /tmp/lab-commit.log")
    identity.update(tree=tree, patch_sha256=digest, markers_verified=True)
    return patch, tree


async def watch_forward(forward, session):
    task = asyncio.create_task(session)
    watcher = asyncio.create_task(forward.wait())
    try:
        done, _ = await asyncio.wait([task, watcher], return_when=asyncio.FIRST_COMPLETED)
        if watcher in done:
            raise ForwardLost("Pod 转发中断，停止该会话")
        return await task
    finally:
        for job in (task, watcher):
            job.cancel()
        await asyncio.gather(task, watcher, return_exceptions=True)
