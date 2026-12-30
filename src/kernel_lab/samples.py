"""Small input references only. Run the same stdlib code in each isolated Pod."""

import hashlib
import json
import os
import shlex
import stat
import sys
import zipfile
from pathlib import Path

LIMIT = 64 * 1024
MAX_COUNT = 128
MAX_BYTES = 1024**3


def encode(entries):
    data = json.dumps(entries, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()
    if len(data) > LIMIT or len(entries) > MAX_COUNT:
        raise ValueError("样本清单过大")
    return data


def combine(*lists):
    """Keep distinct import options but never silently re-pin an inherited file."""
    seen = {}
    entries = {}
    for items in lists:
        for item in items:
            key = item["resource"], item["path"], item.get("member")
            if seen.setdefault(key, item["sha256"]) != item["sha256"]:
                raise ValueError("同一样本的内容摘要已变化")
            entries[encode([item])] = item
    result = list(entries.values())
    encode(result)
    return result


def relative(name):
    if (
        not isinstance(name, str)
        or not name.isprintable()
        or "\\" in name
        or ":" in name.split("/")[0]
        or any(p in ("", ".", "..") for p in name.split("/"))
    ):
        raise ValueError("样本路径必须是相对于只读资源的路径")
    return name


def regular(root, name):
    # Descend via descriptors so even concurrently replaced links cannot escape the mount.
    directory = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    *parents, leaf = relative(name).split("/")
    fd = os.open(root, directory)
    try:
        for part in parents:
            child = os.open(part, directory, dir_fd=fd)
            os.close(fd)
            fd = child
        handle = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    finally:
        os.close(fd)
    if not stat.S_ISREG(os.fstat(handle).st_mode):
        os.close(handle)
        raise ValueError("需要普通文件")
    return os.fdopen(handle, "rb")


def digest(stream, size):
    if size > MAX_BYTES:
        raise ValueError("单个样本超过 1 GiB")
    sha = hashlib.sha256()
    total = 0
    while block := stream.read(1024**2):
        total += len(block)
        if total > size:
            raise ValueError("样本大小已变化")
        sha.update(block)
    if total != size:
        raise ValueError("样本不完整")
    return sha.hexdigest()


def contents(stream, members):
    """Read a large remote ZIP directory once, even for samples using different options."""
    if None in members:
        yield None, stream, os.fstat(stream.fileno()).st_size
    if not members - {None}:
        return
    with zipfile.ZipFile(stream) as archive:
        matches = [m for m in archive.infolist() if m.orig_filename in members]
        if len(matches) != len(members - {None}) or {m.orig_filename for m in matches} != members - {
            None
        }:
            raise ValueError("ZIP 样本必须唯一且为普通文件")
        for info in matches:
            if stat.S_IFMT(info.external_attr >> 16) not in (0, stat.S_IFREG):
                raise ValueError("ZIP 样本必须为普通文件")
            with archive.open(info) as data:
                yield info.orig_filename, data, info.file_size


def fingerprints(stream, members):
    for member, data, size in contents(stream, members):
        yield member, digest(data, size)


def pin(items, mounts):
    if not isinstance(items, list) or len(items) > MAX_COUNT:
        raise ValueError("样本清单应为最多 128 条的数组")
    shared = [k for k, v in mounts.items() if "subpath" in v]
    defaults = shared or list(mounts)
    result = []
    files = {}
    for item in items:
        if not isinstance(item, dict) or item.keys() - {
            "path",
            "member",
            "resource",
            "purpose",
            "options",
            "sha256",
        }:
            raise ValueError("样本字段非法")
        resource = item.get("resource", defaults[0] if len(defaults) == 1 else None)
        if resource not in mounts:
            raise ValueError("请用 resource 指明项目挂载的资源 ID")
        name = relative(item.get("path"))
        member = relative(item["member"]) if "member" in item else None
        purpose = item.get("purpose")
        options = item.get("options", {})
        if not isinstance(purpose, str) or not purpose.strip() or not isinstance(options, dict):
            raise ValueError("需要样本用途和 JSON 对象形式的选项")
        entry = dict(item, resource=resource, options=options)
        files.setdefault((resource, name), {}).setdefault(member, []).append(entry)
        result.append(entry)
    for (resource, name), members in files.items():
        with regular(mounts[resource]["target"], name) as stream:
            if not os.fstatvfs(stream.fileno()).f_flag & os.ST_RDONLY:
                raise ValueError("样本必须来自只读挂载")
            for member, sha in fingerprints(stream, set(members)):
                for entry in members[member]:
                    if entry.setdefault("sha256", sha) != sha:
                        raise ValueError(f"样本内容与提交时不一致 {resource}/{name}")
    return combine(result)


def load(directory):
    with regular(directory, "samples.json") as stream:
        data = stream.read(LIMIT + 1)
        if len(data) > LIMIT:
            raise ValueError("样本清单超过 64 KiB")
        return json.loads(data)


def command(mounts=None):
    # The control plane has no access to the remote files. Never interpolate sample data in shell.
    args = shlex.quote(json.dumps(mounts)) if mounts is not None else ""
    return f"python3 -I - {args} <<'KL_SAMPLES'\n{Path(__file__).read_text()}\nKL_SAMPLES\n"


if __name__ == "__main__":
    if len(sys.argv) == 2:
        chosen = load("/out") if os.path.lexists("/out/samples.json") else []
        sys.stdout.buffer.write(encode(pin(chosen, json.loads(sys.argv[1]))))
    else:
        saved = load("/tests")
        if saved != pin(saved, json.loads(Path("/tests/mounts.json").read_bytes())):
            raise ValueError("样本清单缺少固定摘要")
