"""Initialize the demo only on first install. No project input is transferred."""

import json
import sys
import tomllib
from pathlib import Path

from kernel_lab.config import Settings


def initialize(mode: str) -> None:
    examples = Path(__file__).resolve().parents[1] / "examples"
    config = Path.home() / ".config/kernel-lab/config.toml"
    raw = (examples / "config.toml").read_text()
    if mode != "local":
        raw = raw.replace("[projects.vector]\n", "[projects.vector]\nuse_pool = true\n")
        image = "docker.io/library/gcc:14-bookworm"
        if mode == "new":
            with (examples.parent / "pyproject.toml").open("rb") as metadata:
                version = tomllib.load(metadata)["project"]["version"]
            image = f"localhost/kernel-lab-cxx:{version}"
        raw += "\n" + (examples / "opensandbox.toml").read_text().replace(
            "localhost/kernel-lab-cxx:1", image
        )
    raw = raw.replace("/home/USER", json.dumps(str(Path.home()), ensure_ascii=False)[1:-1])
    Settings.model_validate(tomllib.loads(raw))
    with config.open("x") as file:
        file.write(raw)


if __name__ == "__main__":
    initialize(sys.argv[1])
