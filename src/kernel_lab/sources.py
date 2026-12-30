"""Resolve Git sources, pin reference checkouts and validate explicit sandbox mounts."""

import fcntl
import hashlib
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from . import repo

# Runtime-owned filesystems and executables must not be hidden by an input.
RESERVED = tuple(
    Path(p)
    for p in (
        "/work",
        "/base",
        "/out",
        "/tests",
        "/tmp",
        "/kl-revision",
        "/kl-base",
        "/kl-ccache",
        "/kl-compiler",
        "/kl-build",
        "/kl-baseline",
        "/proc",
        "/sys",
        "/dev",
        "/run",
        "/var",
        "/etc",
        "/bin",
        "/sbin",
        "/lib",
        "/lib64",
        "/usr/bin",
        "/usr/sbin",
        "/usr/lib",
        "/usr/lib64",
        "/usr/local/bin",
        "/usr/local/sbin",
        "/root",
        "/home",
        "/tools",
        "/opt/opensandbox",
    )
)


def overlaps(left, right):
    return left.is_relative_to(right) or right.is_relative_to(left)


def check_targets(targets, aliases):
    paths = [Path(p) for p in aliases.values()]
    for target in targets:
        path = Path(target)
        if (
            path.anchor != "/"
            or path == Path("/")
            or str(path) != target
            or any(part in ("..", ".git") for part in path.parts)
            or re.search(r"[\x00-\x1f\x7f]", target)
            or any(overlaps(path, other) for other in (*paths, *RESERVED))
        ):
            raise ValueError(f"挂载位置冲突、路径不规范或覆盖了运行环境 {target}")
        paths.append(path)


def local_path(access, value, approved=()):
    path = Path(value)
    if (
        not path.is_absolute()
        or path.anchor != "/"
        or ".." in path.parts
        or any(p in path.parts for p in (".git", ".ssh", ".gnupg"))
        or path in (Path("/"), Path.home())
        or "\0" in value
    ):
        raise ValueError("请使用独立的绝对路径")
    if path not in approved and not any(path.is_relative_to(root) for root in access.roots):
        raise ValueError(f"路径不在服务端授权范围内 {path}")
    if path.resolve() != path:
        raise ValueError(f"请填写真实路径，不能通过软链接挂载 {path}")
    return path


def check_ref(value):
    if value == "HEAD" or re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", value):
        return
    if (
        value.startswith("-")
        or "\0" in value
        or subprocess.run(
            ["git", "check-ref-format", "refs/heads/" + value],
            env=repo.ENV,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ).returncode
    ):
        raise ValueError("请输入分支、标签或完整提交号")


def remote_id(url, access):
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or not parts.hostname
        or parts.netloc != parts.hostname
        or parts.hostname not in access.git_hosts
        or parts.query
        or parts.fragment
        or not re.fullmatch(r"/[A-Za-z0-9._~-]+(?:/[A-Za-z0-9._~-]+)+", parts.path)
        or {"..", "."} & set(parts.path.split("/"))
        or any(c.isspace() for c in url)
    ):
        raise ValueError("请使用已授权 Git 站点的 HTTPS 仓库地址，不要包含凭证、端口或参数")
    return hashlib.sha256(url.encode()).hexdigest()


def source_path(access, spec, data, approved=()):
    check_ref(spec.ref)
    if spec.location.startswith("https://"):
        return data / "git" / remote_id(spec.location, access)
    return local_path(access, spec.location, approved)


def fetch(url, target):
    """A private, incremental bare mirror. Only the HTTPS transport, no user config or redirects."""
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    env = {**repo.ENV, "GIT_ALLOW_PROTOCOL": "https"}
    for k in ("HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy"):
        if k in os.environ:
            env[k] = os.environ[k]

    def run(*args):
        try:
            return subprocess.check_output(
                ["git", "-c", "http.followRedirects=false", "-c", "core.hooksPath=/dev/null", *args],
                cwd=target,
                env=env,
                stdin=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                timeout=240,
                text=True,
            )
        except (subprocess.SubprocessError, OSError) as exc:
            raise ValueError("无法读取 HTTPS 仓库，请检查地址、权限和网络") from exc

    with target.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        target.mkdir(mode=0o700, exist_ok=True)
        if not (target / "HEAD").exists():
            run("init", "--bare", "-q", "--template=")
        head = run("ls-remote", "--symref", url, "HEAD")
        default = next(
            (line.split()[1] for line in head.splitlines() if line.startswith("ref: refs/heads/")), None
        )
        if not default:
            raise ValueError("远程仓库没有默认分支")
        run(
            "fetch",
            "--atomic",
            "--prune",
            "--no-recurse-submodules",
            "--no-write-fetch-head",
            url,
            "+refs/heads/*:refs/heads/*",
            "+refs/tags/*:refs/tags/*",
        )
        run("symbolic-ref", "HEAD", default)


def update(path, location):
    if location.startswith("https://"):
        fetch(location, path)
    elif not path.is_dir() or path.resolve() != path or not (path / ".git").exists():
        raise ValueError(f"请指定 Git 工作副本的根目录 {path}")


def reference_tree(path, sha, directory):
    # Share a clean detached checkout across runs. Never bind the user's .git or dirty files.
    key = hashlib.sha256(os.fsencode(path) + b"\0" + sha.encode()).hexdigest()
    root = directory / "references"
    root.mkdir(mode=0o700, exist_ok=True, parents=True)
    dest = root / key
    with (root / (key + ".lock")).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not dest.exists():
            with tempfile.TemporaryDirectory(dir=root) as folder:
                tree = Path(folder) / "tree"
                mounts = repo.prepare(path, tree, sha)
                repo.verify_inputs(tree, mounts)
                for rel, obj in mounts.items():
                    if Path(obj).is_file():
                        shutil.copyfile(obj, tree / rel)
                for folder in (tree, *(Path(p) for p in mounts.values() if Path(p).is_dir())):
                    (folder / ".git/FETCH_HEAD").unlink(missing_ok=True)
                    (folder / ".git/logs/HEAD").unlink(missing_ok=True)
                tree.rename(dest)
        if repo.revision(dest) != sha:
            raise ValueError("只读仓库快照与固定提交不一致")
    return dest


def pin(project, directory):
    resources = project.resources.copy()
    revisions = {}
    storage = project.inputs.staging if project.inputs else directory.parent.parent
    for name, item in project.mounts.items():
        if item.shared:
            continue
        path = resources[name]
        if item.ref:
            update(path, item.location)
            sha = repo.revision(path, item.ref)
            resources[name] = reference_tree(path, sha, storage)
            revisions[name] = sha
        elif path.resolve() != path or not (path.is_file() or path.is_dir()):
            raise ValueError(f"只读目录或文件不可用 {name}")
    return project.model_copy(update=dict(resources=resources, revisions=revisions))
