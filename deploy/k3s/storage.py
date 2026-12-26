"""Bind an operator-approved SMB service to a dedicated, immutable, read-only CSI volume."""

import argparse
import ipaddress
import json
import re
import subprocess
from pathlib import Path

NETWORK = ipaddress.ip_network("10.85.35.0/24")
LABEL = "kernel-lab.dev/storage"


def manifests(address, share, claim, namespace="opensandbox", *, node_label="", directory=""):
    ip = ipaddress.ip_address(address)
    if ip not in NETWORK.hosts():
        raise ValueError("Expected a klwg peer or server IP")
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,47}[a-z0-9])?", claim) or not re.fullmatch(
        r"[a-zA-Z0-9_-]{1,64}", share
    ):
        raise ValueError("Invalid share or claim")
    common = dict(storageClassName="", accessModes=["ReadOnlyMany"])
    name = "kl-share-" + claim
    metadata = dict(name=name, labels={LABEL: claim})
    # Operator-facing labels. The source of a mount always comes from CSI.
    if node_label or directory:
        if node_label and not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,62}", node_label):
            raise ValueError("Invalid storage node label")
        if len(directory) > 512 or re.search(r"[\x00-\x1f\x7f]", directory):
            raise ValueError("Invalid directory label")
        metadata["annotations"] = {
            f"kernel-lab.dev/{key}": value
            for key, value in (("node", node_label), ("directory", directory))
            if value
        }
    pvc = dict(name=claim, namespace=namespace)
    pv = dict(
        apiVersion="v1",
        kind="PersistentVolume",
        metadata=metadata,
        spec=dict(
            **common,
            capacity={"storage": "1Gi"},
            persistentVolumeReclaimPolicy="Retain",
            claimRef=pvc,
            mountOptions=[
                "ro",
                "vers=3.1.1",
                "seal",
                "nodev",
                "nosuid",
                "noexec",
                "cache=strict",
                "file_mode=0444",
                "dir_mode=0555",
                "nosharesock",
            ],
            csi=dict(
                driver="smb.csi.k8s.io",
                volumeHandle=name,
                readOnly=True,
                volumeAttributes={"source": f"//{ip}/{share}"},
                nodeStageSecretRef=dict(name=name, namespace=namespace),
            ),
        ),
    )
    volume = dict(
        apiVersion="v1",
        kind="PersistentVolumeClaim",
        metadata=dict(**pvc, labels={LABEL: claim}),
        spec=dict(**common, volumeName=name, resources={"requests": {"storage": "1Gi"}}),
    )
    return pv, volume


def run(*args, data=None):
    return subprocess.check_output(["kubectl", "--request-timeout=30s", *args], input=data, timeout=45)


def register(node, share, claim, credentials, check, node_label="", directory=""):
    if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,62}", node):
        raise ValueError("Expected a K3s node name or WireGuard IP")
    if not node.startswith("10.85.35."):
        node_label = node_label or node
        node = run(
            "get", "node", node, "-o", 'jsonpath={.status.addresses[?(@.type=="InternalIP")].address}'
        ).decode()
    pv, pvc = manifests(node, share, claim, node_label=node_label, directory=directory)
    if (
        credentials.is_symlink()
        or not credentials.is_file()
        or credentials.stat().st_mode & 0o077
        or credentials.owner() != Path.home().owner()
    ):
        raise ValueError("Use a private credentials file owned by the operator (chmod 600)")
    entries = dict(line.split("=", 1) for line in credentials.read_text().splitlines())
    if entries.keys() != {"username", "password"} or not all(entries.values()):
        raise ValueError("Expected username= and password= on separate lines")
    name = pv["metadata"]["name"]
    namespace = pvc["metadata"]["namespace"]
    run("get", "csidriver", "smb.csi.k8s.io", "-o", "name")
    targets = (("pv", name), ("pvc", claim), ("secret", name))
    for kind, key in targets:
        label = run(
            "-n",
            namespace,
            "get",
            kind,
            key,
            "--ignore-not-found",
            "-o",
            r"jsonpath={.metadata.name}:{.metadata.labels.kernel-lab\.dev/storage}",
        ).decode()
        if label and label != f"{key}:{claim}":
            raise ValueError(f"Refusing to replace unmanaged {kind}/{key}")
    existing = run(
        "get", "pv", name, "--ignore-not-found", "-o", "jsonpath={.spec.csi.volumeAttributes.source}"
    ).decode()
    source = pv["spec"]["csi"]["volumeAttributes"]["source"]
    if existing and source != existing:
        raise ValueError("Use a new claim to change a storage source")
    secret = json.loads(
        run(
            "-n",
            namespace,
            "create",
            "secret",
            "generic",
            name,
            f"--from-env-file={credentials}",
            "--dry-run=client",
            "-o",
            "json",
        )
    )
    secret["metadata"]["labels"] = {LABEL: claim}
    secret["metadata"]["namespace"] = namespace
    for resource in (secret, pv, pvc):
        args = ["apply", "--server-side", "--field-manager=kernel-lab-storage", "-f", "-"]
        if check:
            args.append("--dry-run=server")
        try:
            subprocess.run(
                ["kubectl", "--request-timeout=30s", *args],
                check=True,
                input=json.dumps(resource).encode(),
                stderr=subprocess.PIPE,
                timeout=45,
            )
        except subprocess.CalledProcessError as exc:
            if resource is secret:
                raise ValueError("CSI credential registration failed") from None
            raise ValueError(exc.stderr.decode(errors="replace")[:400]) from None
    if not check:
        run(
            "-n",
            namespace,
            "wait",
            "--for=jsonpath={.status.phase}=Bound",
            f"pvc/{claim}",
            "--timeout=30s",
        )
        print(f"{source} -> {namespace}/{claim} (read-only)")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--node", required=True)
    parser.add_argument("--node-label", default="", help="Display name for a storage-only host")
    parser.add_argument("--directory", default="", help="Folder label shown by the project editor")
    parser.add_argument("--share", required=True)
    parser.add_argument("--claim", required=True)
    parser.add_argument("--credentials", type=Path, required=True)
    parser.add_argument("--check", action="store_true")
    try:
        register(**vars(parser.parse_args()))
    except ValueError as exc:
        parser.error(str(exc))
