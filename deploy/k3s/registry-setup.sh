#!/bin/bash
# Dedicated loopback-only publisher credentials and a separate, pull-only account.
set -euo pipefail
umask 077
cd "$(dirname "$0")/../.."
config="$HOME/.config/kernel-lab"
auth="$config/oci"
export KUBECONFIG="$config/k3s"
export PATH="$HOME/.local/share/kernel-lab/server/bin:$HOME/.local/share/kernel-lab:$PATH"
case "$(kubectl config view --minify -o jsonpath='{.clusters[0].cluster.server}')" in
    https://127.0.0.1:16443|https://127.0.0.1:6443|https://10.85.35.1:6443) ;;
    *) echo "Expected the local Kernel Lab K3s API" >&2; exit 1 ;;
esac
root="$HOME/.local/share/kernel-lab/inputs/oci"
install -d -m 700 "$root" "$auth"
.venv/bin/python - "$auth" <<'PY'
import base64, bcrypt, json, pathlib, secrets, sys
for name,port in (("push",17950),("pull",17951)):
    folder=pathlib.Path(sys.argv[1])/name
    if folder.exists():
        assert all((folder/f).is_file() for f in ("htpasswd","config.json"))
        continue
    folder.mkdir(mode=0o700)
    secret=secrets.token_hex(32)
    encoded=base64.b64encode(f"{name}:{secret}".encode()).decode()
    hash_=bcrypt.hashpw(secret.encode(),bcrypt.gensalt(10)).decode()
    (folder/"htpasswd").write_text(f"{name}:{hash_}\n")
    (folder/"config.json").write_text(json.dumps({"auths":{f"127.0.0.1:{port}":{"auth":encoded}}}))
PY
kubectl -n opensandbox create secret generic kernel-lab-pull --type=kubernetes.io/dockerconfigjson \
  --from-file=".dockerconfigjson=$auth/pull/config.json" --dry-run=client -o yaml | kubectl apply --server-side -f -
kubectl -n opensandbox create secret generic kernel-lab-reader \
  --from-file="$auth/pull/htpasswd" --dry-run=client -o yaml | kubectl apply --server-side -f -
