#!/usr/bin/env bash
set -eo pipefail
cd /work
source .codex/env/linux.sh
export ZM_BUILD_DIR=/out/build
for tool in gcc g++ nvcc cmake ninja python3 clang-format; do
  command -v "$tool"
  "$tool" --version | sed -n '1p'
done
export CCACHE_DIR=/out/ccache CCACHE_TEMPDIR=/out/tmp
mkdir -p /out/tmp
# One private, writable cache per Pod. The immutable seed covers the toolchain's
# original release. The optional shared archive contains only later entries.
if [[ ! -d "$CCACHE_DIR" ]]; then
  seed=$(mktemp -d /out/tmp/ccache.XXXXXXXX)
  if [[ -f /refs/cache/ready ]]; then
    cp -R /refs/cache/. "$seed/"
    chmod -R u+w "$seed"
  fi
  if [[ -f /kl-ccache/entries.zip ]]; then
    if cp /kl-ccache/entries.zip "$seed.zip"; then
      python3 -I - "$seed" <<'PY'
import sys, zipfile
try:
    with zipfile.ZipFile(sys.argv[1] + ".zip") as bundle:
        if bundle.testzip():
            raise zipfile.BadZipFile("failed CRC")
        bundle.extractall(sys.argv[1])
except zipfile.BadZipFile:
    print("Invalid rolling ccache, using seed", file=sys.stderr)
PY
    else
      echo "Rolling ccache unavailable, using seed" >&2
    fi
    rm -f "$seed.zip"
  fi
  mv -T "$seed" "$CCACHE_DIR" || { test -d "$CCACHE_DIR" && rm -rf "$seed"; }
fi
# Match the compiler diagnostics locale used by the cold build and the verifier.
unset LANG LANGUAGE LC_ALL LC_MESSAGES LC_CTYPE
export CCACHE_COMPILERCHECK=content
pool=$(python3 -c 'import pathlib,os; q,p=pathlib.Path("/sys/fs/cgroup/cpu.max").read_text().split(); print(max(1,int(q)//int(p)) if q!="max" else len(os.sched_getaffinity(0)))')
cmake --preset linux-ninja-gcc-release -B "$ZM_BUILD_DIR" -DZMKERNEL_BUILD_TESTS=ON -DZMK_BUILD_VIEWER=OFF \
  ${KL_CTEST_INCLUDE:+"-DCMAKE_PROJECT_TOP_LEVEL_INCLUDES=$KL_CTEST_INCLUDE"} \
  -DCUDAToolkit_ROOT="$CUDA_HOME" -DCMAKE_CUDA_COMPILER="$CUDACXX" \
  -DCMAKE_C_COMPILER_LAUNCHER=ccache -DCMAKE_CXX_COMPILER_LAUNCHER=ccache -DCMAKE_CUDA_COMPILER_LAUNCHER=ccache \
  -DCMAKE_JOB_POOLS="compile=$pool;link=1" -DCMAKE_JOB_POOL_COMPILE=compile -DCMAKE_JOB_POOL_LINK=link
if [[ $# -gt 0 ]]; then
  cmake --build "$ZM_BUILD_DIR" --target "$@"
fi
