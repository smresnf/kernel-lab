#!/usr/bin/env bash
set -euo pipefail
umask 077
cd "$(dirname "$0")"
name="${1:?usage: install.sh NAME /absolute/path/to/profile.json}"
[[ "$name" =~ ^[A-Za-z0-9_-]+$ ]] && [[ "$2" = /* ]] || exit 2
install -d -m700 "$HOME/.config/oci-baseline" "$HOME/.local/share/oci-baseline"
mkdir -p "$HOME/.config/systemd/user"
python3 -I - "$2" <<'PY'
import json,subprocess,sys
from pathlib import Path
if sys.version_info < (3,12):
    raise SystemExit("Requires Python 3.12+")
c=json.loads(Path(sys.argv[1]).read_bytes())
subprocess.run([c['kubectl'],'--kubeconfig',c['kubeconfig'],'-n',c['namespace'],
                'apply','-f','network.yaml'],check=True)
PY
install -m600 "$2" "$HOME/.config/oci-baseline/$name.json"
install -m600 publish.py "$HOME/.local/share/oci-baseline/publish.py"
install -m600 oci-baseline@.{service,timer} "$HOME/.config/systemd/user/"
systemctl --user daemon-reload
systemctl --user enable --now "oci-baseline@$name.timer"
