"""Render the same approved layouts used when saving a project in the panel."""

import argparse
import json
from pathlib import Path

from kernel_lab.config import Settings
from kernel_lab.volume_policy import layouts


def render(args):
    settings = Settings.load(args.config)
    project = settings.source(args.project)
    print(
        json.dumps(
            layouts(
                project,
                args.revision,
                settings.executor.namespace if settings.executor else "opensandbox",
            ),
            indent=2,
        )
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("config", type=Path)
    parser.add_argument("project")
    parser.add_argument("revision")
    render(parser.parse_args())
