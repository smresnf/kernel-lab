#!/usr/bin/env bash
# Sourced only by install.sh server. Keep the client self-contained.
server=$data/server
units=$HOME/.config/systemd/user
venv=$server/venv
py=$venv/bin/python

server_dependencies() {
    local packages=() cmd
    for cmd in curl git bwrap g++ python3; do
        if ! command -v "$cmd" >/dev/null; then packages+=("${cmd/bwrap/bubblewrap}"); fi
    done
    if ! python3 -c 'import venv, ensurepip' 2>/dev/null; then packages+=(python3-venv); fi
    if ((${#packages[@]})); then
        echo "Missing dependencies: ${packages[*]}"
        if $check || ! command -v apt-get >/dev/null; then die "install these packages first"; fi
        admin apt-get update
        admin apt-get install --no-install-recommends -y "${packages[@]}"
    fi
    python3 -c 'import sys; sys.exit(sys.version_info < (3,12))' || die "Python 3.12+ required"
    if $start; then systemctl --user show -p Version >/dev/null || die "no systemd user session"; fi
    if ! command -v codex >/dev/null; then
        echo "Before submitting work, install Codex CLI for your user and run codex login."
    fi
}

prepare_pool() {
    # Use the same component versions and charts as the Compose deployment.
    local helm=helm-v3.19.4-linux-$arch.tar.gz
    local digest=759c656fbd9c11e6a47784ecbeac6ad1eb16a9e76d202e51163ab78504848862
    download "$helm" "$digest" "https://get.helm.sh/$helm"
    download opensandbox-1.3.1.tgz 74e78d835b2d4d9df2b2877e9c2f48bbdd68afae4a649f3bd34a26fed4effb0e \
        https://codeload.github.com/opensandbox-group/OpenSandbox/tar.gz/refs/tags/release-1.3.1
    mkdir -p "$server/bin"
    tar -xzf "$cache/$helm" -C "$server/bin" --strip-components=1 "linux-$arch/helm"
    tar -xzf "$cache/opensandbox-1.3.1.tgz" -C "$server" --strip-components=2 \
        OpenSandbox-release-1.3.1/manifests/charts
}

start_pool() {
    local temp
    temp=$(mktemp "$conf/kubeconfig.XXXXXXXX")
    admin cat /etc/rancher/k3s/k3s.yaml >"$temp"
    mv -T "$temp" "$kubeconfig"
    # kubectl is an official K3s multicall entry point.
    ln -sfn "$k3s" "$server/bin/kubectl"
    export KUBECONFIG="$kubeconfig" PATH="$server/bin:$PATH"
    kubectl wait --for=create node/lab-server --timeout=180s
    kubectl wait --for=condition=Ready node/lab-server --timeout=300s
    if [[ ! -e $conf/pool.key ]]; then
        (set -C; python3 -c 'import secrets;print(secrets.token_hex(32),end="")' >"$conf/pool.key")
    fi
    bash "$src/deploy/k3s/install-pool.sh" "$server/charts" "$wire"
    for app in opensandbox-server opensandbox-controller-manager opensandbox-ingress-gateway; do
        kubectl -n opensandbox-system rollout status "deployment/$app" --timeout=300s
    done
}

existing_pool() {
    local kubectl=$data/kubectl
    [[ -x $kubectl ]] || kubectl=$(command -v kubectl || true)
    [[ -x $kubectl && -r $kubeconfig && -s $conf/pool.key ]] ||
        die "existing mode needs kubectl, $kubeconfig and $conf/pool.key"
    "$kubectl" --kubeconfig "$kubeconfig" --request-timeout=10s -n opensandbox-system \
        get service opensandbox-server -o name
    existing_kubectl=$kubectl
}

install_app() {
    local project=$src
    if [[ $mode != local ]]; then project+="[pool]"; fi
    echo "Installing Kernel Lab in $venv"
    if [[ ! -x $py ]]; then python3 -m venv "$venv"; fi
    "$py" -m pip install --disable-pip-version-check -q "$project"
    if [[ ! -e $conf/config.toml ]]; then
        local preload_version=''
        if $offline_images; then preload_version=$image_version; fi
        XDG_DATA_HOME="$HOME/.local/share" "$py" "$src/examples/setup_demo.py"
        "$py" "$src/deploy/init-server.py" "$mode" "$preload_version" "$executor_image"
    fi
    "$py" -c 'from kernel_lab.config import Settings;from pathlib import Path
Settings.load(Path.home()/".config/kernel-lab/config.toml")'
}

check_executor_access() {
    local action resource
    local -a api=("$server/bin/kubectl" --kubeconfig "$kubeconfig" --request-timeout=10s)
    for resource in pods jobs.batch persistentvolumeclaims; do
        for action in get list watch; do
            "${api[@]}" auth can-i "$action" "$resource" -n opensandbox --quiet ||
                die "missing K3s permission: $action $resource"
        done
    done
    for resource in jobs.batch persistentvolumeclaims; do
        for action in create delete; do
            "${api[@]}" auth can-i "$action" "$resource" -n opensandbox --quiet ||
                die "missing K3s permission: $action $resource"
        done
    done
    "${api[@]}" auth can-i patch jobs.batch -n opensandbox --quiet || die "missing K3s permission: patch jobs"
    for action in exec attach portforward; do
        "${api[@]}" auth can-i create pods --subresource="$action" -n opensandbox --quiet ||
            die "missing K3s permission: pods/$action"
    done
    "${api[@]}" auth can-i list persistentvolumes --quiet || die "missing K3s permission: list PVs"
}

install_units() {
    local service
    mkdir -p "$units" "$HOME/.local/bin"
    if [[ ! -e $HOME/.local/bin/kernel-lab && ! -L $HOME/.local/bin/kernel-lab ]]; then
        ln -s "$venv/bin/kernel-lab" "$HOME/.local/bin/kernel-lab"
    fi
    install -m700 "$src/install.sh" "$server/install.sh"
    {
        echo '# Managed by Kernel Lab installer'
        sed -e 's|%h/projects/kernel-lab/.venv|%h/.local/share/kernel-lab/server/venv|g' \
            -e 's|%h/projects/kernel-lab|%h/.local/share/kernel-lab|g' "$src/deploy/kernel-lab.service"
    } >"$units/kernel-lab.service"
    if [[ $mode != local ]]; then
        {
            echo '# Managed by Kernel Lab installer'
            sed -e 's|kernel-lab/kubectl|kernel-lab/server/bin/kubectl|' \
                -e 's|kernel-lab/kind |kernel-lab/k3s |' "$src/deploy/kernel-lab-tunnel.service"
        } >"$units/kernel-lab-tunnel.service"
        mkdir -p "$units/kernel-lab.service.d"
        install -m600 "$src/deploy/with-sandboxes.conf" "$units/kernel-lab.service.d/with-sandboxes.conf"
        # The user manager has its own environment. Share only the bypass list.
        if [[ $mode == new ]]; then
            printf "NO_PROXY='%s'\nno_proxy='%s'\n" "$NO_PROXY" "$NO_PROXY" >"$server/cluster.env"
            for service in kernel-lab kernel-lab-tunnel; do
                printf '\n[Service]\nEnvironmentFile=%%h/.local/share/kernel-lab/server/cluster.env\n' \
                    >>"$units/$service.service"
            done
        fi
    fi
    if ! $start; then
        echo "Staged. Start with systemctl --user daemon-reload && systemctl --user enable --now kernel-lab"
        return
    fi
    if [[ $mode != local && $(loginctl show-user "$(id -un)" -p Linger --value) != yes ]]; then
        admin loginctl enable-linger "$(id -un)"
    fi
    systemctl --user daemon-reload
    systemctl --user enable --now kernel-lab.service
    curl --noproxy '*' --retry 30 --retry-delay 2 --retry-connrefused --max-time 8 \
        -fsS http://127.0.0.1:7820/api/projects -o /dev/null 2>/dev/null ||
        die "dashboard not ready; see journalctl --user -u kernel-lab"
    systemctl --user is-active --quiet kernel-lab.service || die "dashboard service not active"
    if [[ $mode != local ]]; then
        curl --noproxy '*' --retry 30 --retry-delay 2 --retry-connrefused --max-time 8 \
            -fsS http://127.0.0.1:17829/health -o /dev/null 2>/dev/null ||
            die "pool tunnel not ready; see journalctl --user -u kernel-lab-tunnel"
    fi
    echo "Dashboard ready: http://127.0.0.1:7820"
}

require_idle_server() {
    if systemctl --user is-active --quiet kernel-lab.service 2>/dev/null; then
        die "Kernel Lab is running; drain and stop it before reinstalling"
    fi
    # The panel can be down while transient runners still use this Python environment.
    if [[ -d $venv ]]; then
        local runners
        runners=$(systemctl --user list-units --state=activating,active,deactivating --no-legend --plain \
            'kernel-lab-run-*.service') || die "cannot check active Kernel Lab runners"
        [[ -z $runners ]] || die "Kernel Lab runners still active; wait for them before reinstalling"
    fi
}

install_server() {
    ((EUID != 0)) || die "run server as the regular account that uses Codex, without sudo"
    [[ $mode != new || $arch == amd64 ]] || die "the current OpenSandbox worker template requires amd64"
    echo "Server mode: $mode. Config: $conf/config.toml"
    if [[ $mode == new ]]; then
        native_plan
        if [[ ! -f $server/mode && ( -e $conf/k3s || -d $conf/cluster || -e $conf/config.toml ||
                                    -e /etc/rancher/k3s || -e $k3s ) ]]; then
            die "existing Kernel Lab configuration; use --existing or --local"
        fi
    fi
    if [[ $mode == existing ]]; then existing_pool; fi
    if $check; then
        server_dependencies
        if [[ $mode == new ]]; then get_images; fi
        if [[ -n $executor_image ]]; then echo "Independent Pod image: $executor_image"; fi
        echo "Server prerequisites OK. No installation performed."
        return
    fi
    if [[ -f $server/mode ]]; then
        [[ $(cat "$server/mode") == "$mode" ]] || die "existing server uses another mode"
    else
        for file in "$server" "$units/kernel-lab.service" "$units/kernel-lab-tunnel.service" \
                    "$units/kernel-lab.service.d/with-sandboxes.conf"; do
            [[ ! -e $file && ! -L $file ]] || die "refusing to replace $file"
        done
    fi
    require_idle_server
    if [[ ! -e $conf/config.toml && -e $data/vector ]]; then
        die "existing demo path $data/vector; provide an explicit project config first"
    fi
    server_dependencies
    mkdir -p "$server" "$conf"
    printf '%s\n' "$mode" >"$server/mode"
    if [[ $mode == new ]]; then
        get_k3s
        prepare_pool
        native_install
    fi
    if [[ $mode == existing ]]; then
        mkdir -p "$server/bin"
        ln -sfn "$existing_kubectl" "$server/bin/kubectl"
    fi
    install_app
    if [[ $mode == new ]]; then start_pool; fi
    if [[ -n $executor_image ]]; then
        check_executor_access
        echo "Independent Pod image: $executor_image. No project source has been transferred."
    elif [[ $mode != local ]] && ! grep -q '^\[executor\]' "$conf/config.toml"; then
        echo "命令池已配置。独立 Pod 和共享目录需要在 $conf/config.toml 配置 [executor]。"
    fi
    install_units
    if $wire; then
        echo "To add a worker: bash $server/install.sh invite --wireguard --out client.join"
    elif [[ $mode != local ]]; then
        echo "To add a worker: bash $server/install.sh invite --url https://HOST:6443 --out client.join"
    fi
}
