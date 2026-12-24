#!/usr/bin/env bash
# Shared by the native server and the existing Compose deployment.
set -euo pipefail
umask 077
cd -- "$(dirname -- "$0")"
: "${KUBECONFIG:?explicit kubeconfig required}"
config=$HOME/.config/kernel-lab
charts=${1:?path to the OpenSandbox charts}
[[ $KUBECONFIG == "$config/k3s" && -s $config/pool.key ]]
case "${2:-false}:$(kubectl config view --minify -o jsonpath='{.clusters[0].cluster.server}')" in
    false:https://127.0.0.1:6443|false:https://127.0.0.1:16443|true:https://10.85.35.1:6443) ;;
    *) echo "Expected the local Kernel Lab K3s API" >&2; exit 1 ;;
esac
for ns in opensandbox opensandbox-system; do
    kubectl create namespace "$ns" --dry-run=client -o yaml | kubectl apply -f -
done
kubectl -n opensandbox-system create secret generic kernel-lab-api --from-file=api-key="$config/pool.key" --dry-run=client -o yaml | kubectl apply --server-side -f -
helm upgrade --install base "$charts/base" -n opensandbox-system --set fastSandbox.crds.install=false,fastSandbox.namespaces.create=false,fastSandbox.namespaces.createSystem=false
kubectl apply -f priority.yaml
helm upgrade --install opensandbox-controller "$charts/controller" -n opensandbox-system --set-string 'controller.nodeSelector.kubernetes\.io/hostname=lab-server' --set controller.image.repository=opensandbox/controller,controller.image.tag=release-1.3.1
helm upgrade --install ingress-gateway "$charts/ingress-gateway" -n opensandbox-system --set-string 'gateway.nodeSelector.kubernetes\.io/hostname=lab-server' --set gateway.image.repository=opensandbox/ingress,gateway.image.tag=release-1.3.1,gateway.replicaCount=1,gateway.resources.requests.cpu=250m,gateway.resources.requests.memory=256Mi
helm upgrade --install opensandbox-server "$charts/server" -n opensandbox-system --values sandbox.yaml
