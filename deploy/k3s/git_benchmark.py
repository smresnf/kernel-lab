"""Exercise two real Git revisions and a warm repeat on each specified K3s worker."""

import argparse
import asyncio
import inspect
import json
import secrets
import shlex
import tempfile
import time
from contextlib import closing
from pathlib import Path

import benchmark

from kernel_lab import local_inputs, oci, pods, repo, verification
from kernel_lab.config import Settings
from kernel_lab.inputs import Projection


def fingerprint(root, aliases, replacements):
    """Hash actual paths, file contents, executable bits and symlinks, including dependencies."""
    import hashlib
    import os
    from pathlib import Path

    result = hashlib.sha256()
    count = 0
    for folder, dirs, files in os.walk(root):
        prefix = Path(folder).relative_to(root)
        for entry in dirs.copy():
            item = prefix / entry
            if entry == ".git" or str(item) in aliases:
                dirs.remove(entry)
            elif (root / item).is_symlink():
                files.append(entry)
                dirs.remove(entry)
        dirs.sort()
        for entry in sorted(files):
            name = str(prefix / entry)
            if entry == ".git" or name in aliases:
                continue
            path = Path(replacements.get(name, root / name))
            result.update(os.fsencode(name) + b"\0")
            if path.is_symlink():
                result.update(b"L" + hashlib.sha256(os.fsencode(os.readlink(path))).digest())
            else:
                result.update(b"X" if path.stat().st_mode & 0o100 else b"F")
                with path.open("rb") as stream:
                    result.update(hashlib.file_digest(stream, "sha256").digest())
            count += 1
    return str(count) + "-" + result.hexdigest()


def probe(pr):
    aliases = [p[6:] for p in pr.inputs.aliases.values() if p.startswith("/work/")]
    expected = fingerprint(pr.base, aliases, {str(p): pr.mounts[p] for p in pr.lfs})
    code = (
        inspect.getsource(fingerprint)
        + f"""
import time
from pathlib import Path
start = time.monotonic()
actual = fingerprint(Path("/work"), {aliases!r}, {{}})
print("KL_FILES", actual, round(time.monotonic()-start,3), flush=True)
if actual != {expected!r}: raise SystemExit(124)
"""
    )
    command = f"""test ! -e /snapshot/repo.git
test "$(cat /kl-revision)" = {pr.revisions["baseline"]}
python3 -I -c {shlex.quote(code)}"""
    return expected, command


def save(path, data):
    (path / "receipt.json").write_text(json.dumps(data, indent=2))


async def observed(executor, pod, volumes, data):
    assert pod["spec"]["nodeName"] == data["node"]
    status = next(c for c in pod["status"]["initContainerStatuses"] if c["name"] == oci.CHECKOUT)
    result = json.loads(status["state"]["terminated"]["message"])
    assert result["sha"] == data["sha"] and result["tree"] == data["tree"]
    data.update(
        checkout=result,
        uid=pod["metadata"]["uid"],
        pod=pod["metadata"]["name"],
        priority=pod["spec"]["priority"],
        created=pod["metadata"]["creationTimestamp"],
    )
    events = await local_inputs.kubectl(
        executor, "get", "events", "--field-selector", "involvedObject.uid=" + data["uid"], "-o", "json"
    )
    data["image_events"] = [e["message"] for e in events["items"] if volumes.reference in e["message"]]
    assert data["image_events"]


async def developer(settings, pr, volumes, data, command, path):
    start = time.monotonic()
    async with pods.allocate(settings, 600, volumes) as box:
        data["startup"] = round(time.monotonic() - start, 3)
        identity = box.info
        pod = await local_inputs.kubectl(settings.executor, "get", "pod", identity["pod"], "-o", "json")
        await observed(settings.executor, pod, volumes, data)
        save(path, data)
        checkout = time.monotonic()
        await pods.prepare(box, identity, data["sha"], None, secrets.token_hex(32), pr, volumes)
        data.update(prepare=round(time.monotonic() - checkout, 3), identity=identity)
        assert identity["tree"] == data["tree"]
        save(path, data)
        data["output"] = await pods.run(
            box, 'set -e\ntest -z "$(git status --porcelain)"\n' + command, seconds=120
        )
        assert data["fingerprint"] in data["output"]
        data["ready"] = round(time.monotonic() - start, 3)
    data["elapsed"] = round(time.monotonic() - start, 3)


async def verify(settings, pr, volumes, data, command, path):
    check = pr.project.pod_check
    assert "uname -n\n" in check.command
    check = check.model_copy(
        update={"command": check.command.replace("uname -n\n", "uname -n\n" + command + "\n", 1)}
    )
    start = time.monotonic()

    async def watch():
        while True:
            for pod in await benchmark.sandbox_pods(settings.executor):
                if pod["metadata"].get("deletionTimestamp") or pod["status"]["phase"] != "Running":
                    continue
                if (
                    pod["metadata"]["labels"]["role"] != "review"
                    or pod["spec"]["nodeName"] != data["node"]
                ):
                    continue
                if not any(
                    v.get("image", {}).get("reference") == volumes.reference
                    for v in pod["spec"]["volumes"]
                ):
                    continue
                data["startup"] = round(time.monotonic() - start, 3)
                await observed(settings.executor, pod, volumes, data)
                save(path, data)
                return
            await asyncio.sleep(0.35)

    task = asyncio.create_task(watch())
    try:
        result = await verification.run(settings, check, pr, volumes)
        data.update(**result, elapsed=round(time.monotonic() - start, 3))
        save(path, data)
        await asyncio.wait_for(task, 2)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert result["executor"]["uid"] == data["uid"]
    assert result["output"].splitlines()[0] == data["pod"] and data["fingerprint"] in result["output"]
    assert result["exit"] == 0 and "All tests passed" in result["output"]


async def readers(executor):
    listing = await local_inputs.kubectl(
        executor, "get", "pods", "-l", "app=kernel-lab-reader", "-o", "json"
    )

    async def logs(pod):
        process = await asyncio.create_subprocess_exec(
            *pods.kubectl(executor, "logs", pod["metadata"]["name"], "--timestamps"),
            stdout=asyncio.subprocess.PIPE,
        )
        raw, _ = await process.communicate()
        assert not process.returncode
        return pod["spec"]["nodeName"], [
            s for s in raw.decode().splitlines() if ' "GET /v2/' in s and ' HTTP/1.1" 200 ' in s
        ]

    return dict(await asyncio.gather(*(logs(pod) for pod in listing["items"])))


async def measure(settings, pr, nodes, path, dev, expected, command, tree):
    folder = path / ("developer" if dev else "verify")
    folder.mkdir()
    files = pr.development(None) if dev else pr.verification(pr.base, "baseline")
    before = await readers(settings.executor)

    async def one(node):
        dest = folder / node
        dest.mkdir()
        data = dict(
            start=time.time(), node=node, sha=pr.revisions["baseline"], tree=tree, fingerprint=expected
        )
        async with local_inputs.localize(settings.executor, pr, files, node=node, receipt=data) as vs:
            save(dest, data)
            try:
                await (developer if dev else verify)(settings, pr, vs, data, command, dest)
            finally:
                save(dest, data)
        print(
            folder.name,
            node,
            data.get("exit"),
            data.get("elapsed"),
            data.get("image_events", [])[:1],
            flush=True,
        )
        return data

    results = await asyncio.gather(*(one(node) for node in nodes), return_exceptions=True)
    after = await readers(settings.executor)
    for node in nodes:
        lines = sorted(set(after[node]) - set(before[node]))
        (folder / node / "downloads.log").write_text("".join(line + "\n" for line in lines))
    for result in results:
        if isinstance(result, Exception):
            raise result
    return results


async def main(args):
    settings = Settings.load(args.config)
    project = settings.projects[args.project]
    settings.executor.image = project.inputs.image
    for name, revision in (("full", args.first), ("update", args.second), ("repeat", args.second)):
        dest = args.output / name
        dest.mkdir(parents=True)
        with tempfile.TemporaryDirectory(dir=project.inputs.staging.parent) as directory:
            root = Path(directory)
            sha = repo.revision(project.repo, revision)
            base = root / "base"
            started = time.monotonic()
            mounts = repo.prepare(project.repo, base, sha)
            prepared = time.monotonic()
            repo.verify_inputs(base, mounts)
            with closing(Projection(project, root, base, mounts)) as pr:
                assert pr.git_cache
                data = dict(
                    sha=sha,
                    tree=repo.git(base, "rev-parse", "HEAD^{tree}"),
                    prepare=round(prepared - started, 3),
                    verify=round(time.monotonic() - prepared, 3),
                    modules=len(pr.modules),
                    lfs=len(pr.lfs),
                )
                expected, command = probe(pr)
                data["fingerprint"] = expected
                async with local_inputs.localize(
                    settings.executor, pr, pr.development(None), receipt=data
                ) as vs:
                    data["manifest"] = await oci.crane(
                        pr.inputs.image_inputs,
                        "manifest",
                        pr.inputs.image_inputs.publisher + "@" + vs.reference.split("@")[1],
                    )
                save(dest, data)
                print(name, data["sha"], expected, data["local_inputs"], flush=True)
                dev = await measure(settings, pr, args.node, dest, True, expected, command, data["tree"])
                checks = await measure(
                    settings, pr, args.node, dest, False, expected, command, data["tree"]
                )
                assert len({r["uid"] for r in dev + checks}) == 2 * len(args.node)
                assert {r["local_inputs"]["image"] for r in dev + checks} == {vs.reference}
                print(name, "verified", flush=True)


if __name__ == "__main__":
    cli = argparse.ArgumentParser()
    cli.add_argument("config", type=Path)
    cli.add_argument("project")
    cli.add_argument("first")
    cli.add_argument("second")
    cli.add_argument("output", type=Path)
    cli.add_argument("--node", action="append", required=True)
    asyncio.run(main(cli.parse_args()))
