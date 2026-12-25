"""Read a small, bounded node snapshot through the configured Kubernetes client."""

import asyncio
import json
import re
import subprocess
import time
from collections import Counter

from .config import Settings, state_dir

UNITS = {
    "n": 1e-9,
    "u": 1e-6,
    "m": 1e-3,
    "": 1,
    "k": 1000,
    "M": 1e6,
    "G": 1e9,
    "T": 1e12,
    "Ki": 1024,
    "Mi": 1024**2,
    "Gi": 1024**3,
    "Ti": 1024**4,
}


def quantity(value):
    match = re.fullmatch(r"(\d+(?:\.\d+)?)([A-Za-z]*)", str(value))
    if not match or match[2] not in UNITS:
        return None
    return float(match[1]) * UNITS[match[2]]


def snapshot(nodes, metrics, pods):
    # Do not expose API responses, node annotations, or Pod specifications to the browser.
    usage = {m["metadata"]["name"]: m.get("usage", {}) for m in metrics or []}
    running = Counter(p["spec"].get("nodeName") for p in pods or [] if p["status"]["phase"] == "Running")
    pending = sum(p["status"]["phase"] == "Pending" for p in pods or [])
    result = []
    for node in nodes:
        name = node["metadata"]["name"]
        status = node["status"]
        capacity = status.get("allocatable", {})
        info = status.get("nodeInfo", {})
        ready = next(
            (c["status"] for c in status.get("conditions", []) if c["type"] == "Ready"), "Unknown"
        )
        used = usage.get(name, {})
        result.append(
            dict(
                name=name,
                ready=ready,
                cordoned=node.get("spec", {}).get("unschedulable", False),
                os=info.get("osImage"),
                version=info.get("kubeletVersion"),
                cpu=quantity(capacity.get("cpu")),
                memory=quantity(capacity.get("memory")),
                cpu_used=quantity(used.get("cpu")),
                memory_used=quantity(used.get("memory")),
                running=running[name] if pods is not None else None,
            )
        )
    return dict(
        state="connected",
        nodes=sorted(result, key=lambda n: n["name"]),
        pending=pending if pods is not None else None,
        observed=time.time(),
    )


class Monitor:
    def __init__(self, settings: Settings):
        self.client = None
        if settings.executor:
            e = settings.executor
            self.client = (e.kubectl, e.kubeconfig, e.namespace)
        elif settings.pool:
            # The native installer also provisions kubectl for the pool-only demo.
            binary = state_dir() / "server/bin/kubectl"
            config = settings.pool.key_file.parent / "k3s"
            if binary.is_file() and config.is_file():
                self.client = (binary, config, "opensandbox")
        self.lock = asyncio.Lock()
        self.expires = 0
        self.data = {}

    def read(self, *args):
        binary, config, _ = self.client
        try:
            raw = subprocess.check_output(
                [str(binary), "--kubeconfig", str(config), "--request-timeout=5s", "get", *args],
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                timeout=7,
            )
            return json.loads(raw)["items"]
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
            return None

    async def get(self):
        if not self.client:
            return {"state": "unconfigured", "nodes": []}
        async with self.lock:
            if time.monotonic() < self.expires:
                return self.data
            nodes, metrics, pods = await asyncio.gather(
                asyncio.to_thread(self.read, "nodes", "-o", "json"),
                asyncio.to_thread(self.read, "--raw=/apis/metrics.k8s.io/v1beta1/nodes"),
                asyncio.to_thread(
                    self.read,
                    "pods",
                    "--namespace",
                    self.client[2],
                    "-l",
                    "opensandbox.io/id",
                    "-o",
                    "json",
                ),
            )
            self.data = (
                snapshot(nodes, metrics, pods)
                if nodes is not None
                else {"state": "unavailable", "nodes": []}
            )
            self.expires = time.monotonic() + 10
            return self.data
