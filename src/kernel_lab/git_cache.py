"""Git objects in immutable OCI layers, shared by native K3s image volumes."""

import asyncio
import hashlib
import json
import tempfile
import time
from pathlib import Path, PurePosixPath

from . import baseline, node_ccache, oci, repo

# Compact occasionally, before the storage driver's layer limit is approached.
MAX_LAYERS = 48


def cache_enabled(projection):
    inputs = projection.inputs
    return bool(
        inputs.ccache_ref
        and inputs.node_ccache
        and inputs.image == projection.project.pod_check.image
        and inputs.image
        and oci.DIGEST.fullmatch(inputs.image.partition("@")[2])
    )


def layout(projection, developer):
    name, mounts = oci.layout(projection)
    mounts = [m for m in mounts if m["mountPath"] != "/work"]
    options = dict(developer=developer, files={}, directories=[])
    if not developer and projection.project.pod_check.build_snapshot:
        options["snapshot_times"] = True
    if projection.inputs.baseline:
        # v2 also restores input times from a published build of the target.
        options["build_baseline"] = 2
    if cache_enabled(projection):
        options["node_ccache"] = True
    for key, dest in projection.inputs.aliases.items():
        if dest.startswith("/work/"):
            path = dest.removeprefix("/work/")
            if projection.project.resources[key].is_file():
                if key not in projection.cache.resources:
                    raise ValueError("工作区内的文件别名需要已发布的依赖")
                options["files"][key] = path
            else:
                options["directories"].append(path)

    def private(sub, dest):
        return dict(name=oci.CHECKOUT, mountPath=dest, subPath=sub, readOnly=True)

    mounts.append(private("revision", "/kl-revision"))
    if developer:
        mounts.append(private("base.pack", "/tmp/base.pack"))
        for path in options["files"].values():
            mounts.append(private("work/" + path, "/work/" + path))
        options["parents"] = sorted(
            {
                str(PurePosixPath(m["mountPath"]).relative_to("/work").parent)
                for m in mounts
                if m["mountPath"].startswith("/work/")
            }
        )
    else:
        mounts.insert(0, private("work", "/work"))
        mounts.append(private("base", "/base"))
        mounts.append(private("baseline", "/kl-base"))
        mounts.extend(
            dict(m, mountPath="/base/" + m["mountPath"].removeprefix("/work/"))
            for m in list(mounts)
            if m["subPath"].startswith("deps/")
        )
    settings = [name, projection.inputs.image, projection.project.pod_check.run_uid, options, mounts]
    key = hashlib.sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest()[:32]
    return key, mounts, options


def objects(path, sha):
    # A tree walk, never a revision range. Both endpoints may be shallow or unrelated.
    ids = repo.git(path, "rev-list", "--objects", "--no-object-names", sha + "^{tree}").splitlines()
    return [sha, *ids]


def layer(source, sha, previous, directory, archive, uid):
    if repo.revision(source) != sha:
        raise ValueError("源码提交已变化")
    bare = directory / "repo.git"
    repo.git(
        directory,
        "init",
        "--bare",
        "--template=",
        "-q",
        "--object-format=" + repo.git(source, "rev-parse", "--show-object-format"),
        bare,
    )
    # Git writes the pack and its matching index. Parent objects remain in lower layers.
    have = set(objects(*previous)) if previous else set()
    new = [oid for oid in objects(source, sha) if oid not in have]
    pack = bare / "objects/pack"
    digest = repo.git(source, "pack-objects", pack / "pack", data=("\n".join(new) + "\n").encode())
    if (pack / f"pack-{digest}.pack").stat().st_size > repo.MAX_PACK_BYTES:
        raise ValueError("远程开发基线包超过 64 MiB")
    (bare / "HEAD").write_text(sha + "\n")
    (bare / "shallow").write_text(sha + "\n")
    bundle = directory / "git.tar.gz"
    digest = archive(bundle, [("repo.git", bare)], image_uid=uid)
    return bundle, dict(layer="sha256:" + digest, objects=len(new), bytes=bundle.stat().st_size)


def ancestor(history_repo, sha, tags, prefix):
    published = {tag.removeprefix(prefix) for tag in tags if tag.startswith(prefix)}
    if published:
        history = repo.git(history_repo, "rev-list", "--first-parent", sha)
        return next((ref for ref in history.splitlines()[1:] if ref in published), None)


async def publish(projection, label, archive):
    channel = projection.inputs.image_inputs
    source = projection.sources[label]
    sha = projection.revisions[label]
    baseline = projection.revisions["baseline"]
    scope = [str(projection.project.repo.resolve()), channel.base, projection.project.pod_check.run_uid]
    key = hashlib.sha256(json.dumps(scope).encode()).hexdigest()[:24]
    prefix = f"git-v1-{key}-"
    tag = prefix + sha
    if label != "baseline":
        # A fork can only extend its own pinned base and can never seed a later run.
        tag = f"check-v1-{key}-{baseline[:24]}-{sha}"
    uri = channel.publisher + ":" + tag
    # Resolve each tag once per run, including when another controller publishes concurrently.
    digest = projection.git_images.get(tag)
    if digest is None:
        digest = await oci.crane(channel, "digest", uri, missing=True)
    info = dict(revision=sha, source_key=tag, cache_hit=bool(digest), bytes=0)
    if digest:
        projection.git_images[tag] = digest
        return digest, info
    parent = channel.base
    previous = None
    if label != "baseline":
        parent, dependency = await publish(projection, "baseline", archive)
        previous = (projection.base, baseline)
        if dependency["bytes"]:
            info["base_publication"] = dependency
    else:
        tags = await oci.crane(channel, "ls", channel.publisher)
        history_repo = projection.git_history
        ref = await asyncio.to_thread(ancestor, history_repo, sha, tags, prefix)
        if ref:
            found = await oci.crane(
                channel, "digest", channel.publisher + ":" + prefix + ref, missing=True
            )
            if found:
                manifest = await oci.crane(channel, "manifest", channel.publisher + "@" + found)
                if len(manifest["layers"]) < MAX_LAYERS:
                    parent, previous = found, (history_repo, ref)
    t = time.monotonic()
    with tempfile.TemporaryDirectory(dir=projection.root) as folder:
        bundle, details = await asyncio.to_thread(
            layer, source, sha, previous, Path(folder), archive, projection.project.pod_check.run_uid
        )
        packed = time.monotonic()
        digest = await oci.crane(
            channel, "append", "-b", channel.publisher + "@" + parent, "-f", str(bundle), "-t", uri
        )
        info.update(
            **details,
            previous=previous[1] if previous else None,
            pack_seconds=round(packed - t, 3),
            push_seconds=round(time.monotonic() - packed, 3),
        )
    projection.git_images[tag] = digest
    return digest, info


async def with_refs(projection, digest, archive):
    """Overlay this run's small files without changing the cached Git ancestry or dependency layer."""
    channel = projection.inputs.image_inputs
    files = [(f"refs/{k}", projection.project.resources[k]) for k in projection.ref_hashes]
    modes = [p.stat().st_mode for _, p in files]
    identity = json.dumps([digest, projection.ref_hashes, modes], sort_keys=True)
    tag = "refs-v1-" + hashlib.sha256(identity.encode()).hexdigest()
    uri = channel.publisher + ":" + tag
    pinned = projection.git_images.get(tag) or await oci.crane(channel, "digest", uri, missing=True)
    if not pinned:
        with tempfile.TemporaryDirectory(dir=projection.root) as folder:
            bundle = Path(folder) / "refs.tar.gz"
            await asyncio.to_thread(
                archive, bundle, files, image_uid=projection.project.pod_check.run_uid
            )
            pinned = await oci.crane(
                channel, "append", "-b", channel.publisher + "@" + digest, "-f", str(bundle), "-t", uri
            )
    projection.git_images[tag] = pinned
    return pinned


async def snapshot(
    projection, volumes, label, receipt, archive, node, *, checkout=None, allow_build=True
):
    start = time.monotonic()
    channel = projection.inputs.image_inputs
    name, mounts, options = layout(projection, developer=not label)
    label = label or "baseline"
    if projection.snapshot_roots[label] != projection.roots:
        raise ValueError("验收挂载目录已变化，请重新发布依赖")
    async with projection.publish_lock:
        digest, info = await publish(projection, label, archive)
        if projection.ref_hashes:
            digest = await with_refs(projection, digest, archive)
            info["ref_sha256"] = projection.ref_hashes
        build = None
        if projection.inputs.baseline and allow_build:
            build = await baseline.resolve(projection, label, checkout=checkout)
    reference = channel.reader + "@" + digest
    if receipt is not None:
        receipt["local_inputs"] = dict(
            **info,
            image=reference,
            cache_sha256=channel.cache_sha256,
            seconds=round(time.monotonic() - start, 3),
        )
        if projection.inputs.baseline:
            receipt["local_inputs"]["build_image"] = build.reference if build else None
            receipt["local_inputs"]["build_revision"] = build.revision if build else None
    compiler = None
    if options.get("node_ccache"):
        developer = options["developer"]
        target = projection.revisions[label]
        # Development can edit immediately. The controlled builder needs the
        # compiler fallback only when there is no complete published build.
        if developer or (not build or build.revision != target):
            compiler = node_ccache.Cache(
                projection.ccache.name,
                "developer" if developer else "review",
                projection.project.pod_check.run_uid,
                "" if developer else target,
            )
    return oci.ImageInputs(
        oci.shared_volumes(projection, volumes),
        mounts,
        name,
        reference,
        projection.revisions[label],
        node,
        build=build,
        compiler=compiler,
        checkout_revision=checkout[1] if checkout else "",
        baseline=projection.revisions["baseline"]
        if any(m["mountPath"] == "/base" for m in mounts)
        else "",
    )
