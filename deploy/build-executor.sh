#!/bin/bash
# Only the executor binary and Dockerfile enter the Docker build context.
set -euo pipefail
dir=$(cd "$(dirname "$0")" && pwd)
bin=${1:-"$HOME/.codex/packages/standalone/current/bin"}
bin=$(cd "$bin" && pwd -P)
version=$("$bin/codex-exec-server" --version | awk '{print $2}')
test -n "$version" && test "$version" = "$("$bin/codex" --version | awk '{print $2}')"
tar -c -C "$dir" executor.Dockerfile -C "$bin" codex-exec-server |
    docker build -f executor.Dockerfile -t "${2:-localhost/kernel-lab-executor:$version}" -
