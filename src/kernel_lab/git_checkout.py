"""Trusted init container. The sandbox never sees the bare repository or its history."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path


def source_times(root, files):
    """Restore timestamps only on regular files with matching contents and mode."""
    count = 0
    for name, (digest, mode, stamp) in files.items():
        path = root / name
        if not path.is_relative_to(root) or path.resolve() != path or not path.is_file():
            continue
        st = path.stat()
        if (st.st_mode & 0o111) != (mode & 0o111):
            continue
        with path.open("rb") as f:
            if hashlib.file_digest(f, "sha256").hexdigest() != digest:
                continue
        os.utime(path, (stamp, stamp), follow_symlinks=False)
        count += 1
    return count


def metadata(directory, revision):
    if not os.statvfs(directory).f_flag & os.ST_RDONLY:
        raise RuntimeError("Writable build baseline")
    data = json.loads((directory / "baseline.json").read_bytes())
    if data["revision"] != revision:
        raise RuntimeError("Build baseline revision mismatch")
    return data


def restore(directory, revision, profile, developer):
    start = time.monotonic()
    data = metadata(directory, revision)
    if data["profile"] != profile:
        raise RuntimeError("Incompatible build inputs")
    tar = directory / "build.tar"
    with tar.open("rb") as f:
        if hashlib.file_digest(f, "sha256").hexdigest() != data["sha256"]:
            raise RuntimeError("Build archive checksum mismatch")
    count = source_times(Path("/work"), data["files"]) if developer else None
    dest = Path("/out/build")
    dest.mkdir()
    # Preserve nanosecond timestamps from the native Ninja dependency database.
    subprocess.run(["tar", "--no-same-owner", "-xf", tar, "-C", dest], check=True)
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
            source_times(work, metadata(seed, baseline)["files"])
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
        shutil.copyfile(image / "refs" / key, dest)
    return dict(sha=head, tree=tree, seconds=round(time.monotonic() - started, 4))


if __name__ == "__main__":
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
