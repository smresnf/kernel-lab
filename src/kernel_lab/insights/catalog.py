"""Feature extraction belongs to the project. The index never substitutes for sample pinning."""

import hashlib
import json
import os
import tempfile
from pathlib import Path

from .. import samples
from . import encode, read
from .history import load_suite


def references(source, resource):
    if source.is_dir():
        cases = load_suite(source)[0]["cases"]
        entries = (e for case in cases.values() for e in case["samples"])
    else:
        entries = iter(read(source))
    seen = {}
    for item in entries:
        if item["resource"] != resource:
            continue
        ref = dict(
            resource=resource, path=samples.relative(item["path"]), options=item.get("options", {})
        )
        if not isinstance(ref["options"], dict):
            raise ValueError("无效的导入选项")
        if "member" in item:
            ref["member"] = samples.relative(item["member"])
        if "sha256" in item:
            ref["sha256"] = item["sha256"]
        key = encode({k: v for k, v in ref.items() if k != "sha256"})
        if key in seen and seen[key] != ref:
            raise ValueError("同路径出现多个版本，须分别索引")
        seen[key] = ref
    if not seen:
        raise ValueError("没有可用的样本")
    return [seen[k] for k in sorted(seen)]


def index(source, resource, root, output, *, extractor, analyze):
    """Compute labels and SHA on the very same bytes. Do not extract ZIP members onto disk."""
    entries = references(source, resource)
    with tempfile.NamedTemporaryFile(dir=output.parent) as temp:
        for ref in entries:
            with samples.regular(root, ref["path"]) as stream:
                for _, data, size in samples.contents(stream, {ref.get("member")}):
                    if size > samples.MAX_BYTES:
                        raise ValueError("样本过大")
                    with tempfile.SpooledTemporaryFile(max_size=8 * 1024**2) as snapshot:
                        fingerprint = hashlib.sha256()
                        while block := data.read(1024**2):
                            if snapshot.tell() + len(block) > size:
                                raise ValueError("样本大小已变化")
                            snapshot.write(block)
                            fingerprint.update(block)
                        if (
                            snapshot.tell() != size
                            or ref.setdefault("sha256", fingerprint.hexdigest())
                            != fingerprint.hexdigest()
                        ):
                            raise ValueError("样本内容与固定摘要不符")
                        snapshot.seek(0)
                        features = analyze(snapshot, ref["options"])
                    if not isinstance(features, dict) or not all(
                        isinstance(k, str) and k and type(n) is int and n >= 0
                        for k, n in features.items()
                    ):
                        raise ValueError("特征应为名称和非负计数")
                    entry = dict(sample=ref, bytes=size, extractor=extractor, features=features)
                    temp.write(encode(entry) + b"\n")
        temp.flush()
        os.link(temp.name, output)
    return dict(samples=len(entries), extractor=extractor, index=str(output))


def search(index, require=(), exclude=(), extractor=None):
    """An absent key is unknown. Explicit zero counts support negative controls."""
    with Path(index).open("rb") as stream:
        for line in stream:
            row = json.loads(line)
            if extractor and row["extractor"] != extractor:
                continue
            features = row["features"]
            if all(features.get(k, 0) > 0 for k in require) and all(
                features.get(k) == 0 for k in exclude
            ):
                yield row
