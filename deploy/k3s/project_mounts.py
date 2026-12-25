"""Render an operator's read-only share, Kubernetes volumes and Compose overrides together."""

import argparse
import ipaddress
import json
import re
import tomllib
from pathlib import Path
from string import Template


def render(config, name, share, share_root, output, loader_image=None, storage_ip="10.85.35.1"):
    if ipaddress.ip_address(storage_ip) not in ipaddress.ip_network("10.85.35.0/24").hosts():
        raise ValueError("Expected a klwg address")
    settings = tomllib.loads(config.read_text())
    project = settings.get("repositories", {}).get(name) or settings["projects"][name]
    inputs = project["inputs"]
    claim = inputs["claim"]
    image = loader_image or inputs.get("image")
    root = Path(share_root)
    if (
        not re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,62}", claim)
        or not re.fullmatch(r"[a-zA-Z0-9_-]+", share)
        or not re.fullmatch(r"(?:/[a-zA-Z0-9._-]+)+", share_root)
        or ".." in root.parts
        or str(root) != share_root
        or not re.fullmatch(r"[a-zA-Z0-9./:@_-]+", image or "")
    ):
        raise ValueError("Check the claim, share, absolute share root and local loader image")
    sources = {f"refs/{k}": v for k, v in project.get("resources", {}).items()}
    direct = [Path(inputs["exports"][key]) for key in inputs.get("export_claims", {})]
    for key, value in inputs.get("exports", {}).items():
        label = f"refs/{key}"
        if sources.setdefault(label, value) != value:
            raise ValueError(f"Conflicting share for {key}")
    sources = {k: v for k, v in sources.items() if not any(Path(v).is_relative_to(p) for p in direct)}
    sources["inputs"] = inputs["staging"]
    result = []
    for label, path in sources.items():
        source = Path(path)
        if (
            not re.fullmatch(r"inputs|refs/[a-zA-Z0-9_-]+", label)
            or not source.is_absolute()
            or source.resolve(strict=True) != source
            or source in (Path("/"), Path.home())
        ):
            raise ValueError(f"Invalid mount for {label}")
        result.append(
            dict(
                type="bind",
                source=path,
                target=str(root / label),
                read_only=True,
                bind={"create_host_path": False},
            )
        )
    manifests = {"refs.yaml": json.dumps({"services": {"shares": {"volumes": result}}}, indent=2)}
    for filename in ("inputs.yaml", "registry.yaml", "smb.conf", "apparmor.yaml"):
        template = Template(Path(__file__).with_name(filename).read_text())
        manifests[filename] = template.substitute(
            share_root=share_root, share=share, claim=claim, loader_image=image, storage_ip=storage_ip
        )
    if output.resolve() == Path(__file__).resolve().parent:
        raise ValueError("Choose a separate deployment directory")
    output.mkdir(mode=0o700, parents=True, exist_ok=True)
    for filename, content in manifests.items():
        (output / filename).write_text(content)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("config", type=Path)
    parser.add_argument("name")
    parser.add_argument("--share", required=True)
    parser.add_argument("--share-root", required=True)
    parser.add_argument("--storage-ip", default="10.85.35.1", help="WireGuard IP of the staging host")
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--loader-image", help="Existing image on each AppArmor node")
    render(**vars(parser.parse_args()))
