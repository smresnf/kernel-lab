"""Check the configured read-only inputs and fixed Pod baseline without a model turn."""

import asyncio
import os
import secrets
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from kernel_lab import local_inputs, pods, repo, verification
from kernel_lab.config import Settings
from kernel_lab.inputs import Projection


async def main():
    config = Path(os.environ["KERNEL_LAB_PODS"])
    settings = Settings.load(config)
    project = settings.source(os.environ["KERNEL_LAB_PROJECT"])
    settings = settings.development_settings(project)
    sha = repo.revision(project.repo, project.reference)
    print(project.name, "baseline", sha)
    with TemporaryDirectory(dir=config.parent) as temp:
        root = Path(temp)
        base = root / "base"
        mounts = repo.prepare(project.repo, base, sha)
        repo.verify_inputs(base, mounts)
        pack = root / "base.pack"
        with closing(Projection(project, root, base, mounts)) as projection:
            if not projection.git_cache:
                repo.export_pack(base, sha, pack)
            async with (
                local_inputs.localize(
                    settings.executor, projection, projection.development(pack)
                ) as volumes,
                pods.allocate(settings, 300, volumes) as box,
            ):
                identity = box.info
                print("Developer", identity)
                await pods.prepare(box, identity, sha, pack, secrets.token_hex(32), projection, volumes)
                print("Verified inputs", identity["inputs"])
            async with local_inputs.localize(
                settings.executor, projection, projection.verification(base, "baseline")
            ) as volumes:
                result = await verification.run(
                    settings,
                    project.pod_check,
                    projection,
                    volumes,
                )
            print("Pod baseline", result["executor"]["uid"], result["exit"])
            print(result["output"][-1800:])
            if result["exit"] != 0:
                raise RuntimeError("Pod baseline failed")


if __name__ == "__main__":
    asyncio.run(main())
