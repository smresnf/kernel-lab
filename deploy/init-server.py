"""Initialize the demo only on first install. No project input is transferred."""

import json
import sys
import tomllib
from pathlib import Path

from kernel_lab.config import Settings


def initialize(mode: str, image_version: str, executor_image: str = "") -> None:
    examples = Path(__file__).resolve().parents[1] / "examples"
    config = Path.home() / ".config/kernel-lab/config.toml"
    raw = (examples / "config.toml").read_text()
    if executor_image and mode == "local":
        raise ValueError("独立 Pod 需要 K3s")
    if mode != "local":
        raw = raw.replace("[projects.vector]\n", "[projects.vector]\nuse_pool = true\n")
        image = "docker.io/library/gcc:14-bookworm"
        if mode == "new" and image_version:
            image = f"localhost/kernel-lab-cxx:{image_version}"
        raw += "\n" + (examples / "opensandbox.toml").read_text().replace(
            "localhost/kernel-lab-cxx:1", image
        )
        if executor_image:
            template = (examples / "executor.toml").read_text()
            default_image = tomllib.loads(template)["executor"]["image"]
            raw += "\n" + template.replace(json.dumps(default_image), json.dumps(executor_image))
    raw = raw.replace("/home/USER", json.dumps(str(Path.home()), ensure_ascii=False)[1:-1])
    Settings.model_validate(tomllib.loads(raw))
    with config.open("x") as file:
        file.write(raw)


if __name__ == "__main__":
    initialize(*sys.argv[1:])
