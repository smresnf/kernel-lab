"""Render the approved project inputs as read-only Docker Compose mounts."""

import argparse
import json
import re
import tomllib
from pathlib import Path


def mounts(config, name):
    settings = tomllib.loads(config.read_text())
    project = settings.get("repositories", {}).get(name) or settings["projects"][name]
    sources = {f"refs/{k}": v for k, v in project["resources"].items()}
    sources["inputs"] = project["inputs"]["staging"]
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
                target="/srv/zm/" + label,
                read_only=True,
                bind={"create_host_path": False},
            )
        )
    return {"services": {"shares": {"volumes": result}}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("config", type=Path)
    parser.add_argument("project")
    args = parser.parse_args()
    print(json.dumps(mounts(args.config, args.project), indent=2))
