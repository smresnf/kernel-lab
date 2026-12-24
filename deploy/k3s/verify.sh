#!/usr/bin/env bash
# Keep the current control plane and its Pod jobs untouched during a migration.
set -euo pipefail
umask 077
cd "$(dirname "$0")/../.."
root="$HOME/.local/share/kernel-lab"
conf="$HOME/.config/kernel-lab"
export KUBECONFIG="$conf/k3s"
export PATH="$root:$PATH"
if [[ ${1:-} == --benchmark || ${1:-} == --priority ]]; then
    [[ $# = 2 && $2 =~ ^[0-9a-f]{40,64}$ ]]
elif (( $# > 1 )); then echo "Expected --smoke, --benchmark SHA, --priority SHA or a two-developer run ID" >&2; exit 2; fi
test "$(kubectl config view --minify -o jsonpath='{.clusters[0].cluster.server}')" = https://127.0.0.1:16443
if [[ ${1:-} = --smoke ]]; then
    echo "Worker smoke test only. Cross-node development is not tested in this mode."
    unset KERNEL_LAB_REQUIRED_NODES
    kubectl wait --for=condition=Ready node -l kernel-lab.dev/worker=true --timeout=180s
else
    export KERNEL_LAB_REQUIRED_NODES=${KERNEL_LAB_REQUIRED_NODES:-lab-worker-2,lab-worker-3}
    [[ $KERNEL_LAB_REQUIRED_NODES =~ ^[a-z0-9.-]+(,[a-z0-9.-]+)*$ ]]
    IFS=, read -ra nodes <<< "$KERNEL_LAB_REQUIRED_NODES"
    if [[ ${1:-} != --benchmark && ${1:-} != --priority && ${#nodes[@]} != 2 ]]; then
        echo "Expected two different development nodes" >&2
        exit 2
    fi
    [[ $(printf '%s\n' "${nodes[@]}" | sort -u | wc -l) = ${#nodes[@]} ]]
    echo "Expected nodes ${nodes[*]}"
    kubectl wait --for=condition=Ready "${nodes[@]/#/node/}" --timeout=180s
fi
kubectl -n kube-system rollout status daemonset/csi-smb-node --timeout=180s
for app in opensandbox-server opensandbox-controller-manager opensandbox-ingress-gateway; do
    kubectl -n opensandbox-system rollout status "deployment/$app" --timeout=180s
done
run=$(mktemp -d "$root/cluster-setup/verification.XXXXXXXX")
echo "Validation directory $run"
export KERNEL_LAB_INTEGRATION="$run/config.toml"
export KERNEL_LAB_PODS="$KERNEL_LAB_INTEGRATION"
sed -e 's/127.0.0.1:17829/127.0.0.1:17839/g' \
    -e 's|/kernel-lab/kind"|/kernel-lab/k3s"|' "${KERNEL_LAB_CONFIG:-$conf/config.toml}" > "$KERNEL_LAB_PODS"
.venv/bin/python - <<'PY'
import os
from pathlib import Path
from kernel_lab.config import Settings
s = Settings.load(Path(os.environ['KERNEL_LAB_PODS']))
assert s.executor.kubeconfig == Path(os.environ['KUBECONFIG'])
assert s.pool.domain == '127.0.0.1:17839'
PY
children=()
stop_services(){
    for pid in "${children[@]}"; do kill "$pid" 2>/dev/null || true; done
    wait || true
}
trap stop_services EXIT
kubectl --namespace opensandbox get pods -w -o 'custom-columns=NAME:.metadata.name,UID:.metadata.uid,NODE:.spec.nodeName,PHASE:.status.phase,START:.status.startTime,IMAGE:.spec.containers[*].image' > "$run/pods.log" 2>&1 &
children+=("$!")
kubectl -n opensandbox-system port-forward --address=127.0.0.1 service/opensandbox-server 17839:80 >"$run/tunnel.log" 2>&1 &
children+=("$!")
curl --noproxy '*' -sS --retry-connrefused --retry 8 --retry-delay 2 --max-time 5 \
        --output /dev/null "http://127.0.0.1:17839/" 2>>"$run/health.log"
for pid in "${children[@]}"; do kill -0 "$pid"; done
if [[ ${1:-} = --priority ]]; then
    .venv/bin/python -u deploy/k3s/priority_check.py "$2" | tee "$run/priority.log"
    exit 0
fi
if [[ ${1:-} = --benchmark ]]; then
    .venv/bin/python -u deploy/k3s/benchmark.py "$2" | tee "$run/benchmark.log"
    exit 0
fi
.venv/bin/pytest -q tests/test_pods.py::test_two_live_pods tests/test_services.py::test_live_checks | tee "$run/tests.log"
if [[ ${1:-} = --smoke ]]; then
    .venv/bin/python -u deploy/k3s/smoke.py | tee "$run/smoke.log"
elif [[ $# = 1 ]]; then
    .venv/bin/python -u deploy/k3s/develop.py "$1" | tee "$run/experiment.log"
fi
