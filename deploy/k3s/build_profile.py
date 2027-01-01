"""Export a portable build plan once. The publisher subsequently watches Git directly."""

import argparse
import json
import tempfile
from contextlib import closing
from pathlib import Path

from kernel_lab import baseline, delivery, repo
from kernel_lab.config import Settings
from kernel_lab.inputs import Projection
from kernel_lab.projects import Projects


def render(settings, project_id, history, state):
    p = Projects(settings, history).settings.projects[project_id]
    executor = settings.executor
    if not p.inputs or not p.inputs.baseline:
        raise ValueError("Missing build recipe")
    git = delivery.Delivery(history, project_id, p)
    ref = "refs/heads/main"
    with tempfile.TemporaryDirectory(dir=p.inputs.staging.parent) as tmp:
        root = Path(tmp)
        base = root / "base"
        mounts = repo.prepare(p.repo, base, repo.revision(p.repo, ref))
        repo.verify_inputs(base, mounts)
        with closing(Projection(p, root, base, mounts)) as projection:
            plan = baseline.plan(projection)
    c = p.inputs.image_inputs
    return dict(
        plan=plan,
        new_sources=p.inputs.baseline.new_sources,
        files={key: str(p.resources[key]) for key in plan.get("files", p.inputs.frozen_refs)},
        refs=[
            dict(repo=str(p.repo), ref=ref),
            dict(repo=str(git.path), ref=delivery.REF, optional=True),
        ],
        crane=str(c.crane),
        publisher=c.publisher,
        reader=c.reader,
        auth=str(c.auth),
        kubeconfig=str(executor.kubeconfig),
        kubectl=str(executor.kubectl),
        namespace=executor.namespace,
        storage=executor.workspace_class or "local-path",
        pull_secret="kernel-lab-pull",
        memory_mb=p.pod_check.memory_mb,
        timeout=2700,
        state=str(state),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("config", type=Path)
    parser.add_argument("project")
    parser.add_argument("history", type=Path)
    parser.add_argument("state", type=Path)
    args = parser.parse_args()
    print(
        json.dumps(render(Settings.load(args.config), args.project, args.history, args.state), indent=2)
    )
