"""Trusted init container. The sandbox never sees the bare repository or its history."""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path


def source_times(root, files, revision, *, git=None, env=None):
    """Git knows which paths changed since the build. Leave their checkout times alone."""
    # A fresh review has a private index and no .git under /work. For a
    # developer, include unstaged changes in the writable checkout too.
    command = git or ["git", "-C", str(root)]
    diff = subprocess.check_output(
        [
            *command,
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--no-renames",
            "--ignore-submodules=all",
            "--name-only",
            "-z",
            *(["--cached"] if git else []),
            revision,
            "--",
        ],
        env=env,
    )
    changed = set(diff.split(b"\0"))
    count = 0
    for name, (_, mode, stamp) in files.items():
        if os.fsencode(name) in changed:
            continue
        path = root / name
        if not path.is_relative_to(root) or path.resolve() != path or not path.is_file():
            continue
        st = path.stat()
        # Git tracks the owner execute bit. A restrictive umask can remove group/other bits.
        if (st.st_mode & 0o100) != (mode & 0o100):
            continue
        os.utime(path, (stamp, stamp), follow_symlinks=False)
        count += 1
    return count


def workspace_times(work, git, env, volume, revision):
    """Use Git index identities to preserve mtimes only for unchanged regular files."""
    index = subprocess.check_output([*git, "ls-files", "--stage", "-z"], env=env)
    write_times(work, index, volume, revision, restore=True)


def write_times(work, index, volume, revision, *, restore=False):
    record = volume / ".kl-source-times.json"
    if record.is_symlink():
        raise RuntimeError("Invalid workspace metadata")
    previous = json.loads(record.read_bytes())["files"] if restore and record.exists() else {}
    current = align_times(work, index, previous)
    # Only a successful builder may release its claim for the next version.
    record.write_text(json.dumps(dict(revision=revision, files=current)))


def align_times(work, index, previous):
    """Only current Git paths can be touched, never paths supplied by the build volume."""
    current = {}
    for entry in index.split(b"\0"):
        if not entry.startswith(b"100"):
            continue
        identity, name = entry.split(b"\t", 1)
        path = work / os.fsdecode(name)
        token = identity.decode()
        prior = previous.get(os.fsdecode(name))
        if prior and prior[0] == token:
            stamp = prior[1]
            os.utime(path, ns=(stamp, stamp), follow_symlinks=False)
        else:
            if previous:
                # A revert to the OCI baseline can have an older timestamp than
                # the object we are reusing. Make the changed input visible to Ninja.
                os.utime(path, None, follow_symlinks=False)
            stamp = path.stat().st_mtime_ns
        current[os.fsdecode(name)] = [token, stamp]
    return current


def metadata(directory, revision, *, target=None):
    if not os.statvfs(directory).f_flag & os.ST_RDONLY:
        raise RuntimeError("Writable build baseline")
    data = json.loads((directory / "baseline.json").read_bytes())
    if not data["revision"] or data["revision"] not in (revision, target):
        raise RuntimeError("Build baseline revision mismatch")
    return data


def extract(directory, data, dest):
    """Check the ordered recipe and all referenced objects before creating a private tree."""
    version = data.get("format", 1)
    if version not in (1, 2):
        raise ValueError("Unsupported build format")
    archive = directory / ("build.parts" if version == 2 else "build.tar")
    with archive.open("rb") as f:
        if hashlib.file_digest(f, "sha256").hexdigest() != data["sha256"]:
            raise RuntimeError("Build archive checksum mismatch")
    # A read-only subPath consumer may have been mounted by kubelet first.
    # tar must not chmod or set the mtime of this kubelet-owned mount point.
    if dest.is_symlink() or (dest.exists() and any(dest.iterdir())):
        raise ValueError("Build destination is not empty")
    if version == 2:
        with archive.open("rb") as stream:
            if not archive.stat().st_size or any(
                not re.fullmatch(rb"[a-f0-9]{64}  objects/[a-f0-9]{64}\n", line) for line in stream
            ):
                raise ValueError("Invalid build parts")
        subprocess.run(
            ["sha256sum", "--strict", "--quiet", "-c", "build.parts"], cwd=directory, check=True
        )
        dest.mkdir(exist_ok=True)
        subprocess.run(
            [
                "bash",
                "-eo",
                "pipefail",
                "-c",
                'cut -d " " -f3 build.parts | xargs -r cat -- | tar --no-same-owner --no-overwrite-dir --same-permissions -xzf - -C "$1"',
                "restore",
                dest.resolve(),
            ],
            cwd=directory,
            check=True,
        )
    else:
        dest.mkdir(exist_ok=True)
        subprocess.run(
            [
                "tar",
                "--no-same-owner",
                "--no-overwrite-dir",
                "--same-permissions",
                "-xf",
                archive,
                "-C",
                dest,
            ],
            check=True,
        )


def restore(directory, revision, profile, developer):
    start = time.monotonic()
    data = metadata(directory, revision)
    if data["profile"] != profile:
        raise RuntimeError("Incompatible build inputs")
    extract(directory, data, Path("/out/build"))
    count = source_times(Path("/work"), data["files"], revision) if developer else None
    return dict(
        revision=revision,
        profile=profile,
        sha256=data["sha256"],
        restored_times=count,
        seconds=round(time.monotonic() - start, 4),
    )


def initialize(root, parents):
    # Create the parents before containerd mounts read-only submodules under
    # them. Only ever initialize a new PVC, never traverse a prior checkout.
    work = root / "work"
    if work.exists():
        return
    work.mkdir(mode=0o700)
    (root / "out").mkdir(mode=0o700)
    for path in parents:
        dest = work / path
        if dest.resolve() != dest or not dest.is_relative_to(work):
            raise RuntimeError("Invalid private mount point")
        dest.mkdir(exist_ok=True, parents=True)


def checkout(image, stage, options, revision, baseline=None):
    started = time.monotonic()
    if not os.statvfs(image).f_flag & os.ST_RDONLY:
        raise RuntimeError("Git cache must be read-only")
    work = stage / "work"
    work.mkdir()
    git = ["git", "--git-dir=" + str(image / "repo.git"), "--work-tree=" + str(work)]
    env = dict(
        PATH="/usr/bin:/bin",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL="/dev/null",
        GIT_INDEX_FILE=str(stage / "index"),
        GIT_LFS_SKIP_SMUDGE="1",
        GIT_ALLOW_PROTOCOL="",
    )
    head, tree = subprocess.check_output(
        [*git, "rev-parse", "HEAD", "HEAD^{tree}"], env=env, text=True
    ).splitlines()
    if head != revision or (image / "repo.git/shallow").read_text().strip() != revision:
        raise RuntimeError("Git revision mismatch")
    if options["developer"]:
        private = Path("/kl-private")
        if "parents" in options and private.is_mount():
            initialize(private, options["parents"])
        # Only objects reachable from this shallow commit may enter the private .git.
        with (stage / "base.pack").open("xb") as out:
            subprocess.run(
                [*git, "pack-objects", "--stdout", "--revs"],
                input=(head + "\n").encode(),
                env=env,
                stdout=out,
                check=True,
            )
    else:
        subprocess.run([*git, "read-tree", "--reset", "-u", head], env=env, check=True)
        seed = Path("/kl-baseline")
        if options.get("build_baseline") and seed.is_mount():
            artifact = metadata(seed, baseline, target=revision)
            source_times(work, artifact["files"], artifact["revision"], git=git, env=env)
        volume = Path("/kl-private")
        if options.get("build_workspace") and volume.is_mount():
            workspace_times(work, git, env, volume, revision)
        if baseline:
            # Candidate layers inherit the pinned baseline's objects. Never expose the bare repo.
            base = stage / "base"
            base.mkdir()
            subprocess.run(
                [
                    "git",
                    "--git-dir=" + str(image / "repo.git"),
                    "--work-tree=" + str(base),
                    "read-tree",
                    "--reset",
                    "-u",
                    baseline,
                ],
                env=env | {"GIT_INDEX_FILE": str(stage / "base-index")},
                check=True,
            )
            (stage / "baseline").write_text(baseline + "\n")
    for path in options["directories"]:
        dest = work / path
        if dest.resolve() != dest or not dest.is_relative_to(work):
            raise RuntimeError("Invalid directory mount point")
        dest.mkdir(exist_ok=True, parents=True)
    for key, path in options["files"].items():
        dest = work / path
        if dest.resolve() != dest or not dest.is_relative_to(work) or dest.exists():
            raise RuntimeError("Invalid file mount point")
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(image / "refs" / key, dest)
    return dict(sha=head, tree=tree, seconds=round(time.monotonic() - started, 4))


if __name__ == "__main__":
    if sys.argv[1] == "--resume-times":
        record = json.loads(Path("/kl-source-times.json").read_bytes())
        if record["revision"] != sys.argv[2] or not record["files"]:
            raise RuntimeError("Unexpected workspace revision")
        align_times(Path("/stage/work"), sys.stdin.buffer.read(), record["files"])
        raise SystemExit()
    if sys.argv[1] == "--record-times":
        write_times(Path("/work"), sys.stdin.buffer.read(), Path("/out"), sys.argv[2])
        raise SystemExit()
    if sys.argv[1] == "--restore":
        print(
            json.dumps(
                restore(Path("/kl-baseline"), sys.argv[2], sys.argv[3], sys.argv[4] == "developer")
            )
        )
        raise SystemExit()
    report = checkout(Path("/snapshot"), Path("/stage"), json.loads(sys.argv[1]), *sys.argv[2:])
    print(json.dumps(report))
    Path("/stage/revision").write_text(report["sha"] + "\n")
    Path("/dev/termination-log").write_text(json.dumps(report))
