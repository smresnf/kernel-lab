"""Prepare a local Git snapshot without changing the upstream checkout or following remotes."""

import hashlib
import json
import os
import re
import subprocess
from pathlib import Path

MAX_PACK_BYTES = 64 * 1024**2

ENV = {
    "PATH": "/usr/bin:/bin",
    "HOME": "/nonexistent",
    "LC_ALL": "C.UTF-8",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_ALLOW_PROTOCOL": "file",
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_LFS_SKIP_SMUDGE": "1",
    "GIT_AUTHOR_NAME": "Kernel Lab",
    "GIT_AUTHOR_EMAIL": "lab@localhost",
    "GIT_COMMITTER_NAME": "Kernel Lab",
    "GIT_COMMITTER_EMAIL": "lab@localhost",
}


def git(cwd: Path, *args, binary=False, out=subprocess.PIPE, data=None, merge_result=False):
    cmd = [
        "git",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "protocol.ext.allow=never",
        *map(str, args),
    ]
    p = subprocess.run(
        cmd,
        cwd=cwd,
        env=ENV,
        input=data,
        stdin=subprocess.DEVNULL if data is None else None,
        stdout=out,
        stderr=subprocess.PIPE,
        timeout=180,
    )
    if merge_result and p.returncode in (0, 1):
        return p.returncode, p.stdout.decode()
    if p.returncode:
        raise RuntimeError(p.stderr.decode(errors="replace")[-1200:] or "Git 操作失败")
    if out != subprocess.PIPE:
        return None
    return p.stdout if binary else p.stdout.decode(errors="replace").rstrip("\n")


def revision(repo: Path, ref="HEAD"):
    if not repo.is_dir():
        raise ValueError("找不到项目仓库")
    return git(repo, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}")


def checkout(source: Path, target: Path, sha: str):
    target.mkdir(parents=True)
    git(target, "init", "-q", "-b", "lab")
    git(target, "fetch", "-q", "--no-tags", "--no-recurse-submodules", "--depth=1", source, sha)
    git(target, "checkout", "-q", "--detach", sha)
    if revision(target) != sha:
        raise RuntimeError("版本校验失败")


def nested(repo, dest, mounts, prefix=Path()):
    # A submodule must already exist locally at the recorded gitlink. Never trust a .gitmodules URL.
    for entry in git(dest, "ls-tree", "-rz", "HEAD").split("\0"):
        if not entry.startswith("160000 "):
            continue
        meta, name = entry.split("\t", 1)
        original = (repo / name).resolve()
        if not original.is_relative_to(repo.resolve()) or not (original / ".git").exists():
            raise RuntimeError(f"本地子模块未就绪 {name}")
        target = dest / name
        target.rmdir()
        checkout(original, target, meta.split()[2])
        nested(original, target, mounts, prefix / name)
        mounts[str(prefix / name)] = str(target)


def prepare(repo: Path, dest: Path, sha: str, *, source=None):
    checkout(source or repo, dest, sha)
    mounts = {}
    nested(repo, dest, mounts)
    # Bind only the exact, validated LFS objects read-only. The Git checkout retains its pointers.
    if (dest / ".gitattributes").exists() and "filter=lfs" in (dest / ".gitattributes").read_text():
        storage = (
            Path(git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")) / "lfs/objects"
        )
        entries = json.loads(git(dest, "lfs", "ls-files", "--json"))["files"]
        for item in entries:
            key, name = item["oid"], item["name"]
            if not re.fullmatch(r"[a-f0-9]{64}", key) or not (dest / name).resolve().is_relative_to(
                dest
            ):
                raise RuntimeError("LFS 路径或摘要异常")
            obj = storage / key[:2] / key[2:4] / key
            if not obj.is_file():
                raise RuntimeError(f"缺少本地 LFS 对象 {name}")
            with obj.open("rb") as handle:
                if hashlib.file_digest(handle, "sha256").hexdigest() != key:
                    raise RuntimeError(f"LFS 摘要校验失败 {name}")
            mounts[name] = str(obj)
    return mounts


def verify_inputs(base, mounts):
    checked_bytes = 0
    if git(base, "status", "--porcelain", "--ignored", "--untracked-files=all"):
        raise RuntimeError("保存的验收基线已被修改")
    for rel, name in mounts.items():
        path = Path(name)
        if path.is_dir() and path.is_relative_to(base):
            if git(path, "status", "--porcelain", "--ignored", "--untracked-files=all"):
                raise RuntimeError(f"子模块发生变动 {rel}")
        else:
            key = path.name
            if not path.is_file() or not re.fullmatch(r"[0-9a-f]{64}", key):
                raise RuntimeError(f"LFS 文件缺失 {rel}")
            with path.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != key:
                    raise RuntimeError(f"LFS 文件发生变动 {rel}")
                checked_bytes += stream.tell()
    return checked_bytes


def branch(base: Path, dest: Path):
    # A live checkout must be self-contained even inside a sandbox without the archive.
    git(base, "clone", "-q", "--no-local", "--no-checkout", "--no-recurse-submodules", base, dest)
    git(dest, "remote", "remove", "origin")
    git(dest, "checkout", "-q", "--detach", revision(base))


def compact(work: Path, sha: str, base: Path):
    """Retain the tip and delta against the run's immutable, private baseline."""
    if revision(work) != sha:
        raise ValueError("候选提交已改变，保留工作区")
    if git(work, "status", "--porcelain", "--ignored", "--untracked-files=all"):
        return False
    # Git ignores --shared/--local when cloning a shallow repository. Use its
    # relative alternate object database and repack only the local objects.
    # Always point straight at the run baseline, never chain through earlier attempts.
    baseline = revision(base)
    git(work, "merge-base", "--is-ancestor", baseline, sha)
    objects = work / ".git/objects"
    alternate = os.path.relpath(base / ".git/objects", objects)
    try:
        (objects / "info/alternates").write_text(alternate + "\n")
        git(work, "repack", "-a", "-d", "--local")
        repacked = True
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        repacked = False
    # Verify the history before removing any tracked files, even after a failed repack.
    git(work, "fsck", "--connectivity-only", "--no-reflogs", sha)
    if not repacked:
        return False
    try:
        # Empty non-cone patterns exclude even top-level files. A fresh clone
        # materializes this commit without inheriting the sparse checkout settings.
        git(work, "sparse-checkout", "set", "--no-cone", "--stdin", data=b"")
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        return False
    return True


def export_pack(base, sha, dest):
    """Send only a single pinned commit and its tree, never host Git configuration."""
    if revision(base) != sha:
        raise ValueError("远程开发基线不匹配")
    with dest.open("wb") as f:
        git(base, "pack-objects", "--stdout", "--revs", data=f"{sha}\n".encode(), out=f)
    if dest.stat().st_size > MAX_PACK_BYTES:
        raise ValueError("远程开发基线包超过 64 MiB")


def changed_lines(work, base, head):
    """Full changed paths and candidate-side (start, count) ranges, without source text."""
    diff = git(
        work,
        "diff",
        "--no-renames",
        "--no-ext-diff",
        "--no-textconv",
        "--no-color",
        "--raw",
        "--patch",
        "--unified=0",
        "-z",
        base,
        head,
        "--",
        binary=True,
    )
    if not diff:
        return {}
    # NUL-delimited raw names, including whitespace, in the same order as the patch.
    raw, patches = diff.split(b"\0\0", 1)
    names = raw.split(b"\0")[1::2]
    sections = re.split(rb"(?m)^diff --git ", patches)[1:]
    return {
        name.decode(): [
            (int(start), int(count or 1))
            for start, count in re.findall(rb"(?m)^@@ -[0-9,]+ \+(\d+)(?:,(\d+))? @@", section)
        ]
        for name, section in zip(names, sections, strict=True)
    }


def delta(work, base, head):
    """Only send the selected candidate's descendants of the pinned baseline."""
    if revision(work) != head:
        raise ValueError("先前的候选版本不匹配")
    git(work, "merge-base", "--is-ancestor", base, head)
    pack = git(
        work, "pack-objects", "--stdout", "--revs", data=f"{head}\n^{base}\n".encode(), binary=True
    )
    if len(pack) > MAX_PACK_BYTES:
        raise ValueError("候选历史增量超过 64 MiB")
    return pack


def import_patch(base, sha, directory, patch, tree, label, commit=None, protected=()):
    """Reconstruct a patch locally and verify the tree and optional single-parent commit."""
    if not patch and not commit:
        if revision(base) != sha or git(base, "rev-parse", "HEAD^{tree}") != tree:
            raise ValueError("空补丁与 Pod 中的 Git 树不一致")
        return None
    work = directory / "work"
    branch(base, work)
    if patch:
        git(work, "apply", "--index", "--binary", "--whitespace=nowarn", "-", data=patch)
    if git(work, "write-tree") != tree:
        raise ValueError("回收补丁与 Pod 中的 Git 树不一致")
    if protected:
        touched = git(work, "diff", "--cached", "--no-renames", "--name-only", "-z", sha).split("\0")
        if set(touched) & set(protected):
            raise ValueError("不能改写只读依赖")
    candidate = freeze(work, sha, directory / "change.patch", label, commit)
    if git(work, "rev-parse", "HEAD^{tree}") != tree:
        raise ValueError("候选提交与 Pod 中的 Git 树不一致")
    return candidate


def freeze(work: Path, base: str, patch: Path, label: str, commit=None):
    if revision(work) != base:
        raise RuntimeError("工作区基线发生变化")
    git(work, "add", "-A", "--", ".")
    tree = git(work, "write-tree")
    if tree == git(work, "rev-parse", "HEAD^{tree}"):
        return None
    changes = git(work, "diff", "--cached", "--raw", "--no-renames", "--diff-filter=AT")
    if any(line.startswith(":") and line.split()[1] == "160000" for line in changes.splitlines()):
        raise RuntimeError("不接收嵌套 Git 仓库")
    if commit:
        expected, raw = commit
        header = raw.partition("\n\n")[0].splitlines()
        if (
            len(header) != 4
            or header[:2] != ["tree " + tree, "parent " + base]
            or not header[2].startswith("author ")
            or not header[3].startswith("committer ")
        ):
            raise ValueError("Pod 提交的父版本或目录树异常")
        sha = git(work, "hash-object", "-t", "commit", "-w", "--stdin", data=raw.encode())
        if sha != expected:
            raise ValueError("Pod Git 提交摘要不一致")
    else:
        sha = git(work, "commit-tree", tree, "-p", base, "-m", label)
    git(work, "update-ref", "HEAD", sha, base)
    return describe(work, base, sha, patch)


def describe(work, base, sha, patch):
    with patch.open("wb") as output:
        git(work, "diff", "--binary", "--no-ext-diff", base, sha, out=output)
    return {
        "sha": sha,
        "stat": git(work, "diff", "--shortstat", base, sha).strip(),
        "files": git(work, "diff", "--name-only", base, sha).splitlines()[:120],
        "patch_bytes": patch.stat().st_size,
    }


def integrate(base, revision_id, sources, directory):
    """Combine only previously reviewed commits in a fresh, private clone."""
    if revision(base) != revision_id:
        raise ValueError("整合基线不匹配")
    work = directory / "work"
    branch(base, work)
    for source, sha in sources:
        git(work, "unpack-objects", "-q", data=delta(source, revision_id, sha))
        try:
            git(work, "merge", "--no-edit", "--no-stat", sha)
        except RuntimeError as exc:
            paths = git(work, "diff", "--name-only", "--diff-filter=U")
            if paths:
                raise ValueError(f"整合冲突，需重新分工协调改动\n{paths[:1200]}") from exc
            raise
    head = revision(work)
    for _, sha in sources:
        git(work, "merge-base", "--is-ancestor", sha, head)
    if git(work, "status", "--porcelain", "--untracked-files=all"):
        raise ValueError("整合工作区不干净")
    result = describe(work, revision_id, head, directory / "change.patch")
    if not result["patch_bytes"]:
        raise ValueError("整合后没有有效改动")
    return result
