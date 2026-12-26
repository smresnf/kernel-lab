#!/usr/bin/env bash
# The client and invite commands work with this file alone. No eval of join data.
set +x
set -euo pipefail
umask 077
export LC_ALL=C
src=''
if [[ -n ${BASH_SOURCE[0]:-} && -f ${BASH_SOURCE[0]} ]]; then
    src=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
fi
conf="$HOME/.config/kernel-lab"
data="$HOME/.local/share/kernel-lab"
cache="${XDG_CACHE_HOME:-$HOME/.cache}/kernel-lab/downloads"
version=v1.35.12+k3s1
lab_version=0.1.8
image_version=0.1.1
releases=https://github.com/smresnf/kernel-lab/releases/download
k3s=/usr/local/bin/k3s
kubeconfig="$conf/k3s"
role=${1:-menu}
shift || true
mode=new
check=false
start=true
interactive=false
prepare=false
offline_images=false
executor_image=''
images=()
code=
url='' out='' join='' iface='' name=''
wire=false
storage_only=false
node='' share='' claim='' credentials='' node_label='' directory=''
domain='' peer='' client_key=''
wgfile=/etc/wireguard/klwg.conf
wire_ip=10.85.35.1
wire_url=https://10.85.35.1:6443
usage() {
    cat <<'HELP'
Kernel Lab | Linux and WSL2 with systemd
  bash install.sh                         # interactive setup
  bash install.sh menu --offline-images  # interactive setup with image archives
  bash install.sh mesh                   # upgrade an existing native klwg node
  bash install.sh invite --wireguard --storage-only --server lab.example.com --out /private/peer.join
  bash install.sh storage --join /private/peer.join
  bash install.sh volume --node NAME_OR_WG_IP --share SHARE --claim PVC --credentials FILE
                         [--node-label NAME] [--directory DISPLAY_PATH]
  bash install.sh client --prepare        # cache K3s locally, join later
  bash install.sh server [--wireguard | --interface IFACE | --existing | --local] [--no-start]
                         [--executor-image REGISTRY/IMAGE:TAG]
  bash install.sh invite --wireguard [--server lab.example.com [--name NAME]] --out /private/client.join
  bash install.sh client --server lab.example.com --join /private/client.join
  bash install.sh invite --url https://HOST:6443 --out /private/client.join
  bash install.sh client --join /private/client.join [--interface IFACE] [--name NAME]

  server       Install the dashboard, K3s and OpenSandbox as a regular user.
  --wireguard  Join the private klwg mesh (server UDP 51885, peer directory inside the tunnel).
  mesh         Upgrade an existing native WireGuard installation in place.
  storage      Enroll a Linux storage host with a storage-only key. Does not install K3s.
  volume       Register a read-only SMB share on the server. Use a private username/password file.
  --offline-images  Preload verified image archives on a new K3s server or client.
                    By default containerd pulls on demand using the node's proxy.
  --server     WireGuard server DNS name. On invite, include it in a one-line key.
  --existing   Use ~/.config/kernel-lab/k3s and the configured pool. Never change the cluster.
  --executor-image  Enable independent Pods on first install with a trusted worker image.
  --local      Dashboard and local execution only, without K3s.
  --no-start   Stage dashboard files without enabling or restarting user services.
  invite       Issue a K3s agent bootstrap token valid for one hour.
  client       Install the K3s agent with optional WireGuard. No repository or Python needed.
  --interface  Use the IPv4 address and Flannel network of this existing interface.
  --check      Check inputs and prerequisites without installing anything.
HELP
}
die() { echo "Kernel Lab: $*" >&2; exit 1; }
admin() { if (( EUID == 0 )); then "$@"; else sudo -- "$@"; fi; }

# Some coreutils implementations cannot replace a target from /dev/stdin.
# Stage private input in a regular, owner-only file before installing it.
install_input() (
    local temp
    temp=$(mktemp)
    trap 'unlink -- "$temp"' EXIT
    cat >"$temp"
    admin install -D -m"$1" "$temp" "$2"
)

case "$role" in
    help|-h|--help) usage; exit 0 ;;
    server|invite|client|mesh|storage|volume|menu) ;;
    *) die "expected server, invite or client (see --help)" ;;
esac
while (($#)); do
    case "$role:$1" in
        *:--help) usage; exit 0 ;;
        *:--check) check=true ;;
        server:--offline-images|client:--offline-images|menu:--offline-images) offline_images=true ;;
        server:--existing|server:--local)
            [[ $mode == new ]] || die "choose only one server mode"
            mode=${1#--} ;;
        server:--wireguard|invite:--wireguard) wire=true ;;
        server:--executor-image) executor_image=${2:?missing executor image}; shift ;;
        invite:--storage-only) storage_only=true ;;
        client:--prepare) prepare=true ;;
        invite:--server|client:--server) domain=${2:?missing DNS name}; shift ;;
        server:--no-start) start=false ;;
        server:--interface|client:--interface) iface=${2:?missing interface}; shift ;;
        invite:--url) url=${2:?missing URL}; shift ;;
        invite:--out) out=${2:?missing output file}; shift ;;
        client:--join|storage:--join) join=${2:?missing join file}; shift ;;
        volume:--node) node=${2:?missing storage peer}; shift ;;
        volume:--node-label) node_label=${2:?missing node name}; shift ;;
        volume:--directory) directory=${2:?missing directory label}; shift ;;
        volume:--share) share=${2:?missing share}; shift ;;
        volume:--claim) claim=${2:?missing claim}; shift ;;
        volume:--credentials) credentials=${2:?missing credentials file}; shift ;;
        invite:--name|client:--name) name=${2:?missing node name}; shift ;;
        *) die "unsupported option for $role (see --help)" ;;
    esac
    shift
done
[[ $mode == new || -z $iface ]] || die "--interface is for a new cluster only"
[[ $mode != local || -z $executor_image ]] || die "--executor-image requires K3s"
if $offline_images && [[ $mode != new ]]; then die "--offline-images requires a new K3s cluster or client"; fi

if $wire; then
    [[ $mode == new && -z $iface && -z $url ]] || die "--wireguard replaces --interface or --url and needs a new server or invite"
fi
# Prompts have their own terminal even when bash reads this program from curl.
prompt() {
    if [[ ${2:-} == hidden ]]; then
        IFS= read -rs -p "$1" answer <&8 2>&8 || die "未收到输入"
        printf '\n' >&8
    else
        IFS= read -r -p "$1" answer <&8 2>&8 || die "未收到输入"
    fi
}
choose_role() {
    { exec 8<>/dev/tty; } 2>/dev/null || die "需要交互终端。自动化安装请指定 server 或 client，详见 --help"
    interactive=true
    printf '\nKernel Lab\n\n  1  server    面板、主程序和 K3s 集群\n  2  client    工作节点\n  0  退出\n\n' >&8
    while true; do
        prompt '选择安装角色 [1/2/0] '
        case $answer in
            1|server) role=server; wire=true; break ;;
            2|client) role=client; break ;;
            0|q) exit 0 ;;
        esac
    done
}
ask_invite() {
    prompt '给新 client 签发密钥。输入 server 域名，回车跳过 '
    [[ -n $answer ]] || return 0
    domain=$answer
    valid_domain
    out="$HOME/kernel-lab-$(date +%Y%m%d-%H%M%S).join"
    invite
}
ask_client() {
    if [[ -f $HOME/kernel-lab.join && -O $HOME/kernel-lab.join && ! -L $HOME/kernel-lab.join ]]; then
        prompt '检测到 ~/kernel-lab.join，使用这份密钥加入集群？[Y/n] '
        case $answer in
            ''|y|Y|yes) join=$HOME/kernel-lab.join; return ;;
        esac
    fi
    printf '有密钥可以直接加入集群。每台机器使用独立密钥。\n' >&8
    prompt '粘贴密钥或输入 .join 文件路径（隐藏输入，回车稍后加入） ' hidden
    case "$answer" in
        '') prepare=true ;;
        KL1-*) code=$answer ;;
        \~/*) join="$HOME/${answer:2}" ;;
        *) join=$answer ;;
    esac
    unset answer
}
server_source() {
    # Never source a script from the current directory when invoked via stdin.
    if [[ -n $src && -f $src/deploy/install-server.sh && -f $src/pyproject.toml ]]; then return; fi
    local archive="kernel_lab-${lab_version}.tar.gz" digest release_url="$releases/v$lab_version"
    command -v curl >/dev/null || die "install curl and ca-certificates"
    staging=$(mktemp -d)
    trap 'rm -rf -- "$staging"' EXIT
    echo "Downloading Kernel Lab v$lab_version"
    curl --proto '=https' --proto-redir '=https' -fsSL --retry 3 --max-time 60 \
        "$release_url/SHA256SUMS" -o "$staging/SHA256SUMS"
    digest=$(awk -v file="$archive" '$2==file { print $1 }' "$staging/SHA256SUMS")
    [[ $digest =~ ^[a-f0-9]{64}$ ]] || die "invalid release checksum"
    download "$archive" "$digest" "$release_url/$archive"
    src=$staging/source
    mkdir "$src"
    tar --no-same-owner -xzf "$cache/$archive" -C "$src" --strip-components=1
    [[ -f $src/deploy/install-server.sh && -f $src/install.sh && -f $src/pyproject.toml ]] ||
        die "incomplete server release"
}
platform() {
    [[ $(uname -s) == Linux ]] || die "run inside Linux or a systemd-enabled WSL2 distribution"
    platform_name=Linux
    local release
    release=$(uname -r)
    case $release in
        *[Mm]icrosoft*|*WSL*)
            [[ $release == *WSL2* || $release == *microsoft-standard* ]] || die "WSL1 is not supported; use WSL2"
            platform_name=WSL2 ;;
    esac
    if [[ $(cat /proc/1/comm) != systemd ]] || ! command -v systemctl >/dev/null; then
        die "systemd must be PID 1. In WSL2 set [boot] systemd=true in /etc/wsl.conf and restart WSL."
    fi
    case $(uname -m) in
        x86_64|amd64) arch=amd64 ;;
        aarch64|arm64) arch=arm64 ;;
        *) die "unsupported CPU architecture" ;;
    esac
    echo "Kernel Lab · $role · $platform_name/$arch"
}
valid_url() {
    [[ $1 =~ ^https://[a-zA-Z0-9]([a-zA-Z0-9.-]*[a-zA-Z0-9])?:6443$ && $1 != https://127.* && $1 != https://localhost:6443 ]] ||
        die "use the private K3s endpoint https://HOST:6443, reachable from the client"
}
valid_token() {
    [[ $1 =~ ^K10[0-9a-f]{64}::[a-z0-9]{6}\.[a-z0-9]{16}$ ]] ||
        die "expected a CA-bound K3s bootstrap token, not a server token"
}
valid_key() {
    [[ $1 =~ ^[A-Za-z0-9+/]{42}[AEIMQUYcgkosw048]=$ && $1 != AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA= ]] ||
        die "invalid WireGuard key"
}
valid_domain() {
    local label
    [[ $domain =~ ^[A-Za-z0-9.-]+$ && $domain == *.* && $domain != *. && $domain != *..* &&
       $domain =~ [a-zA-Z] && ${#domain} -le 253 ]] || die "pass the server DNS name with --server"
    local -a labels
    IFS=. read -ra labels <<<"$domain"
    for label in "${labels[@]}"; do
        [[ $label =~ ^[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?$ ]] || die "invalid DNS name"
    done
}
# Native servers own /etc/wireguard. Earlier Kernel Lab servers run wg in Compose.
wg_file() { if $compose; then "$@"; else admin "$@"; fi; }
server_wg() {
    if $compose; then docker compose -f "$conf/cluster/compose.yaml" exec -T vpn wg "$@"
    else admin wg "$@"; fi
}
select_peer() {
    local recorded live key route octet
    local -A used=()
    compose=false
    if [[ -f $conf/cluster/compose.yaml && -f $conf/cluster/klwg.conf ]]; then
        compose=true
        wgfile=$conf/cluster/klwg.conf
    else
        wg_file grep -Fxq '# Kernel Lab server' "$wgfile" || die "expected a server installed with --wireguard"
    fi
    wg_file grep -Fxq 'Address = 10.85.35.1/24' "$wgfile" || die "unexpected klwg subnet"
    [[ $(server_wg show klwg listen-port) == 51885 ]] || die "unexpected klwg port"
    [[ $("$k3s" kubectl --kubeconfig "$kubeconfig" --request-timeout=10s get node lab-server \
        -o 'jsonpath={.status.addresses[?(@.type=="InternalIP")].address}') == 10.85.35.1 ]] ||
        die "the cluster does not use this WireGuard network"
    peer=$(server_wg show klwg public-key)
    valid_key "$peer"
    # shellcheck disable=SC2016 # awk field references
    recorded=$(wg_file awk '$1=="PublicKey" {k=$3} $1=="AllowedIPs" {print k "\t" $3; k=""}' "$wgfile" | sort)
    live=$(server_wg show klwg allowed-ips | sort)
    [[ $live == "$recorded" ]] || die "running and saved WireGuard peers differ"
    while read -r key route; do
        [[ -n $key ]] || continue
        valid_key "$key"
        [[ $route =~ ^10\.85\.35\.([0-9]{1,3})/32$ ]] || die "unexpected peer network"
        used[${BASH_REMATCH[1]}]=1
    done <<<"$live"
    for ((octet=2; octet<255; octet++)); do
        if [[ ! -v used[$octet] ]]; then
            wire_ip=10.85.35.$octet
            echo "Available WireGuard address $wire_ip"
            return
        fi
    done
    die "no WireGuard addresses available"
}
write_wire_invite() (
    # Publish only after the live and saved peer lists agree. Keep the private key off argv.
    local pub next temp
    client_key=$(server_wg genkey)
    valid_key "$client_key"
    pub=$(printf '%s\n' "$client_key" | server_wg pubkey)
    valid_key "$pub"
    temp=$(mktemp -- "$(dirname -- "$out")/.kl-join.XXXXXXXX")
    trap 'unlink -- "$temp"' EXIT
    if $storage_only; then
        {
            printf 'KLS1-'
            printf '%s\n' "$wire_ip" "$peer" "$client_key" "$domain" | base64 -w0
            printf '\n'
        } >"$temp"
    elif [[ -n $domain ]]; then
        {
            printf 'KL1-'
            local -a fields=("$version" "$url" "$token" "$wire_ip" "$peer" "$client_key" "$domain")
            if [[ -n $name ]]; then fields+=("$name"); fi
            printf '%s\n' "${fields[@]}" | base64 -w0
            printf '\n'
        } >"$temp"
    else
        printf '%s\n' "$version" "$url" "$token" "$wire_ip" "$peer" "$client_key" >"$temp"
    fi
    next=$(wg_file mktemp "$wgfile.XXXXXXXX")
    trap 'unlink -- "$temp"; wg_file unlink "$next"' EXIT
    wg_file cp "$wgfile" "$next"
    printf '\n[Peer]\nPublicKey = %s\nAllowedIPs = %s/32\n' "$pub" "$wire_ip" |
        wg_file tee -a "$next" >/dev/null
    server_wg set klwg peer "$pub" allowed-ips "$wire_ip/32"
    if ! wg_file mv -T "$next" "$wgfile"; then
        server_wg set klwg peer "$pub" remove
        die "unable to persist WireGuard peer"
    fi
    trap 'unlink -- "$temp"' EXIT
    ln -T -- "$temp" "$out" || die "peer reserved at $wire_ip but could not publish invitation"
)
invite() {
    if $storage_only; then
        $wire && [[ -n $domain && -z $name ]] || die "--storage-only requires --wireguard and --server, without --name"
    fi
    if [[ -n $name ]]; then
        [[ -n $domain && $name =~ ^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$ ]] || die "invalid invite name or missing --server"
    fi
    if [[ -n $domain ]]; then
        $wire || die "--server needs --wireguard"
        valid_domain
    fi
    if $wire; then url=$wire_url; fi
    valid_url "$url"
    cluster_bypass
    [[ -n $out && ! -e $out && ! -L $out && -w $(dirname -- "$out") ]] ||
        die "choose a new --out file in a writable private directory"
    if [[ -x $data/cluster-setup/bin/k3s ]]; then k3s=$data/cluster-setup/bin/k3s; fi
    [[ -x $k3s && -r $kubeconfig ]] || die "server K3s CLI and $kubeconfig required"
    "$k3s" kubectl --kubeconfig "$kubeconfig" --request-timeout=10s get --raw=/version |
        grep -Fq "\"$version\"" || die "server must be running $version"
    if $wire; then
        # Lock the server directory across address selection and publication.
        exec 9<"$conf"
        flock -x 9
        [[ ! -e $out && ! -L $out ]] || die "invitation already exists"
        select_peer
    fi
    if $check; then echo "K3s ready. No token issued."; return; fi
    if $wire && ! $compose && ! systemctl is-active --quiet kernel-lab-peers.socket; then
        mesh_directory
    fi
    if $storage_only; then
        ! $compose || die "upgrade to a native WireGuard server first"
        write_wire_invite
        echo "Storage peer invitation saved to $out (no K3s access). Transfer it privately."
        return
    fi
    local token
    token=$("$k3s" token create --kubeconfig "$kubeconfig" --ttl 1h --description "Kernel Lab worker")
    valid_token "$token"
    if $wire; then
        write_wire_invite
    else
        (set -C; printf '%s\n' "$version" "$url" "$token" >"$out")
    fi
    echo "Agent invitation saved to $out. Join within one hour. Transfer the key privately."
    if $wire; then echo "The WireGuard key stays valid until removed. Use it on one machine only."; fi
}
read_invite() {
    local -a lines=()
    local decoded
    if [[ -z $code ]]; then
        [[ -f $join && ! -L $join && -O $join && -r $join ]] || die "pass an owned --join file"
        (( (8#$(stat -c '%a' -- "$join") & 077) == 0 )) || die "restrict the join file to its owner (chmod 600)"
        [[ $(stat -c '%s' -- "$join") -le 4096 ]] || die "invitation too large"
        mapfile -t lines <"$join"
        if [[ ${#lines[@]} == 1 && ${lines[0]} == KL1-* ]]; then code=${lines[0]}; fi
    fi
    if [[ $role == storage ]]; then
        [[ ${#lines[@]} == 1 && ${lines[0]} =~ ^KLS1-[a-zA-Z0-9+/]+=*$ ]] || die "use a storage-only key"
        decoded=$(printf '%s' "${lines[0]#KLS1-}" | base64 -d) || die "invalid storage key"
        mapfile -t lines <<<"$decoded"
        [[ ${#lines[@]} == 4 ]] || die "invalid storage key"
        wire_ip=${lines[0]}; peer=${lines[1]}; client_key=${lines[2]}; domain=${lines[3]}
        valid_domain
        valid_wire_peer
        return
    fi
    if [[ -n $code ]]; then
        [[ ${#code} -le 4096 && $code =~ ^KL1-[a-zA-Z0-9+/]+=*$ ]] || die "invalid key"
        decoded=$(printf '%s' "${code#KL1-}" | base64 -d) || die "invalid key"
        mapfile -t lines <<<"$decoded"
        [[ ( ${#lines[@]} == 7 || ${#lines[@]} == 8 ) && ( -z $domain || $domain == "${lines[6]}" ) ]] || die "invalid key or domain mismatch"
        if [[ ${#lines[@]} == 8 ]]; then
            [[ -n ${lines[7]} && ( -z $name || $name == "${lines[7]}" ) ]] || die "node name mismatch"
            name=${lines[7]}
            unset 'lines[7]'
        fi
        domain=${lines[6]}
        valid_domain
        unset 'lines[6]' code decoded
    fi
    [[ ( ${#lines[@]} == 3 || ${#lines[@]} == 6 ) && ${lines[0]} == "$version" ]] || die "invalid invitation or K3s version mismatch"
    url=${lines[1]}; token=${lines[2]}
    valid_url "$url"
    valid_token "$token"
    if [[ ${#lines[@]} == 6 ]]; then
        if $interactive && [[ -z $domain ]]; then
            prompt 'server 域名 '
            domain=$answer
        fi
        valid_domain
        [[ -z $iface && $url == "$wire_url" ]] || die "unexpected WireGuard interface or K3s address"
        wire=true
        wire_ip=${lines[3]}; peer=${lines[4]}; client_key=${lines[5]}
        valid_wire_peer
        name=${name:-lab-worker-${wire_ip##*.}}
    elif [[ -n $domain ]]; then
        die "--server requires a WireGuard invitation"
    fi
    [[ -z $name || $name =~ ^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$ ]] || die "invalid --name"
}
valid_wire_peer() {
    [[ $wire_ip =~ ^10\.85\.35\.([1-9][0-9]{0,2})$ ]] || die "invalid WireGuard address"
    local octet=${BASH_REMATCH[1]}
    ((octet >= 2 && octet <= 254)) || die "invalid WireGuard worker address"
    valid_key "$peer"
    valid_key "$client_key"
}
download() {
    local file=$cache/$1 hash=$2 source=$3
    shift 3
    mkdir -p "$cache"
    if [[ ! -e $file ]]; then
        command -v curl >/dev/null || die "install curl and ca-certificates"
        local temp
        temp=$(mktemp "$cache/download.XXXXXXXX")
        echo "Downloading ${file##*/}"
        curl --proto '=https' --proto-redir '=https' -fsSL --retry 3 --connect-timeout 20 \
            --max-time 900 "$@" "$source" -o "$temp" || { unlink "$temp"; die "download failed: ${file##*/}"; }
        echo "$hash  $temp" | sha256sum -c --status || { unlink "$temp"; die "checksum mismatch: ${file##*/}"; }
        mv -T "$temp" "$file"
        return
    fi
    [[ -f $file && ! -L $file ]] || die "invalid cached file: $file"
    echo "$hash  $file" | sha256sum -c --status || die "checksum mismatch: $file"
}
get_k3s() {
    local release=${version/+/%2B} binary=k3s
    local digest=441bc6a6df0a6a6dae20a7519ac574b4c460676c5e910bdfe4e4218c74e33d24
    if [[ $arch == arm64 ]]; then
        binary='k3s-arm64'
        digest=9897d9a2f17870384a4360368b9b73d1ab15b719d870c2c6d750ccba6267e333
    fi
    # GitHub's /raw/ route redirects to raw.githubusercontent.com, which can
    # be unreachable even when the API and release downloads work.
    download k3s-install.sh 8598e002e61d658fed7b7542fc6d2c66d8da6eae69e088830105d2ee1ffb6d91 \
        "https://api.github.com/repos/k3s-io/k3s/contents/install.sh?ref=$release" \
        -H 'Accept: application/vnd.github.raw+json'
    download "$binary" "$digest" "https://github.com/k3s-io/k3s/releases/download/$release/$binary"
    k3s_binary="$cache/$binary"
}
# Only the WireGuard control address serves the authenticated peers' public routes.
# No private key, K3s token or storage credential is distributed here.
mesh_directory() {
    [[ -n $src && -e $src/deploy/mesh_directory.py ]] || server_source
    admin install -Dm644 "$src/deploy/mesh_directory.py" /usr/local/lib/kernel-lab/mesh_directory.py
    install_input 644 /etc/systemd/system/kernel-lab-peers.socket <<'EOF'
[Unit]
Description=Kernel Lab WireGuard peer directory
After=wg-quick@klwg.service
PartOf=wg-quick@klwg.service
[Socket]
BindToDevice=klwg
ListenStream=10.85.35.1:51886
Accept=yes
MaxConnections=32
[Install]
WantedBy=wg-quick@klwg.service
EOF
    install_input 644 /etc/systemd/system/kernel-lab-peers@.service <<'EOF'
[Unit]
Description=Publish the public klwg peers
[Service]
ExecStart=/usr/bin/python3 -I /usr/local/lib/kernel-lab/mesh_directory.py
StandardInput=socket
StandardError=journal
DynamicUser=true
CapabilityBoundingSet=CAP_NET_ADMIN
AmbientCapabilities=CAP_NET_ADMIN
NoNewPrivileges=true
ProtectHome=true
ProtectSystem=strict
PrivateTmp=true
RestrictAddressFamilies=AF_INET AF_INET6 AF_NETLINK AF_UNIX
RuntimeMaxSec=12
EOF
    admin systemctl daemon-reload
    admin systemctl enable --now kernel-lab-peers.socket
}

mirrored_wsl() {
    [[ $platform_name == WSL2 ]] && command -v wslinfo >/dev/null &&
        [[ $(wslinfo --networking-mode) == mirrored ]]
}

# Windows mirrors its tunnel address and control route into WSL. Select the
# Linux tunnel for this one subnet before the mirrored-host policy rules.
mesh_routing() {
    mirrored_wsl || return 0
    local unit=/etc/systemd/system/wg-quick@klwg.service.d/kernel-lab-routes.conf
    install_input 755 /usr/local/lib/kernel-lab/mesh-routes <<'EOF'
#!/bin/bash
set -euo pipefail
net=10.85.35.0/24
table=51885
if [[ $1 = down ]]; then
    ip -4 rule del pref 0 to "$net" lookup "$table" 2>/dev/null || true
    ip -4 route del table "$table" local "$2/32" dev lo 2>/dev/null || true
    exit 0
fi
addr=$(ip -o -4 addr show dev klwg | awk '{split($4,a,"/");print a[1]}')
[[ $addr = "$2" ]]
other=$(ip -4 route show table "$table" 2>/dev/null || true)
while read -r route; do
    [[ -z $route || $route == "$net dev klwg "* || $route == "local $addr dev lo "* ]] ||
        { echo "Policy table $table already in use" >&2; exit 1; }
done <<<"$other"
ip -4 route replace table "$table" "$net" dev klwg src "$addr"
ip -4 route replace table "$table" local "$addr/32" dev lo
if ! ip -4 rule show pref 0 | grep -Fq "to $net lookup $table"; then
    ip -4 rule add pref 0 to "$net" lookup "$table"
fi
EOF
    install_input 644 "$unit" <<EOF
[Service]
ExecStartPost=/usr/local/lib/kernel-lab/mesh-routes up $wire_ip
ExecStopPost=-/usr/local/lib/kernel-lab/mesh-routes down $wire_ip
EOF
    if ip link show klwg &>/dev/null; then
        admin /usr/local/lib/kernel-lab/mesh-routes up "$wire_ip"
    fi
}

mesh_client() {
    install_input 755 /usr/local/lib/kernel-lab/mesh-sync <<'EOF'
#!/bin/bash
# A native wg set transaction updates just the peer routes. Leave live sessions alone.
set -euo pipefail
export LC_ALL=C
iface=klwg
conf=/etc/wireguard/klwg.conf
server=$(awk '$1=="PublicKey" {print $3;exit}' "$conf")
self=$(wg show "$iface" public-key)
address=$(ip -o -4 addr show dev "$iface" | awk '{split($4,a,"/");print a[1]}')
[[ -n $server && -n $self && -n $address ]]
snapshot=$(curl --fail --noproxy '*' --silent --show-error --max-time 10 --max-filesize 65536 \
    --interface "$iface" http://10.85.35.1:51886/peers)
declare -A current=() endpoints=() seen=() used=()
while read -r key value; do current[$key]=$value; done <<<"$(wg show "$iface" allowed-ips)"
while read -r key value; do endpoints[$key]=$value; done <<<"$(wg show "$iface" endpoints)"
[[ -n ${current[$server]:-} ]]
changes=()
if [[ ${current[$server]} != 10.85.35.1/32 ]]; then
    changes+=(peer "$server" allowed-ips 10.85.35.1/32)
fi
while read -r key ip endpoint extra; do
    [[ $key =~ ^[A-Za-z0-9+/]{43}=$ && $key != "$server" && -z $extra ]]
    [[ $ip =~ ^10\.85\.35\.([1-9][0-9]{0,2})$ ]]
    ((BASH_REMATCH[1]>1 && BASH_REMATCH[1]<255))
    [[ $endpoint = - || $endpoint =~ ^(\[[A-Fa-f0-9:.]+\]|[0-9.]+):[0-9]{1,5}$ ]]
    [[ ! -v used[$ip] && ! -v seen[$key] ]]
    seen[$key]=$ip
    used[$ip]=1
    [[ $key != "$self" && $endpoint != - ]] || continue
    # In mirrored WSL, the Windows host's tunnel IP is also a local interface.
    # Its public IPv6 would route back to Linux. Use the native shared loopback.
    if [[ -e /etc/systemd/system/wg-quick@klwg.service.d/kernel-lab-routes.conf ]] &&
        ip -o -4 addr show | awk -v ip="$ip" '$2!="klwg" && index($4,ip "/")==1 {ok=1} END{exit !ok}'; then
        endpoint="127.0.0.1:${endpoint##*:}"
    fi
    if [[ ${current[$key]:-} != "$ip/32" ]]; then
        changes+=(peer "$key" allowed-ips "$ip/32" endpoint "$endpoint" persistent-keepalive 25)
    elif [[ ${endpoints[$key]:-} != "$endpoint" ]]; then
        changes+=(peer "$key" endpoint "$endpoint")
    fi
done <<<"$snapshot"
[[ ${seen[$self]:-} = "$address" ]]
for key in "${!current[@]}"; do
    if [[ $key != "$server" && ! -v seen[$key] ]]; then changes+=(peer "$key" remove); fi
done
if ((${#changes[@]})); then wg set "$iface" "${changes[@]}"; fi
EOF
    install_input 644 /etc/systemd/system/kernel-lab-mesh.service <<'EOF'
[Unit]
Description=Apply direct WireGuard peer routes
After=network-online.target wg-quick@klwg.service
ConditionPathExists=/sys/class/net/klwg
[Service]
Type=oneshot
ExecStart=/usr/local/lib/kernel-lab/mesh-sync
TimeoutStartSec=25
NoNewPrivileges=true
ProtectHome=true
ProtectSystem=strict
PrivateTmp=true
CapabilityBoundingSet=CAP_NET_ADMIN CAP_NET_RAW
EOF
    install_input 644 /etc/systemd/system/kernel-lab-mesh.timer <<'EOF'
[Unit]
Description=Discover new Kernel Lab peers and refresh unreachable endpoints
PartOf=wg-quick@klwg.service
After=wg-quick@klwg.service
[Timer]
OnActiveSec=5s
OnUnitActiveSec=30s
AccuracySec=1s
[Install]
WantedBy=wg-quick@klwg.service
EOF
    admin systemctl daemon-reload
    admin systemctl enable --now kernel-lab-mesh.timer
    admin systemctl start kernel-lab-mesh.service
    # Persist the /32 control peer only after a complete successful reconciliation.
    admin sed -i 's@^AllowedIPs = 10\.85\.35\.0/24$@AllowedIPs = 10.85.35.1/32@' "$wgfile"
}
mesh_upgrade() {
    if admin grep -Fxq '# Kernel Lab server' "$wgfile"; then
        $check || mesh_directory
    elif admin grep -Eq '^# Kernel Lab (client|storage)$' "$wgfile"; then
        if ! $check; then
            wire_ip=$(ip -o -4 addr show dev klwg | awk '{split($4,a,"/");print a[1]}')
            [[ $wire_ip =~ ^10\.85\.35\.[0-9]+$ ]] || die "unexpected klwg address"
            mesh_routing
            mesh_client
        fi
    else
        die "requires a managed klwg installation"
    fi
}

wire_dependencies() {
    if ! command -v curl >/dev/null || ! command -v wg >/dev/null || ! command -v wg-quick >/dev/null ||
       ! command -v ip >/dev/null || ! command -v iptables >/dev/null; then
        command -v apt-get >/dev/null || die "install curl wireguard-tools, iproute2 and iptables"
        if ! apt-cache show wireguard-tools >/dev/null 2>&1; then admin apt-get update; fi
        admin apt-get install -y --no-install-recommends curl wireguard-tools iproute2 iptables
    fi
    if [[ $role != server ]]; then
        resolver=/usr/share/doc/wireguard-tools/examples/reresolve-dns/reresolve-dns.sh
        if [[ ! -x $resolver ]]; then
            download reresolve-dns.sh e29ac2553d5af4db0c5b0923d99a547332e8703319a1713115ef520049b740df \
                'https://git.zx2c4.com/wireguard-tools/plain/contrib/reresolve-dns/reresolve-dns.sh?h=v1.0.20250521'
            resolver=/usr/local/lib/kernel-lab/reresolve-dns.sh
            admin install -D -m755 "$cache/reresolve-dns.sh" "$resolver"
        fi
    fi
}
wire_dns() {
    install_input 644 /etc/systemd/system/kernel-lab-wg-dns.service <<EOF
[Unit]
Description=Refresh the WireGuard endpoint after stale handshakes
After=network-online.target wg-quick@klwg.service
ConditionPathExists=/sys/class/net/klwg
[Service]
Type=oneshot
ExecStart=$resolver klwg
TimeoutStartSec=25s
NoNewPrivileges=true
ProtectHome=true
ProtectSystem=strict
PrivateTmp=true
CapabilityBoundingSet=CAP_NET_ADMIN
EOF
    install_input 644 /etc/systemd/system/kernel-lab-wg-dns.timer <<'EOF'
[Unit]
Description=Check the klwg peer DNS endpoint every 30 seconds
PartOf=wg-quick@klwg.service
After=wg-quick@klwg.service
[Timer]
OnActiveSec=30s
OnUnitActiveSec=30s
AccuracySec=1s
[Install]
WantedBy=wg-quick@klwg.service
EOF
}
wire_config() {
    printf '# Kernel Lab %s\n[Interface]\nAddress = %s/24\nPrivateKey = %s\n' "$role" "$wire_ip" "$private"
    if [[ $role == server ]]; then
        echo 'ListenPort = 51885'
    else
        printf '\n[Peer]\nPublicKey = %s\nAllowedIPs = 10.85.35.1/32\nEndpoint = %s:51885\nPersistentKeepalive = 25\n' \
            "$peer" "$domain"
    fi
}
wire_install() {
    local private=$client_key i
    wire_dependencies
    if admin test -e "$wgfile"; then
        admin grep -Fxq "# Kernel Lab $role" "$wgfile" || die "existing unmanaged $wgfile"
        if [[ $role != server ]]; then
            wire_config | admin cmp -s - "$wgfile" || die "WireGuard already uses another key or domain"
        fi
    else
        local routes
        routes=$(ip -4 route show match 10.85.35.0/24)
        if mirrored_wsl && [[ $role != server ]] &&
           ip -o -4 addr show | grep -Eq ' inet 10\.85\.35\.[0-9]+/24 '; then
            # This host can itself be a storage peer. Never reuse its tunnel IP.
            ip -o -4 addr show | grep -Fq " inet $wire_ip/" && die "duplicate WireGuard address"
        elif grep -qvE '^(default |$)' <<<"$routes" || [[ -n $(ip -4 route show root 10.85.35.0/24) ]]; then
            die "subnet 10.85.35.0/24 already in use"
        fi
        if ip link show klwg &>/dev/null; then
            die "interface klwg or subnet 10.85.35.0/24 already in use"
        fi
        if [[ $role == server ]]; then private=$(wg genkey); fi
        admin install -d -m700 /etc/wireguard
        wire_config | install_input 600 "$wgfile"
    fi
    if [[ $role != server ]]; then wire_dns; fi
    mesh_routing
    if [[ $role != storage ]]; then
        install_input 644 "/etc/systemd/system/$unit.service.d/kernel-lab-wg.conf" <<'EOF'
[Unit]
Requires=wg-quick@klwg.service
After=wg-quick@klwg.service
EOF
    fi
    admin systemctl daemon-reload
    admin systemctl enable --now wg-quick@klwg.service
    ip -o -4 address show dev klwg | grep -Fq " $wire_ip/24 " || die "unexpected klwg address"
    if [[ $role == server ]]; then
        mesh_directory
    else
        admin systemctl enable --now kernel-lab-wg-dns.timer
        for ((i=0; i<30; i++)); do
            if admin wg show klwg latest-handshakes | awk -v key="$peer" '$1==key && $2>0 && systime()-$2<180 {ok=1} END {exit !ok}'; then
                mesh_client
                echo "WireGuard connected to $domain"
                return
            fi
            sleep 2
        done
        die "no WireGuard handshake. Check DNS, UDP 51885 and the invitation, then rerun this command"
    fi
}
# Keep cluster operations direct even when the caller uses a system proxy.
cluster_bypass() {
    local bypass=localhost,127.0.0.1,::1,10.42.0.0/16,10.43.0.0/16,.svc,.cluster.local
    local host=${url#https://}
    if $wire; then bypass+=,10.85.35.0/24; fi
    if [[ -n $host ]]; then bypass+=",${host%:6443}"; fi
    if [[ -n ${1:-} ]]; then bypass+=",$1"; fi
    if [[ -n ${no_proxy:-} && $no_proxy != "${NO_PROXY:-}" ]]; then
        NO_PROXY="${NO_PROXY:+$NO_PROXY,}$no_proxy"
    fi
    export NO_PROXY="${NO_PROXY:+$NO_PROXY,}$bypass"
    export no_proxy="$NO_PROXY"
}

containerd_proxy() {
    local fallback=${ALL_PROXY:-${all_proxy:-}}
    local http=${CONTAINERD_HTTP_PROXY:-${HTTP_PROXY:-${http_proxy:-$fallback}}}
    local https=${CONTAINERD_HTTPS_PROXY:-${HTTPS_PROXY:-${https_proxy:-$fallback}}}
    local bypass="${CONTAINERD_NO_PROXY:+$CONTAINERD_NO_PROXY,}$NO_PROXY"
    # Literal, single-quoted systemd EnvironmentFile values. No shell evaluation.
    local value
    for value in "$http" "$https" "$bypass"; do
        [[ $value != *"'"* && $value != *[[:cntrl:]]* ]] ||
            die "invalid proxy environment: encode quotes and control characters"
    done
    if [[ -z $http$https ]]; then return; fi
    if [[ -n $http ]]; then printf "CONTAINERD_HTTP_PROXY='%s'\n" "$http"; fi
    if [[ -n $https ]]; then printf "CONTAINERD_HTTPS_PROXY='%s'\n" "$https"; fi
    printf "CONTAINERD_NO_PROXY='%s'\n" "$bypass"
}

install_proxy() {
    # Missing environment on a retry must not erase an existing node's proxy.
    if [[ -z $proxy_env ]]; then return; fi
    local file=/etc/rancher/k3s/kernel-lab-proxy.env
    local dropin=/etc/systemd/system/$unit.service.d/kernel-lab-proxy.conf
    local config
    config=$(printf '[Service]\nEnvironmentFile=%s' "$file")
    if admin test -e "$dropin"; then
        admin cmp -s - "$dropin" <<<"$config" || die "refusing to replace $dropin"
        if admin cmp -s - "$file" <<<"$proxy_env"; then return; fi
    fi
    install_input 600 "$file" <<<"$proxy_env"
    install_input 644 "$dropin" <<<"$config"
    admin systemctl daemon-reload
    if systemctl is-active --quiet "$unit"; then
        echo "Proxy saved. Drain this node and restart $unit to apply the change."
    fi
}

native_plan() {
    local ip4
    unit=k3s
    args=(server --node-name lab-server '--disable=traefik,servicelb' --write-kubeconfig-mode=600
          --kube-apiserver-arg=feature-gates=MutatingAdmissionPolicy=true
          --kube-apiserver-arg=runtime-config=admissionregistration.k8s.io/v1beta1=true)
    if [[ $role == client ]]; then
        unit='k3s-agent'
        args=(agent --server "$url" --token-file /etc/rancher/k3s/kernel-lab.token)
        if [[ -n $name ]]; then args+=(--node-name "$name"); fi
    fi
    args+=(--node-label kernel-lab.dev/worker=true --kubelet-arg=fail-swap-on=false)
    if $wire; then
        echo "WireGuard · klwg · $wire_ip/24 · UDP 51885"
        args+=(--flannel-iface klwg --node-ip "$wire_ip" --bind-address "$wire_ip"
               --kube-proxy-arg=nodeport-addresses=10.85.35.0/24)
        if [[ $role == server ]]; then args+=(--advertise-address "$wire_ip" --tls-san "$wire_ip"); fi
    elif [[ -n $iface ]]; then
        command -v ip >/dev/null || die "install iproute2"
        [[ $iface =~ ^[[:alnum:]][[:alnum:]_.-]{0,14}$ ]] || die "invalid interface"
        ip4=$(ip -o -4 address show dev "$iface" scope global | awk 'NR==1 {split($4,a,"/");print a[1]}')
        [[ -n $ip4 ]] || die "no IPv4 address on $iface"
        args+=(--flannel-iface "$iface" --node-ip "$ip4")
    fi
    cluster_bypass "${ip4:-}"
    proxy_env=$(containerd_proxy)
    if [[ -n $proxy_env ]]; then echo "containerd · 使用本机代理"; fi
    printf 'K3s %s · %s\n' "$version" "${args[*]}"
}
# Only the retired, marked Kernel Lab worker installer is eligible for this
# migration. Never uninstall arbitrary K3s hosts or active storage.
replace_legacy_worker() {
    local old_name confirm f mounts storage
    if ! admin test -f /etc/rancher/k3s/kernel-lab-worker; then return; fi
    [[ $interactive == true && $wire == true ]] || die "旧客户端需要在终端里使用新的 WireGuard 邀请重装"
    [[ -x /usr/local/bin/k3s-agent-uninstall.sh && ! -e /etc/systemd/system/k3s.service &&
       ! -d /var/lib/rancher/k3s/server ]] || die "无法确认这是独立的 K3s 工作节点"
    # shellcheck disable=SC2016 # awk field references
    old_name=$(admin awk '$1=="node-name:" {print $2}' /etc/rancher/k3s/config.yaml)
    [[ $old_name =~ ^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$ ]] || die "旧节点名称异常"
    admin grep -Fxq "node-ip: $wire_ip" /etc/rancher/k3s/config.yaml ||
        die "请先在 server 撤销旧节点，再为原地址签发新密钥"
    mounts=$(findmnt -nr -o TARGET,FSTYPE)
    if awk '$1 ~ /^\/var\/lib\/(kubelet|rancher\/k3s)(\/|$)/ && $2!="tmpfs" {busy=1} END {exit !busy}' <<<"$mounts"; then
        die "仍有挂载，请先在 server 排空此节点并卸载共享卷"
    fi
    if admin test -d /var/lib/rancher/k3s/storage; then
        storage=$(admin find /var/lib/rancher/k3s/storage -mindepth 1 -maxdepth 1 -print -quit)
        [[ -z $storage ]] || die "此节点仍有本地卷，请在 server 处理后重试"
    fi
    echo "检测到旧版 client $old_name。重装会删除本机旧 K3s、klwg 配置及容器数据。"
    prompt "确认 server 已排空并移除此节点后，输入 REINSTALL 继续，回车取消 "
    confirm=$answer
    [[ $confirm == REINSTALL ]] || die "已取消，保留旧节点"
    admin systemctl stop k3s-agent
    admin /usr/local/bin/k3s-agent-uninstall.sh >/dev/null 2>&1 || die "K3s 卸载失败"
    if [[ -f /etc/systemd/system/kernel-lab-wg-dns.timer ]]; then
        admin systemctl disable --now kernel-lab-wg-dns.timer
        admin systemctl stop kernel-lab-wg-dns.service
    fi
    admin systemctl disable --now wg-quick@klwg.service
    for f in /etc/rancher/node/password /etc/systemd/system/k3s-agent.service.d/klwg.conf \
        /etc/systemd/system/kernel-lab-wg-dns.{service,timer} "$wgfile" "$wgfile.before-dns"; do
        if admin test -f "$f"; then admin unlink "$f"; fi
    done
    if admin test -d /etc/rancher/node; then admin rmdir /etc/rancher/node; fi
    admin systemctl daemon-reload
    echo "旧客户端已卸载"
}
# Keep locally supplied worker images, including any pre-staged release archives.
worker_images() {
    local dir=$data/client/images f hash
    [[ -s $dir/SHA256SUMS && ! -L $dir/SHA256SUMS ]] || die "invalid offline image list"
    while read -r hash f || [[ -n $hash ]]; do
        [[ $hash =~ ^[0-9a-f]{64}$ && $f =~ ^[A-Za-z0-9_-][A-Za-z0-9_.-]*\.tar\.zst$ &&
           -f $dir/$f && ! -L $dir/$f ]] || die "invalid offline image list"
        printf '%s  %s\n' "$hash" "$dir/$f" | sha256sum -c --status || die "checksum mismatch: $f"
        images+=("$dir/$f")
    done <"$dir/SHA256SUMS"
    ((${#images[@]})) || die "empty offline image list"
}
image_archive() {
    local name=$1 hash=$2 base=$3 f
    if $check; then echo "K3s image archive · $name"; fi
    for f in "${images[@]}"; do
        if [[ ${f##*/} == "$name" ]]; then
            printf '%s  %s\n' "$hash" "$f" | sha256sum -c --status || die "checksum mismatch: $name"
            return
        fi
    done
    if $check; then return; fi
    download "$name" "$hash" "$base/$name"
    images+=("$cache/$name")
}
get_images() {
    if ! $offline_images; then echo "containerd · 按需拉取镜像"; return; fi
    local release=${version/+/%2B}
    local digest=f4d8b877350eac327e5851826317efc9e884339d558bc842d28a112f4230b3e6
    if [[ $role == client && -e $data/client/images/SHA256SUMS ]]; then
        worker_images
    fi
    if [[ $arch == arm64 ]]; then
        digest=8b331d24f6e62c1fb3f749c76b7d209f5e32632f2f0c0faf018cba6609aa3ad7
    fi
    image_archive "k3s-airgap-images-$arch.tar.zst" "$digest" \
        "https://github.com/k3s-io/k3s/releases/download/$release"
    if [[ $arch == amd64 ]]; then
        image_archive "kernel-lab-runtime-$image_version-amd64.tar.zst" \
            fa0ad4ae8f1c711c66b74ba707a846a8f9970e19789dfa647904cff632dc49c4 "$releases/v$image_version"
    fi
    if [[ $role == server ]]; then
        image_archive "kernel-lab-control-$image_version-amd64.tar.zst" \
            5a120a8eb77e28360c56b968fd5263a7fd45506d70ee7512b2535677169c670d "$releases/v$image_version"
    fi
}
install_images() {
    local dest=/var/lib/rancher/k3s/agent/images f target temp
    admin install -d -m700 "$dest"
    if ! admin test -e "$dest/.cache.json"; then admin touch "$dest/.cache.json"; fi
    for f in "${images[@]}"; do
        target=$dest/${f##*/}
        # Keep the mtime K3s cached. A running K3s also watches this directory,
        # so a replacement must become visible only after the copy is complete.
        if admin cmp -s "$f" "$target"; then continue; fi
        temp=$(admin mktemp "$dest.XXXXXXXX")
        if ! admin install -m600 "$f" "$temp" || ! admin mv -T "$temp" "$target"; then
            admin unlink "$temp"
            die "could not install ${f##*/}"
        fi
    done
    echo "K3s · 已校验并放置 ${#images[@]} 个离线镜像包"
}
native_install() {
    local marker=/etc/rancher/k3s/kernel-lab.install fingerprint
    # Complete and verify downloads before stopping or removing a legacy worker.
    get_images
    # Validate through the same sudo policy as the install commands (also on cloud images).
    admin true
    if [[ $role == client ]] && ! admin test -f "$marker"; then
        if admin test -d /etc/rancher/k3s; then replace_legacy_worker; fi
    fi
    fingerprint=$(printf '%s\n' "$version" "${args[@]}" "${token:0:67}" | sha256sum | cut -d' ' -f1)
    if admin test -f "$marker"; then
        [[ $(admin cat "$marker") == "$fingerprint" ]] || die "existing node has different cluster or settings"
    else
        for path in "$k3s" /etc/rancher/k3s /var/lib/rancher/k3s/{server,agent/kubelet.kubeconfig} /etc/rancher/node \
            "/etc/systemd/system/$unit.service.d/kernel-lab-proxy.conf" \
            /etc/systemd/system/k3s{,-agent}.service; do
            if admin test -e "$path" || admin test -L "$path"; then die "existing installation at $path; refusing to replace it"; fi
        done
        if $wire; then
            local paths=("$wgfile" /sys/class/net/klwg "/etc/systemd/system/$unit.service.d/kernel-lab-wg.conf")
            if [[ $role == client ]]; then
                paths+=(/etc/systemd/system/kernel-lab-wg-dns.{service,timer} /usr/local/lib/kernel-lab/reresolve-dns.sh)
            fi
            for path in "${paths[@]}"; do
                if admin test -e "$path" || admin test -L "$path"; then die "refusing to replace $path"; fi
            done
        fi
        # The regular user runs k3s token with a private kubeconfig. Allow the CLI to
        # check for config.yaml.d without granting directory listing or file access.
        admin install -d -m711 /etc/rancher/k3s
        printf '%s\n' "$fingerprint" | install_input 600 "$marker"
    fi
    if $wire; then wire_install; fi
    install_proxy
    if $offline_images; then install_images; fi
    if systemctl is-active --quiet "$unit"; then
        echo "Keeping the running $unit service"
        return
    fi
    if [[ $role == client ]]; then
        printf '%s\n' "$token" | install_input 600 /etc/rancher/k3s/kernel-lab.token
    fi
    admin install -m755 "$k3s_binary" "$k3s"
    echo "Starting $unit. First boot may take several minutes. Check journalctl -u $unit if needed."
    admin env -i PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin HOME=/root \
        INSTALL_K3S_SKIP_DOWNLOAD=true INSTALL_K3S_SYMLINK=skip \
        /bin/sh "$cache/k3s-install.sh" "${args[@]}"
    systemctl is-active --quiet "$unit" || die "$unit did not start"
}
client_install() {
    if $interactive; then ask_client; fi
    if $prepare; then
        [[ -z $domain && -z $join && -z $name && -z $iface ]] || die "--prepare cannot be combined with join settings"
        if $check; then get_images; echo "Client only. No connection made."; return; fi
        if [[ -e $k3s || -d /etc/rancher/k3s ]]; then
            echo "检测到已安装的 K3s，保留现有节点。"
            return
        fi
        cache=$data/client
        get_k3s
        get_images
        chmod 700 "$k3s_binary"
        echo "客户端已安装到 $data/client。尚未连接集群，重新运行安装程序即可加入。"
        return
    fi
    if $check && [[ -z $join && -z $domain && -z $code ]]; then
        command -v curl >/dev/null || die "install curl and ca-certificates"
        get_images
        echo "Platform ready. Pass --join FILE to also check the invitation."
        return
    fi
    read_invite
    native_plan
    if [[ $arch != amd64 ]]; then
        echo "Only compatible workloads can run here. The current Kernel Lab template selects amd64."
    fi
    if $check; then get_images; echo "Invitation format OK. No connection made."; return; fi
    if [[ -e $conf/k3s || -d $conf/cluster ]]; then die "server configuration exists on this host"; fi
    if $wire; then
        getent ahosts "$domain" >/dev/null || die "cannot resolve $domain from this client"
    fi
    if [[ -f $data/client/k3s-install.sh ]]; then cache=$data/client; fi
    get_k3s
    native_install
    echo "K3s agent started. Confirm Ready on the server. No Kernel Lab server was installed."
}
storage_install() {
    read_invite
    if $check; then echo "Storage invitation OK. No K3s access."; return; fi
    getent ahosts "$domain" >/dev/null || die "cannot resolve $domain"
    wire_install
    echo "Storage peer ready at $wire_ip. Publish a read-only SMB share on klwg."
}

volume_install() {
    [[ -n $node && -n $share && -n $claim && -f $credentials ]] ||
        die "supply --node, --share, --claim and --credentials"
    export PATH="$data/server/bin:$PATH" KUBECONFIG="$kubeconfig"
    [[ -r $kubeconfig ]] && command -v kubectl >/dev/null || die "run volume on the server"
    server_source
    if [[ -z $(kubectl get csidriver smb.csi.k8s.io --ignore-not-found -o name) ]]; then
        $check && die "SMB CSI not installed. Running without --check installs the driver"
        command -v helm >/dev/null || die "install Helm or provision the SMB CSI driver"
        local chart=csi-driver-smb-1.20.4.tgz
        download "$chart" 27116d0a703d9b7dee87ae65a0ffc95d47dfa4092b0191f1bb7e7cab79abb7f0 \
            "https://raw.githubusercontent.com/kubernetes-csi/csi-driver-smb/master/charts/v1.20.4/$chart"
        helm upgrade --install csi-driver-smb "$cache/$chart" --namespace kube-system \
            --set windows.enabled=false --wait --timeout 5m
    fi
    local flags=()
    if $check; then flags+=(--check); fi
    python3 "$src/deploy/k3s/storage.py" --node "$node" --share "$share" --claim "$claim" \
        --credentials "$credentials" --node-label "$node_label" --directory "$directory" "${flags[@]}"
}

main() {
    token=
    if [[ $role == menu ]]; then choose_role; fi
    platform
    case $role in
        storage) storage_install ;;
        volume) volume_install ;;
        mesh) mesh_upgrade ;;
        invite) invite ;;
        client) client_install ;;
        server)
            if $interactive && [[ -s $kubeconfig ]]; then
                echo "检测到现有 server，保留现有部署。"
                ask_invite
                return
            fi
            if $interactive && [[ ! -e $conf/config.toml ]]; then
                prompt '独立 Pod 执行器镜像（需含 codex-exec-server，回车仅启用命令池） '
                executor_image=$answer
            fi
            if [[ -n $executor_image ]]; then
                [[ $executor_image != *//* && $executor_image =~ ^[a-z0-9][a-z0-9./:_-]*(:[A-Za-z0-9_.-]+|@sha256:[a-f0-9]{64})$ ]] ||
                    die "expected a tagged executor image or sha256 digest"
                [[ ! -e $conf/config.toml ]] || die "existing config preserved; configure [executor] in $conf/config.toml"
            fi
            server_source
            # shellcheck source=deploy/install-server.sh
            source "$src/deploy/install-server.sh"
            install_server
            if $interactive && ! $check; then ask_invite; fi ;;
    esac
}
# Keep this last. All function definitions must arrive before any installation.
main
