#!/usr/bin/env bash
set -euo pipefail
umask 077
config="$HOME/.config/kernel-lab"
manifests="$config/cluster"
setup="$HOME/.local/share/kernel-lab/cluster-setup"
export KUBECONFIG="$config/k3s"
export PATH="$setup/bin:$HOME/.local/share/kernel-lab:$PATH"
cd -- "$(dirname -- "$0")"
test "$(kubectl config view --minify -o jsonpath='{.clusters[0].cluster.server}')" = https://127.0.0.1:16443
bash install-pool.sh "$setup/charts"
tr -d '\n' < "$config/cluster/share.secret" | kubectl -n opensandbox create secret generic kernel-lab-inputs --from-literal=username=ubuntu --from-file=password=/dev/stdin --dry-run=client -o yaml | kubectl apply --server-side -f -
helm upgrade --install csi-driver-smb "$setup/releases/csi-driver-smb-1.20.4.tgz" --namespace kube-system --set windows.enabled=false --set-string 'controller.nodeSelector.kubernetes\.io/hostname=lab-server'
kubectl apply -f "$manifests/inputs.yaml"
if [[ -n $(kubectl get nodes -l kernel-lab.dev/stacked-apparmor=containerd-2.2.10 -o name) ]]; then
    kubectl -n kube-system create configmap kernel-lab-apparmor --from-file=cri-containerd.apparmor.d \
        --dry-run=client -o yaml | kubectl apply -f -
    kubectl apply -f "$manifests/apparmor.yaml"
    kubectl -n kube-system rollout status daemonset/kernel-lab-apparmor --timeout=90s
fi
if [[ -f "$config/oci/pull/config.json" ]]; then
    bash registry-setup.sh
    kubectl apply -f "$manifests/registry.yaml"
    kubectl -n opensandbox rollout status daemonset/kernel-lab-reader --timeout=120s
fi
kubectl -n opensandbox get pvc
