"""Read-only project inputs. Only explicit subpaths of the operator's PVC enter a sandbox."""

import asyncio
import hashlib
import json
import os
import shutil
from collections import Counter
from pathlib import Path

from . import check_cache, oci, repo, sources, timings
from .config import CacheRelease


def _link(src, dst):
    # Hard links may only be exported through read-only mounts. Do not copy Git LFS into every Pod.
    os.link(src, dst, follow_symlinks=False)


def _roots(files, selected):
    """Coalesce a directory only when every file in it is an immutable input."""
    writable = {p for f in files - selected for p in f.parents}
    roots = set()
    for file in selected:
        root = file
        while root.parent != Path(".") and root.parent not in writable:
            root = root.parent
        roots.add(root)
    return sorted(roots)


def shared_volumes(project):
    # Attach only the selected directories. The control plane never opens a host path.
    return [
        dict(
            name=f"share-{i}",
            pvc=dict(claimName=ref.claim, createIfNotExists=False),
            subPath=ref.subpath,
            mountPath=project.target(key),
            readOnly=True,
        )
        for i, (key, ref) in enumerate(project.shared.items())
    ]


class Projection:
    def __init__(self, project, directory, base, mounts, *, layout_only=False):
        if not layout_only and any(
            m.ref and k not in project.revisions for k, m in project.mounts.items()
        ):
            project = sources.pin(project, directory)
        self.project = project
        self.inputs = project.inputs
        self._costs = {}
        if not layout_only and project.pod_check and project.pod_check.test_timings:
            self.test_costs(project.pod_check)
        self.direct = {}
        for key, path in project.resources.items():
            if key in project.revisions or (key in project.mounts and project.mounts[key].ref):
                continue
            export = self.inputs.export_for(path)
            if export in self.inputs.export_claims:
                if key in self.inputs.frozen_refs:
                    raise ValueError("独立共享卷不可覆盖已固定的文件")
                relative = path.relative_to(self.inputs.exports[export])
                if ".." in relative.parts:
                    raise ValueError("共享卷子路径不能越界")
                self.direct[key] = (
                    self.inputs.export_claims[export],
                    str(relative) if relative.parts else "",
                )
        self.root = self.inputs.staging / directory.name
        self.results = check_cache.Results(self.root)
        self.base = base
        self.git_history = project.repo
        self.mounts = {Path(rel): Path(src) for rel, src in mounts.items()}
        self.lfs = {rel: src.name for rel, src in self.mounts.items() if src.is_file()}
        self.modules = {rel: repo.revision(src) for rel, src in self.mounts.items() if src.is_dir()}
        self.cache = None
        if self.inputs.node_cache:
            self.cache = CacheRelease.model_validate_json(self.inputs.node_cache.read_bytes())
            if not set(self.cache.resources) <= set(project.resources).union(project.excluded):
                raise ValueError("节点缓存引用了未授权的资料")
            # Never expose the whole layer. Select only the original, still authorized inputs.
            self.cache = self.cache.model_copy(
                update={
                    "resources": [
                        k
                        for k in self.cache.resources
                        if k in project.resources and k not in project.external and k not in self.direct
                    ]
                }
            )
            if self.cache.dependencies != self.dependency_key():
                raise ValueError("子模块或 LFS 已变化，请重新发布节点缓存")
        self.snapshot_roots = {}
        self.revisions = {}
        self.sources = {}
        self.git_cache = bool(
            self.cache and self.inputs.image_inputs and self.inputs.image_inputs.git_cache
        )
        self.ref_hashes = {}
        if self.inputs.frozen_refs:
            self.freeze_refs(directory)
        self.publish_lock = asyncio.Lock()
        self.git_images = {}
        self.build_profile = None
        self.source_slots = {}
        self.source_uploads = Counter()
        self.active_nodes = Counter()
        self.ccache = None
        if ref := self.inputs.ccache_ref:
            # Only this repository, trust ref and toolchain release share entries.
            scope = [
                str(project.repo.resolve()),
                ref,
                project.pod_check.image,
                self.cache and self.cache.sha256,
            ]
            key = hashlib.sha256(json.dumps(scope).encode()).hexdigest()
            self.ccache = self.inputs.staging / "ccache" / key
            self.ccache.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.root.mkdir(mode=0o700)
        try:
            # Publishing admission rules needs the mount layout, not a copy of every data set.
            self.paths = {} if layout_only else self.resources()
            self.staged_paths = {path for key, path in self.paths.items() if key not in self.direct}
            self.roots = []
            self.snapshot(base, "baseline")
        except BaseException:
            self.close()
            raise

    def close(self):
        shutil.rmtree(self.root)

    def test_costs(self, check):
        """Keep test ordering stable while parallel checks publish timings for future rounds."""
        key = timings.scope(self, check)
        if key not in self._costs:
            self._costs[key] = json.dumps(timings.history(key), sort_keys=True).encode()
        return self._costs[key]

    def freeze_refs(self, directory):
        """Read each operator file once. Both local mounts and OCI layers use these bytes."""
        frozen = directory / "frozen-refs"
        frozen.mkdir(mode=0o700, parents=True)
        resources = self.project.resources.copy()
        for key in sorted(set(self.inputs.frozen_refs)):
            src = resources[key]
            if not self.git_cache or key not in self.cache.resources or not src.is_file():
                raise ValueError(f"需要已发布为镜像文件的资料 {key}")
            data = src.read_bytes()
            dst = frozen / key
            dst.write_bytes(data)
            dst.chmod(0o555 if os.access(src, os.X_OK) else 0o444)
            resources[key] = dst
            self.ref_hashes[key] = hashlib.sha256(data).hexdigest()
        self.project = self.project.model_copy(update={"resources": resources})

    def resources(self):
        paths = {}
        for key, path in self.project.resources.items():
            if key in self.direct:
                paths[key] = self.direct[key][1]
                continue
            if key in self.project.revisions:
                paths[key] = "inputs/" + path.relative_to(self.inputs.staging).as_posix()
                continue
            if key not in self.project.external and key not in self.ref_hashes:
                paths[key] = "refs/" + key
                continue
            if key in self.project.external:
                if name := self.inputs.export_for(path):
                    base = self.inputs.exports[name]
                    paths[key] = (Path("refs") / name / path.relative_to(base)).as_posix()
                    continue
            target = self.root / "mounts" / key
            if target.is_relative_to(path):
                raise ValueError("不能挂载包含输入暂存区的目录")
            target.parent.mkdir(exist_ok=True)
            if path.is_dir():
                shutil.copytree(path, target, symlinks=True, ignore=shutil.ignore_patterns(".git"))
            else:
                shutil.copy2(path, target)
            paths[key] = "inputs/" + target.relative_to(self.inputs.staging).as_posix()
        return paths

    def pinned_paths(self):
        files = {
            path: digest
            for key, digest in self.ref_hashes.items()
            for path in (self.project.target(key), self.inputs.aliases.get(key))
            if path
        }
        for name, commit in self.project.revisions.items():
            # Both Pod roles verify the detached HEAD from the actual mount.
            digest = hashlib.sha256((commit + "\n").encode()).hexdigest()
            for path in (self.project.target(name), self.inputs.aliases.get(name)):
                if path:
                    files[path + "/.git/HEAD"] = digest
        return files

    def snapshot(self, source, label):
        # source is a fresh private checkout, never the developer's original working tree.
        revision = repo.revision(source)
        target = self.root / label
        target.mkdir()
        files = {
            Path(name)
            for name in repo.git(source, "ls-tree", "-rz", "--name-only", revision).split("\0")
            if name
        }
        self.snapshot_roots[label] = _roots(files, set(self.lfs)) + sorted(files & self.modules.keys())
        if source == self.base:
            self.roots = self.snapshot_roots[label]
        elif repo.git(source, "status", "--porcelain", "--untracked-files=all"):
            raise ValueError("Pod 候选快照有未提交改动")
        self.revisions[label] = revision
        self.sources[label] = source
        if self.git_cache:
            # The trusted init container materializes this commit on the selected node.
            # Still reject aliases shadowing a tracked path or traversing a symlink.
            for mount in self.inputs.aliases.values():
                if mount.startswith("/work/"):
                    p = source / mount.removeprefix("/work/")
                    if p.resolve() != p or p.exists() or p.is_symlink():
                        raise ValueError("资料挂载不能遮盖已跟踪文件")
            return
        for name in sorted(files):
            dest = target / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            if name in self.modules:
                shutil.copytree(self.mounts[name], dest, symlinks=True, copy_function=_link)
            elif name in self.lfs:
                _link(self.mounts[name], dest)
            else:
                _link(source / name, dest)
        # The container runtime needs mountpoints inside a read-only checkout.
        for key, mount in self.inputs.aliases.items():
            if mount.startswith("/work/"):
                p = target / mount.removeprefix("/work/")
                if p.resolve() != p or p.exists() or p.is_symlink():
                    raise ValueError("资料挂载不能遮盖已跟踪文件")
                p.parent.mkdir(parents=True, exist_ok=True)
                if self.project.resources[key].is_dir():
                    p.mkdir()
                else:
                    p.touch()

    def source_key(self, label):
        # A re-checkout changes tar timestamps. Identify the immutable input before packing.
        spec = dict(
            version=1,
            repository=str(self.project.repo.resolve()),
            revision=self.revisions[label or "baseline"],
            kind="snapshot" if label else "pack",
            release=self.cache.model_dump(),
            aliases=self.inputs.aliases,
            roots=list(map(str, self.snapshot_roots[label or "baseline"])),
        )
        return hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()

    def development(self, pack):
        if self.git_cache:
            return self._volumes(self._refs()) + shared_volumes(self.project)
        _link(pack, self.root / "base.pack")
        entries = self._refs()
        entries.append(("inputs/" + self.root.name + "/base.pack", "/tmp/base.pack"))
        entries.extend((f"inputs/{self.root.name}/baseline/{p}", "/work/" + str(p)) for p in self.roots)
        return self._volumes(entries) + shared_volumes(self.project)

    def verification(self, source, label):
        if source == self.base:
            label = "baseline"
        else:
            self.snapshot(source, label)
        entries = [(f"inputs/{self.root.name}/{label}", "/work"), *self._refs()]
        return self._volumes(entries) + shared_volumes(self.project)

    def _refs(self):
        entries = [(sub, self.project.target(k)) for k, sub in self.paths.items()]
        for key, path in self.inputs.aliases.items():
            if self.git_cache and key in self.ref_hashes:
                # This frozen file is also materialized by the checkout init container.
                entries.append(("refs/" + key, path))
            else:
                entries.append((self.paths[key], path))
        if self.ccache:
            entries.append((f"inputs/ccache/{self.ccache.name}", "/kl-ccache"))
        return entries

    def _volumes(self, entries):
        claims = {
            mount: claim
            for key, (claim, _) in self.direct.items()
            for mount in (self.project.target(key), self.inputs.aliases.get(key))
            if mount
        }
        return [
            dict(
                name=f"input-{i}",
                pvc=dict(claimName=claims.get(mount, self.inputs.claim), createIfNotExists=False),
                subPath=sub,
                mountPath=mount,
                readOnly=True,
            )
            for i, (sub, mount) in enumerate(entries)
        ]

    def shared_manifest(self):
        # Both project probes and trusted tests resolve samples inside the same subtree.
        return {
            name: dict(target=self.project.target(name), subpath=ref.subpath, claim=ref.claim)
            for name, ref in self.project.shared.items()
        }

    @property
    def fixed_dependencies(self):
        # Projection has already matched all gitlinks and LFS object IDs to the
        # release. Only the Git image layout uses that release for both Pod roles.
        return bool(self.git_cache and self.cache.sha256 == self.inputs.image_inputs.cache_sha256)

    def manifest(self, volumes):
        # Runtime mounts are independent of the cached source and dependency layers.
        return json.dumps(
            dict(
                **({"mounts": self.project.mount_manifest()} if volumes else {}),
                **({"shared": shared} if volumes and (shared := self.shared_manifest()) else {}),
                **({"refs": files} if volumes and (files := self.pinned_paths()) else {}),
                **(
                    {"dependency_image": self.inputs.image_inputs.base}
                    if volumes
                    and self.fixed_dependencies
                    and all(
                        any(
                            v.get("subPath") == f"deps/{p}"
                            and v["mountPath"] == f"/work/{p}"
                            and v.get("readOnly")
                            and v.get("name") == oci.VOLUME
                            for v in volumes
                        )
                        for p in self.roots
                    )
                    else {}
                ),
                paths=[v["mountPath"] for v in volumes],
                modules={str(p): sha for p, sha in self.modules.items()},
                lfs={str(p): key for p, key in self.lfs.items()},
            )
        ).encode()

    def dependency_key(self):
        return hashlib.sha256(self.manifest([])).hexdigest()

    def summary(self, volumes):
        return dict(
            **({"reference_revisions": self.project.revisions} if self.project.revisions else {}),
            **({"ref_sha256": self.ref_hashes} if self.ref_hashes else {}),
            **({"cache_sha256": self.cache.sha256} if self.cache else {}),
            submodules=len(self.modules),
            lfs=len(self.lfs),
            bytes=sum(self.mounts[name].stat().st_size for name in self.lfs),
            manifest_sha256=hashlib.sha256(self.manifest(volumes)).hexdigest(),
        )


# Run in the clean Pod before starting the Codex endpoint.
VERIFY = """import hashlib, json, os, subprocess, pathlib, errno
data = json.load(open('/tmp/lab-inputs.json'))
for share in data.get('shared', {}).values():
    with os.scandir(share['target']) as entries:
        next(entries, None)
for path, expected in data.get('refs', {}).items():
    if hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest() != expected:
        raise RuntimeError(f'wrong reference file {path}')
for item in data['paths']:
    p=pathlib.Path(item)
    if not (os.statvfs(p).f_flag & os.ST_RDONLY):
        raise RuntimeError(f'writable input {p}')
    if p.is_dir():
        try:
            (p/'.kernel-lab-write-probe').open('xb')
        except OSError as e:
            if e.errno != errno.EROFS: raise
        else: raise RuntimeError(f'write probe succeeded at {p}')
for name,expected in data['modules'].items():
    actual=subprocess.check_output(['git','-C',name,'rev-parse','HEAD'],text=True).strip()
    if actual != expected: raise RuntimeError(f'wrong gitlink {name}')
for name,expected in data['lfs'].items():
    if data.get('dependency_image'):
        if not pathlib.Path(name).is_file(): raise RuntimeError(f'missing LFS file {name}')
        continue
    with open(name,'rb') as stream:
        if hashlib.file_digest(stream,'sha256').hexdigest()!=expected:
            raise RuntimeError(f'wrong LFS content {name}')
"""
