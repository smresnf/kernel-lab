"""Prepare a disposable, user-owned Git repository for end-to-end checks."""

import shutil
from pathlib import Path

from kernel_lab.config import state_dir
from kernel_lab.repo import git

dest = state_dir() / "vector"
if dest.exists():
    raise SystemExit(f"已存在 {dest}")
shutil.copytree(Path(__file__).parent / "vector", dest)
git(dest, "init", "-qb", "main")
git(dest, "add", ".")
git(dest, "commit", "-qm", "Vector length fixture")
print(dest)
