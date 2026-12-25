#!/usr/bin/env bash
# Release engineering only. Never export the workstation's image inventory.
set -euo pipefail
out=${1:?destination directory}
mkdir -p "$out"
out=$(realpath "$out")
cd "$(dirname "$0")/../.."
version=$(python3 -c 'import tomllib; print(tomllib.load(open("pyproject.toml", "rb"))["project"]["version"])')
control=(opensandbox/{controller,ingress,server}:release-1.3.1)
runtime=(sandbox-registry.cn-zhangjiakou.cr.aliyuncs.com/opensandbox/{execd,egress}:release-1.3.1)
compiler=localhost/kernel-lab-cxx:$version

pack() {
    local file=$out/kernel-lab-$1-$version-amd64.tar.zst
    shift
    docker image save --platform=linux/amd64 "$@" | zstd -T2 -q -o "$file"
    sha256sum "$file"
}

for ref in "${control[@]}" "${runtime[@]}"; do
    if ! docker image inspect "$ref" >/dev/null 2>&1; then
        docker pull --platform=linux/amd64 "$ref"
    fi
done
pack control "${control[@]}"
# Use an empty build context, even if this checkout has local projects.
docker build --platform=linux/amd64 --build-arg UBUNTU_MIRROR -t "$compiler" - < deploy/Dockerfile
pack runtime "${runtime[@]}" "$compiler"
