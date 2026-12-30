"""Offline tools. Never import the service, allocate a sandbox or update a run."""

import hashlib
import json
from pathlib import Path


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()


def digest(value):
    return hashlib.sha256(encode(value)).hexdigest()


def save(path, value):
    with Path(path).open("xb") as stream:
        stream.write(encode(value) + b"\n")


def unique(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("JSON 中存在重复键")
    return data


def read(path):
    return json.loads(Path(path).read_bytes(), object_pairs_hook=unique)
