"""Build Git refs with Kubernetes Jobs. Publish read-only OCI images for incremental builds.

This program needs Python 3.12+, git, kubectl and crane. It has no application dependencies.
"""

import argparse
import fcntl
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import time
from pathlib import Path, PurePosixPath
from uuid import uuid4

LABEL = "oci-baseline"
DIGEST = re.compile("sha256:[0-9a-f]{64}")


def log(**values):
    print(json.dumps(values, ensure_ascii=False), flush=True)


def command(args, *, stdin=None, stdout=subprocess.PIPE, env=None, timeout=180):
    p = subprocess.run(
        args, input=stdin, stdout=stdout, stderr=subprocess.PIPE, env=env, timeout=timeout
    )
    if p.returncode:
        raise RuntimeError(f"{args[0]} {args[1]}: " + p.stderr.decode(errors="replace")[-900:])
    return p.stdout


def git(repo, *args, **kw):
    return command(["git", "--no-replace-objects", "-C", repo, *args], **kw)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def profile(config):
    plan = config["plan"]
    files = {name: Path(path).read_bytes() for name, path in config["files"].items()}
    key = sha(json.dumps([plan, {k: sha(v) for k, v in files.items()}], sort_keys=True).encode())
    if not DIGEST.fullmatch(plan["dependencies"]) or not DIGEST.fullmatch(plan["image"].split("@")[-1]):
        raise ValueError("Pin the compiler and dependency images by digest")
    return key, files


def incremental(records, previous, allowed):
    return previous.keys() <= records.keys() and all(
        PurePosixPath(name).suffix in allowed for name in records.keys() - previous.keys()
    )


def tracked(repo, revision):
    entries = {}
    for item in git(repo, "ls-tree", "-rz", revision).split(b"\0"):
        if not item:
            continue
        fields, raw = item.split(b"\t", 1)
        mode, _, oid = fields.decode().split()
        path = raw.decode()
        if not safe(path):
            raise ValueError("Unsafe source path")
        entries[path] = mode, oid
    return entries


def safe(path):
    p = PurePosixPath(path)
    return bool(p.parts and not p.is_absolute() and ".." not in p.parts and str(p) == path)


def dependencies(repo, revision, mounts):
    names = [m["subPath"][5:] for m in mounts if m["subPath"].startswith("deps/")]
    return {path: git(repo, "rev-parse", revision + ":" + path).decode().strip() for path in names}


def add(tar, name, data, mtime, mode=0o644):
    if not safe(name) or any(p.startswith(".wh.") for p in PurePosixPath(name).parts):
        raise ValueError("Invalid layer path")
    item = tarfile.TarInfo(name)
    item.mtime, item.mode = mtime, mode
    if data is None:
        item.type, item.mode = tarfile.DIRTYPE, 0o755
    else:
        item.size = len(data)
    tar.addfile(item, io.BytesIO(data) if data is not None else None)


def contents(repo, entries):
    # Do not run checkout filters or archive substitutions from the repository.
    ids = b"".join((oid + "\n").encode() for _, oid in entries.values())
    with tempfile.TemporaryFile() as stream:
        git(repo, "cat-file", "--batch", stdin=ids, stdout=stream)
        stream.seek(0)
        for path, (mode, oid) in entries.items():
            obj, kind, n = stream.readline().decode().split()
            if (obj, kind) != (oid, "blob") or mode not in ("100644", "100755"):
                raise ValueError(f"Unsupported Git entry {path} ({mode})")
            data = stream.read(int(n))
            if len(data) != int(n) or stream.read(1) != b"\n":
                raise ValueError("Truncated Git content")
            yield path, int(mode[-3:], 8), data


def checkout(repo, revision, plan, files, target, parent):
    roots = plan["roots"]
    if dependencies(repo, revision, plan["mounts"]) != roots:
        raise ValueError("Dependency gitlinks or LFS pointers changed. Republish the dependency image.")
    tree = tracked(repo, revision)
    entries = {
        p: v for p, v in tree.items() if not any(p == root or p.startswith(root + "/") for root in roots)
    }
    # A fresh source checkout establishes timestamps. Preserve a previous
    # timestamp only for identical bytes, path and mode.
    stamp = int(time.time())
    previous = parent["files"] if parent else {}
    records = {}
    with tarfile.open(target, "w:gz", compresslevel=1) as tar:
        for path, mode, data in contents(repo, entries):
            identity = [sha(data), mode]
            old = previous.get(path)
            mtime = old[-1] if old and old[:2] == identity else stamp
            add(tar, "checkout/" + path, data, mtime, mode)
            records[path] = [*identity, mtime]
        for m in plan["mounts"]:
            if m["mountPath"].startswith("/work/"):
                path = m["mountPath"][6:]
                if path in records:
                    raise ValueError("Mount shadows a source file")
                add(tar, "checkout/" + path, None, stamp)
        for name, path in plan["aliases"].items():
            if path in records:
                raise ValueError("File alias shadows a source file")
            add(tar, "checkout/" + path, files[name], stamp)
        add(tar, "recipe/build", files[plan["script"]], stamp)
        add(tar, "recipe/mounts.json", json.dumps(plan["manifest"]).encode(), stamp)
    return records


def pod_spec(config, volumes, mounts, command, *, builder):
    plan = config["plan"]
    uid = plan["uid"]
    resources = dict(cpu=str(plan["cpu"]), memory=str(config["memory_mb"]) + "Mi")
    request = resources if builder else dict(cpu="100m", memory="128Mi")
    return dict(
        restartPolicy="Never",
        automountServiceAccountToken=False,
        enableServiceLinks=False,
        terminationGracePeriodSeconds=3,
        imagePullSecrets=[dict(name=config["pull_secret"])],
        securityContext=dict(
            runAsNonRoot=True, runAsUser=uid, runAsGroup=uid, seccompProfile=dict(type="RuntimeDefault")
        ),
        containers=[
            dict(
                name="build" if builder else "export",
                image=plan["image"],
                imagePullPolicy="IfNotPresent",
                securityContext=dict(
                    allowPrivilegeEscalation=False,
                    readOnlyRootFilesystem=True,
                    capabilities=dict(drop=["ALL"]),
                ),
                resources=dict(requests=request, limits=resources),
                command=command,
                volumeMounts=mounts,
            )
        ],
        volumes=volumes,
    )


def image(name, ref):
    return dict(name=name, image=dict(reference=ref, pullPolicy="IfNotPresent"))


def result_volume(name, readonly):
    return dict(name="results", persistentVolumeClaim=dict(claimName=name, readOnly=readonly))


def job(config, name, source, parent):
    plan = config["plan"]
    volumes = [image("input", source), result_volume(name, False), dict(name="tmp", emptyDir={})]
    mounts = [
        dict(name="input", mountPath="/work", subPath="checkout", readOnly=True),
        dict(name="input", mountPath="/tests", subPath="recipe", readOnly=True),
        dict(name="results", mountPath="/out"),
        dict(name="tmp", mountPath="/tmp"),
    ]
    mounts.extend(dict(m, name="input", readOnly=True) for m in plan["mounts"])
    restore = ""
    if parent:
        volumes.append(image("previous", config["reader"] + "@" + parent["digest"]))
        mounts.append(dict(name="previous", mountPath="/previous", readOnly=True))
        restore = """cd /previous
sha256sum -c build.sha256
mkdir /out/build
tar -xf build.tar -C /out/build
"""
    script = (
        restore
        + """cd /work
export HOME=/tmp
start=$(date +%s%N)
bash /tests/build "$@" >/out/compile.log 2>&1 || { tail -30 /out/compile.log; exit 1; }
test -d /out/build
tail -4 /out/compile.log
echo "$(( ($(date +%s%N) - start) / 1000000 ))" >/dev/termination-log
"""
    )
    pod = pod_spec(
        config, volumes, mounts, ["bash", "-ec", script, "build", *plan["targets"]], builder=True
    )
    labels = {"app.kubernetes.io/name": LABEL, "baseline-job": name}
    template = dict(metadata=dict(labels=labels), spec=pod)
    return dict(
        apiVersion="batch/v1",
        kind="Job",
        metadata=dict(name=name, labels=labels),
        spec=dict(
            activeDeadlineSeconds=config["timeout"],
            ttlSecondsAfterFinished=600,
            backoffLimit=0,
            template=template,
        ),
    )


def owner(name, uid):
    return dict(
        name=name,
        ownerReferences=[dict(apiVersion="batch/v1", kind="Job", name=name, uid=uid)],
        labels={"app.kubernetes.io/name": LABEL},
    )


class Publisher:
    def __init__(self, config):
        self.c = config
        self.state = Path(config["state"])
        self.state.mkdir(mode=0o700, parents=True, exist_ok=True)

    def kube(self, *args, body=None, output=None, timeout=90):
        cmd = [self.c["kubectl"], "--kubeconfig", self.c["kubeconfig"], "-n", self.c["namespace"], *args]
        if body:
            cmd.extend(["-f", "-"])
        if output is None:
            cmd.extend(["-o", "json"])
        raw = command(
            cmd,
            stdin=json.dumps(body).encode() if body else None,
            stdout=output or subprocess.PIPE,
            timeout=timeout,
        )
        return json.loads(raw) if output is None else raw

    def crane(self, *args):
        return (
            command(
                [self.c["crane"], *args], env=dict(os.environ, DOCKER_CONFIG=self.c["auth"]), timeout=600
            )
            .decode()
            .strip()
        )

    def upload(self, file, tag, base=None):
        dest = self.c["publisher"] + ":" + tag
        args = ["-b", self.c["publisher"] + "@" + base] if base else ["--oci-empty-base"]
        self.crane("append", *args, "-f", str(file), "-t", dest)
        digest = self.crane("digest", dest)
        if not DIGEST.fullmatch(digest):
            raise RuntimeError("Invalid registry digest")
        return digest

    def build(self, folder, source, parent):
        name = "baseline-" + uuid4().hex[:20]
        c = self.c
        j = self.kube("create", body=job(c, name, c["reader"] + "@" + source, parent))
        meta = owner(name, j["metadata"]["uid"])
        try:
            self.kube(
                "create",
                body=dict(
                    apiVersion="v1",
                    kind="PersistentVolumeClaim",
                    metadata=meta,
                    spec=dict(
                        accessModes=["ReadWriteOnce"],
                        storageClassName=c["storage"],
                        resources=dict(requests=dict(storage="12Gi")),
                    ),
                ),
            )
            start = time.monotonic()
            while True:
                status = self.kube("get", "job", name).get("status", {})
                if status.get("succeeded"):
                    break
                if status.get("failed") or time.monotonic() - start > c["timeout"]:
                    detail = self.kube("logs", "job/" + name, "--tail=20", output=subprocess.PIPE)
                    raise RuntimeError("Build job failed: " + detail.decode(errors="replace")[-1600:])
                time.sleep(2)
            pod = self.kube("get", "pods", "-l", "baseline-job=" + name)["items"][0]
            result = pod["status"]["containerStatuses"][0]["state"]["terminated"]
            if result["exitCode"] != 0:
                raise RuntimeError("Build did not succeed")
            stats = dict(
                job=name,
                node=pod["spec"]["nodeName"],
                compile_ms=int(result["message"].strip()),
                job_seconds=round(time.monotonic() - start, 2),
            )
            tail = self.kube("logs", pod["metadata"]["name"], "--tail=4", output=subprocess.PIPE)
            log(job=name, output=tail.decode(errors="replace")[-600:])
            log(**stats)
            # No registry credentials go to the Job. A separate unprivileged
            # reader exports only the frozen build directory after Pod exit.
            spec = pod_spec(
                c,
                [result_volume(name, True), dict(name="tmp", emptyDir={})],
                [
                    dict(name="results", mountPath="/out", readOnly=True),
                    dict(name="tmp", mountPath="/tmp"),
                ],
                ["sleep", "540"],
                builder=False,
            )
            self.kube(
                "create",
                body=dict(
                    apiVersion="v1",
                    kind="Pod",
                    metadata=meta,
                    spec=dict(spec, activeDeadlineSeconds=570),
                ),
            )
            self.kube(
                "wait",
                "--for=condition=Ready",
                "pod/" + name,
                "--timeout=120s",
                output=subprocess.PIPE,
                timeout=130,
            )
            self.export(name, folder)
            return stats
        finally:
            self.kube(
                "delete", "job", name, "--wait=false", "--ignore-not-found", output=subprocess.PIPE
            )

    def export(self, name, folder):
        # Keep an immutable file on the reader. kubectl cp can resume its tar
        # stream. A successful exec alone does not guarantee all bytes arrived.
        prepare = """set -eo pipefail
tar --format=posix -C /out/build -cf - . | gzip -1 > /tmp/build.tgz
sha256sum /tmp/build.tgz"""
        expected = self.kube("exec", name, "--", "bash", "-c", prepare, output=subprocess.PIPE)
        packed = folder / "build.tgz"
        for attempt in range(2):
            self.kube(
                "cp",
                "--retries=3",
                name + ":/tmp/build.tgz",
                str(packed),
                timeout=180,
                output=subprocess.PIPE,
            )
            with packed.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() == expected.split()[0].decode():
                    with gzip.open(packed, "rb") as src, (folder / "build.tar").open("xb") as dst:
                        shutil.copyfileobj(src, dst)
                    return
            log(reader=name, checksum_mismatch=attempt + 1)
        raise ValueError("Incomplete build transfer")

    def publish(self, repo, revision, files, key, tag, parent):
        c = self.c
        start = time.monotonic()
        with tempfile.TemporaryDirectory(dir=self.state) as tmp:
            folder = Path(tmp)
            source = folder / "source.tgz"
            records = checkout(repo, revision, c["plan"], files, source, parent)
            if parent and not incremental(records, parent["files"], c.get("new_sources", [])):
                parent = None
            src = self.upload(source, "src-" + tag, c["plan"]["dependencies"])
            staged = time.monotonic()
            stats = self.build(folder, src, parent)
            exported = time.monotonic()
            tar = folder / "build.tar"
            checksum = validate(tar)
            metadata = dict(revision=revision, profile=key, sha256=checksum, files=records)
            bundle = folder / "artifact.tar.gz"
            with (
                bundle.open("wb") as out,
                gzip.GzipFile(fileobj=out, mode="wb", compresslevel=1) as stream,
            ):
                with tarfile.open(mode="w|", fileobj=stream) as layer:
                    add(layer, "baseline.json", json.dumps(metadata).encode(), 0)
                    add(layer, "build.sha256", (checksum + "  build.tar\n").encode(), 0)
                    layer.add(tar, arcname="build.tar", filter=readable)
            digest = self.upload(bundle, tag)
            info = dict(
                **stats,
                digest=digest,
                revision=revision,
                profile=key,
                source=src,
                previous=parent["revision"] if parent else None,
                bytes=bundle.stat().st_size,
                stage_seconds=round(staged - start, 3),
                export_seconds=round(exported - staged - stats["job_seconds"], 3),
                publish_seconds=round(time.monotonic() - exported, 3),
                seconds=round(time.monotonic() - start, 3),
            )
            target = self.state / (tag + ".json")
            temp = folder / "published"
            temp.write_text(json.dumps(dict(**info, files=records)))
            os.replace(temp, target)
            log(**info)
            return info

    def update(self):
        key, files = profile(self.c)
        with (self.state / "lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            tags = set(self.crane("ls", self.c["publisher"]).splitlines())
            failures = []
            attempted = set()
            retries = self.state / "retries"
            retries.mkdir(mode=0o700, exist_ok=True)
            for item in self.c["refs"]:
                repo = Path(item["repo"])
                ref = item["ref"]
                if not repo.is_dir() and item.get("optional"):
                    continue
                retry = None
                try:
                    if not ref.startswith("refs/heads/"):
                        raise ValueError("Only named Git heads may publish")
                    revision = git(
                        repo, "for-each-ref", "--format=%(refname) %(objectname)", ref
                    ).decode()
                    revision = dict(x.split() for x in revision.splitlines()).get(ref)
                    if not revision and item.get("optional"):
                        continue
                    if not revision or not re.fullmatch("[0-9a-f]{40,64}", revision):
                        raise ValueError("Missing Git tip")
                    prefix = "baseline-v1-" + key + "-"
                    tag = prefix + revision
                    path = retries / tag
                    if tag in tags:
                        path.unlink(missing_ok=True)
                        continue
                    if tag in attempted:
                        continue
                    attempted.add(tag)
                    last = json.loads(path.read_bytes()) if path.exists() else {}
                    if last.get("after", 0) > time.time():
                        log(ref=ref, revision=revision, action="deferred", retry_at=last["after"])
                        continue
                    retry = path
                    parent = self.previous(repo, revision, prefix, tags)
                    log(
                        ref=ref,
                        revision=revision,
                        action="build",
                        previous=parent and parent["revision"],
                    )
                    self.publish(repo, revision, files, key, tag, parent)
                    tags.add(tag)
                    retry = None
                    path.unlink(missing_ok=True)
                except Exception as exc:
                    failures.append(ref)
                    after = None
                    if retry is not None:
                        delay = min(1800, 2 * last.get("delay", 30))
                        after = time.time() + delay
                        temp = retry.with_suffix(".tmp")
                        temp.write_text(json.dumps(dict(after=after, delay=delay)))
                        os.replace(temp, retry)
                    log(ref=ref, error=str(exc)[:1900], retry_at=after)
            if failures:
                raise RuntimeError("Unpublished: " + ", ".join(failures))

    def previous(self, repo, revision, prefix, tags):
        for candidate in (
            git(repo, "rev-list", "--first-parent", "--max-count=128", revision)
            .decode()
            .splitlines()[1:]
        ):
            tag = prefix + candidate
            path = self.state / (tag + ".json")
            if tag in tags and path.exists():
                parent = json.loads(path.read_bytes())
                if parent["digest"] == self.crane("digest", self.c["publisher"] + ":" + tag):
                    return parent


def readable(info):
    info.mode = 0o444
    info.uid = info.gid = 0
    info.uname = info.gname = ""
    return info


def validate(path):
    with tarfile.open(path, "r:") as tar:
        size = 0
        for member in tar:
            if not (member.isreg() or member.isdir() or member.issym() or member.islnk()):
                raise ValueError("Special file in build output")
            tarfile.data_filter(member, "/out/build")
            size += member.size
            if size > 8 * 1024**3:
                raise ValueError("Build artifact too large")
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("config", type=Path)
    os.umask(0o077)
    Publisher(json.loads(parser.parse_args().config.read_text())).update()
