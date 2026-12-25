"""Exercise the standalone CLI with private fixtures, no cluster and no sudo."""

import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from kernel_lab.config import Settings

ROOT = Path(__file__).resolve().parents[1]
ENDPOINT = "https://lab.example.test:6443"
VERSION = "v1.35.12+k3s1"
IMAGE_VERSION = "0.1.1"
# An inert format fixture, not a cluster credential.
INVITATION = "K10" + "b" * 64 + "::" + "x" * 6 + "." + "z" * 16


def executable(path, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/bash\nset -eu\n" + body + "\n")
    path.chmod(0o700)


@pytest.fixture()
def installer(tmp_path):
    # Clients must be usable with this one file outside the checkout.
    script = tmp_path / "install.sh"
    shutil.copyfile(ROOT / "install.sh", script)
    tools = tmp_path / "bin"
    executable(
        tools / "uname",
        """case "$1" in
        -s) echo Linux ;;
        -m) echo "$ARCH" ;;
        -r) echo "$KERNEL" ;;
    esac""",
    )
    executable(
        tools / "cat", 'if [[ "$1" == /proc/1/comm ]]; then echo "$INIT"; else exec /bin/cat "$@"; fi'
    )
    for tool in ("sudo", "systemctl", "curl", "python3"):
        executable(tools / tool, 'touch "$HOME/unexpected"; exit 99')

    def invoke(*args, kernel="6.8.0-ubuntu", init="systemd", arch="x86_64", ok=True, proxy=None):
        env = dict(
            HOME=str(tmp_path), PATH=f"{tools}:/usr/bin:/bin", KERNEL=kernel, INIT=init, ARCH=arch
        )
        env.update(proxy or {})
        result = subprocess.run(
            ["/bin/bash", str(script), *args], env=env, cwd=tmp_path, capture_output=True, text=True
        )
        output = result.stdout + result.stderr
        assert INVITATION not in output
        assert WORKER_PRIVATE not in output
        assert (result.returncode == 0) is ok, output
        assert not (tmp_path / "unexpected").exists()
        return output

    return invoke


def test_invite_and_standalone_client(tmp_path, installer):
    cfg = tmp_path / ".config/kernel-lab/k3s"
    cfg.parent.mkdir(parents=True)
    cfg.touch()
    executable(
        tmp_path / ".local/share/kernel-lab/cluster-setup/bin/k3s",
        f"""[[ $NO_PROXY == "$no_proxy" && $NO_PROXY == *lab.example.test* ]]
        [[ $NO_PROXY == *127.0.0.1* && $NO_PROXY == *10.43.0.0/16* ]]
        case "$1" in
        kubectl) echo '{{"gitVersion":"{VERSION}"}}' ;;
        token)
            [[ "$2" == create && "$3" == --kubeconfig && "$4" == "$HOME/.config/kernel-lab/k3s" ]]
            [[ "$5" == --ttl && "$6" == 1h ]]
            echo '{INVITATION}' ;;
        *) exit 2 ;;
        esac""",
    )
    dest = tmp_path / "new node.join"
    args = ("invite", "--url", ENDPOINT, "--out", dest)
    installer(*args, "--check")
    assert not dest.exists()
    installer(*args)
    assert dest.stat().st_mode & 0o777 == 0o600
    assert dest.read_text().splitlines() == [VERSION, ENDPOINT, INVITATION]
    installer(*args, ok=False)
    plan = installer("client", "--join", dest, "--name", "lab-wsl", "--check", kernel="6.6-WSL2")
    assert "WSL2/amd64" in plan
    assert f"agent --server {ENDPOINT}" in plan
    assert "--node-name lab-wsl" in plan and "kernel-lab.dev/worker=true" in plan
    assert "--token-file " in plan and "kubeconfig" not in plan
    assert not (tmp_path / ".local/share/kernel-lab/server").exists()
    assert "server configuration exists" in installer("client", "--join", dest, ok=False)


@pytest.mark.parametrize(
    "url,token",
    [
        ("http://lab.example.test:6443", INVITATION),
        ("https://bad:password@lab.example.test:6443", INVITATION),
        ("https://127.0.0.1:6443", INVITATION),
        (ENDPOINT, "K10" + "b" * 64 + "::server:do-not-use"),
        (ENDPOINT, INVITATION + "\ntouch unexpected"),
        (ENDPOINT, "$(touch unexpected)"),
    ],
)
def test_invalid_join_never_executes_input(tmp_path, installer, url, token):
    path = tmp_path / "untrusted"
    path.write_text(f"{VERSION}\n{url}\n{token}\n")
    path.chmod(0o600)
    installer("client", "--join", path, ok=False)


def test_platform_and_owner_guards(installer, tmp_path):
    assert "Linux/amd64" in installer("client", "--check")
    assert "WSL1" in installer("client", "--check", kernel="4.4-Microsoft", ok=False)
    assert "PID 1" in installer(
        "client", "--check", kernel="6.1-microsoft-standard-WSL2", init="init", ok=False
    )
    path = tmp_path / "open"
    path.write_text(f"{VERSION}\n{ENDPOINT}\n{INVITATION}\n")
    path.chmod(0o644)
    assert "chmod 600" in installer("client", "--join", path, ok=False)
    path.chmod(0o600)
    installer("client", "--join", path, "--name", "--unsafe", ok=False)
    installer("client", "--local", ok=False)
    installer("server", "--local", "--existing", ok=False)


@pytest.mark.parametrize(
    "mode,images", [("local", ""), ("new", ""), ("new", IMAGE_VERSION), ("existing", "")]
)
def test_first_install_config(mode, images, tmp_path):
    home = tmp_path / 'Operator "lab"'
    config = home / ".config/kernel-lab/config.toml"
    config.parent.mkdir(parents=True)
    command = [sys.executable, ROOT / "deploy/init-server.py", mode, images]
    env = dict(os.environ, HOME=str(home))
    subprocess.run(command, env=env, check=True)
    settings = Settings.load(config)
    assert settings.projects["vector"].repo == home / ".local/share/kernel-lab/vector"
    assert settings.projects["vector"].use_pool == (mode != "local")
    if mode != "local":
        assert settings.pool.key_file == config.parent / "pool.key"
        if images:
            assert settings.pool.image == f"localhost/kernel-lab-cxx:{IMAGE_VERSION}"
        else:
            assert settings.pool.image == "docker.io/library/gcc:14-bookworm"
    else:
        assert settings.pool is None
    config.write_text("# user configuration\n")
    assert subprocess.run(command, env=env, capture_output=True).returncode != 0
    assert config.read_text() == "# user configuration\n"


# WireGuard base64 fixtures are format-only. No WireGuard binary or privileges needed.
WIRE_URL = "https://10.85.35.1:6443"
SERVER_PUB = "s" * 42 + "A="
WORKER_PUB = "w" * 42 + "A="
WORKER_PRIVATE = "p" * 42 + "A="


def wire_file(path, *, url=WIRE_URL, ip="10.85.35.2", pub=SERVER_PUB, key=WORKER_PRIVATE):
    path.write_text(f"{VERSION}\n{url}\n{INVITATION}\n{ip}\n{pub}\n{key}\n")
    path.chmod(0o600)
    return path


@pytest.mark.parametrize("kernel", ["6.8.0", "6.6-microsoft-standard-WSL2"])
def test_wireguard_standalone_client(installer, tmp_path, kernel):
    join = wire_file(tmp_path / "new.join")
    output = installer(
        "client", "--server", "lab.example.test", "--join", join, "--check", kernel=kernel
    )
    assert "agent --server " + WIRE_URL in output
    assert "--flannel-iface klwg --node-ip 10.85.35.2 --bind-address 10.85.35.2" in output
    assert "--node-name lab-worker-2" in output
    assert "按需拉取" in output and ".tar.zst" not in output
    assert "使用本机代理" not in output
    assert not (tmp_path / ".config").exists()


@pytest.mark.parametrize(
    "name", ["HTTP_PROXY", "https_proxy", "ALL_PROXY", "all_proxy", "CONTAINERD_HTTPS_PROXY"]
)
def test_proxy_plan_is_private(installer, tmp_path, name):
    args = ("client", "--server", "lab.example.test", "--join", wire_file(tmp_path / "node"), "--check")
    proxy = "http://operator:private%20value@proxy.test:3128"
    out = installer(*args, proxy={name: proxy, "no_proxy": "internal.test"})
    assert "使用本机代理" in out and ".tar.zst" not in out
    assert "private" not in out and "proxy.test" not in out and "internal.test" not in out
    out = installer(*args, "--offline-images", proxy={name: proxy})
    assert f"kernel-lab-runtime-{IMAGE_VERSION}-amd64.tar.zst" in out
    assert "private" not in out


@pytest.mark.parametrize("name", ["HTTPS_PROXY", "CONTAINERD_HTTP_PROXY", "no_proxy", "NO_PROXY"])
@pytest.mark.parametrize("bad", ["private'\nOTHER=1", "private'", "private\rvalue"])
def test_proxy_file_rejects_unsafe_input(installer, tmp_path, name, bad):
    args = ("client", "--server", "lab.example.test", "--join", wire_file(tmp_path / "node"), "--check")
    out = installer(*args, proxy={name: bad}, ok=False)
    assert "invalid proxy environment" in out and "private" not in out


def test_offline_images_require_native_k3s(installer):
    for mode in ("--existing", "--local"):
        installer("server", mode, "--offline-images", "--check", ok=False)
    installer("invite", "--offline-images", "--check", ok=False)


def test_server_and_tunnel_keep_the_cluster_direct(tmp_path):
    command = """
    set -euo pipefail
    umask 077
    src=$PWD data=$HOME/.local/share/kernel-lab mode=new start=false
    source deploy/install-server.sh
    mkdir -p "$server"
    install_units
    """
    bypass = "private.example.test,127.0.0.1,10.85.35.0/24"
    env = dict(HOME=str(tmp_path), NO_PROXY=bypass, HTTPS_PROXY="http://private-proxy.test:8080")
    subprocess.run(["bash", "-c", command], cwd=ROOT, env=env, check=True)
    settings = tmp_path / ".local/share/kernel-lab/server/cluster.env"
    assert settings.read_text() == f"NO_PROXY='{bypass}'\nno_proxy='{bypass}'\n"
    for unit in ("kernel-lab", "kernel-lab-tunnel"):
        service = (tmp_path / f".config/systemd/user/{unit}.service").read_text()
        assert "EnvironmentFile=%h/.local/share/kernel-lab/server/cluster.env" in service
        assert "private-proxy.test" not in service


def test_image_plan_matches_architecture_and_is_read_only(installer, tmp_path):
    assert ".tar.zst" not in installer("client", "--prepare", "--check")
    args = ("client", "--prepare", "--offline-images", "--check")
    output = installer(*args)
    assert "k3s-airgap-images-amd64.tar.zst" in output
    assert f"kernel-lab-runtime-{IMAGE_VERSION}-amd64.tar.zst" in output
    assert "kernel-lab-control" not in output
    arm = installer(*args, arch="aarch64")
    assert "k3s-airgap-images-arm64.tar.zst" in arm
    assert "amd64.tar.zst" not in arm
    assert not (tmp_path / ".local").exists()


def test_worker_archives_supplement_but_cannot_replace_pinned_images(installer, tmp_path):
    d = tmp_path / ".local/share/kernel-lab/client/images"
    d.mkdir(parents=True)
    args = ("client", "--prepare", "--offline-images", "--check")
    data = b"offline fixture"
    digest = hashlib.sha256(data).hexdigest()
    manifest = d / "SHA256SUMS"
    extra = d / "extra.tar.zst"
    extra.write_bytes(data)
    manifest.write_text(f"{digest}  {extra.name}")
    assert "kernel-lab-runtime" in installer(*args)
    extra.write_bytes(b"truncated")
    assert ".tar.zst" not in installer("client", "--prepare", "--check")
    assert "checksum mismatch" in installer(*args, ok=False)
    reserved = d / "k3s-airgap-images-amd64.tar.zst"
    reserved.write_bytes(data)
    manifest.write_text(f"{digest}  {reserved.name}\n")
    assert "checksum mismatch" in installer(*args, ok=False)
    manifest.write_text(f"{digest}  ../outside.tar.zst\n")
    assert "invalid offline image list" in installer(*args, ok=False)
    manifest.write_text("")
    assert "invalid offline image list" in installer(*args, ok=False)


def test_k3s_api_download_rejects_wrong_content_before_sudo(installer, tmp_path):
    executable(tmp_path / "bin/getent", "exit 0")
    executable(
        tmp_path / "bin/curl",
        """printf '%s\\n' "$@" > "$HOME/request"
        printf '{"type":"file"}' > "${!#}" """,
    )
    join = wire_file(tmp_path / "client.join")
    output = installer("client", "--server", "localhost.localdomain", "--join", join, ok=False)
    assert "checksum mismatch: k3s-install.sh" in output
    args = (tmp_path / "request").read_text().splitlines()
    assert "Accept: application/vnd.github.raw+json" in args
    assert (
        f"https://api.github.com/repos/k3s-io/k3s/contents/install.sh?ref={VERSION.replace('+', '%2B')}"
        in args
    )
    assert not list((tmp_path / ".cache/kernel-lab/downloads").iterdir())


def test_forward_rules_are_limited_to_the_private_interface_and_removed_on_stop(tmp_path):
    # Capture the actual systemd drop-in without touching a host firewall.
    command = r"""
    set -euo pipefail
    data=$HOME
    source deploy/install-server.sh
    systemctl() { return 1; }
    admin() {
        case $1 in
            test) return 1 ;;
            install) cat ;;
            *) exit 9 ;;
        esac
    }
    wire_forwarding
    """
    out = subprocess.check_output(
        ["bash", "-c", command], cwd=ROOT, env={"HOME": str(tmp_path)}, text=True
    )
    start = "ExecStartPost=iptables -w 10 -A FORWARD "
    stop = "ExecStopPost=-iptables -w 10 -D FORWARD "
    rules = [line[len(start) :] for line in out.splitlines() if line.startswith(start)]
    assert len(rules) == 3
    assert [line[len(stop) :] for line in out.splitlines() if line.startswith(stop)] == rules
    for rule in rules:
        assert rule.startswith("-i klwg -o klwg -s 10.85.35.0/24 -d 10.85.35.0/24 ")
        assert rule.endswith(" -j ACCEPT")
    assert {rule.split(" -p ")[1].removesuffix(" -j ACCEPT") for rule in rules} == {
        "udp --dport 8472",
        "tcp --dport 10250",
        "tcp --sport 10250 -m conntrack --ctstate ESTABLISHED",
    }
    assert "net.ipv4.conf.klwg.forwarding=1" in out
    assert "ip_forward=" not in out and " -P " not in out


@pytest.mark.parametrize(
    "domain",
    [
        "127.0.0.1",
        "[2001:db8::1]",
        "host",
        "a..b",
        ".a.b",
        "bad-.b",
        "host.test:51885",
        "https://host.test",
        "host.test\nPostUp = touch unexpected",
        "$(touch unexpected).test",
    ],
)
def test_wireguard_requires_dns_name(installer, tmp_path, domain):
    join = wire_file(tmp_path / "bad.join")
    installer("client", "--server", domain, "--join", join, "--check", ok=False)


@pytest.mark.parametrize(
    "changes",
    [
        {"ip": "10.85.35.1"},
        {"ip": "10.85.35.255"},
        {"ip": "10.85.36.2"},
        {"ip": "10.85.35.02"},
        {"ip": "10.85.35.2/0"},
        {"ip": "10.85.35.$(touch unexpected)"},
        {"url": ENDPOINT},
        {"key": "not-a-key"},
        {"pub": "A" * 43 + "="},
        {"key": WORKER_PRIVATE + "\nPostUp = touch unexpected"},
    ],
)
def test_wireguard_rejects_untrusted_settings(installer, tmp_path, changes):
    join = wire_file(tmp_path / "bad.join", **changes)
    installer("client", "--server", "lab.example.test", "--join", join, "--check", ok=False)


def test_wireguard_is_explicit_and_exclusive(installer, tmp_path):
    join = wire_file(tmp_path / "test.join")
    installer("client", "--join", join, "--check", ok=False)
    client = ("client", "--join", join, "--server", "lab.example.test", "--check")
    installer(*client, "--interface", "wg0", ok=False)
    join.write_text(f"{VERSION}\n{ENDPOINT}\n{INVITATION}\n")
    installer(*client, ok=False)
    for flags in (("--existing",), ("--local",), ("--interface", "wg0")):
        installer("server", "--wireguard", *flags, "--check", ok=False)
    installer("invite", "--wireguard", "--url", ENDPOINT, "--out", tmp_path / "out", ok=False)


@pytest.mark.parametrize("one_line", [True, False])
def test_wireguard_issuer_preserves_live_peers(installer, tmp_path, one_line):
    config = tmp_path / ".config/kernel-lab"
    cluster = config / "cluster"
    cluster.mkdir(parents=True)
    (config / "k3s").touch()
    (cluster / "compose.yaml").touch()
    file = cluster / "klwg.conf"
    old_peer = "b" * 42 + "A="
    existing = f"[Interface]\nAddress = 10.85.35.1/24\nListenPort = 51885\n\n[Peer]\nPublicKey = {old_peer}\nAllowedIPs = 10.85.35.2/32\n"
    file.write_text(existing)
    executable(
        tmp_path / ".local/share/kernel-lab/cluster-setup/bin/k3s",
        f"""case "$*" in
        *--raw=/version) echo '{{"gitVersion":"{VERSION}"}}' ;;
        *"get node lab-server"*) echo 10.85.35.1 ;;
        "token create"*) touch "$HOME/issued"; echo '{INVITATION}' ;;
        *) exit 2 ;;
        esac""",
    )
    executable(
        tmp_path / "bin/docker",
        f"""[[ "$1" = compose && "$4 $5 $6 $7" = "exec -T vpn wg" ]]
        shift 7
        case "$*" in
            "show klwg listen-port") echo 51885 ;;
            "show klwg public-key") echo '{SERVER_PUB}' ;;
            "show klwg allowed-ips") printf '%s\\t%s\\n' '{old_peer}' '10.85.35.2/32' ;;
            genkey) echo '{WORKER_PRIVATE}' ;;
            pubkey) read -r key; [[ $key = '{WORKER_PRIVATE}' ]]; echo '{WORKER_PUB}' ;;
            "set klwg peer {WORKER_PUB} allowed-ips 10.85.35.3/32")
                if [[ -e $HOME/fail ]]; then exit 1; fi
                touch "$HOME/registered" ;;
            *) exit 2 ;;
        esac""",
    )
    out = tmp_path / "new worker.join"
    args = ("invite", "--wireguard", "--out", out)
    if one_line:
        args += ("--server", "lab.example.test", "--name", "lab-worker-30")
    assert "10.85.35.3" in installer(*args, "--check")
    assert not out.exists() and not (tmp_path / "issued").exists()
    assert file.read_text() == existing
    fail = tmp_path / "fail"
    fail.touch()
    installer(*args, ok=False)
    assert not out.exists() and file.read_text() == existing
    assert not list(tmp_path.glob(".kl-join.*"))
    assert not list(cluster.glob("klwg.conf.*"))
    fail.unlink()
    installer(*args)
    assert (tmp_path / "registered").exists()
    assert (
        file.read_text()
        == existing + f"\n[Peer]\nPublicKey = {WORKER_PUB}\nAllowedIPs = 10.85.35.3/32\n"
    )
    assert out.stat().st_mode & 0o777 == file.stat().st_mode & 0o777 == 0o600
    if one_line:
        assert out.read_text().startswith("KL1-")
        assert len(out.read_text().splitlines()) == 1
        result = installer("client", "--join", out, "--check")
        assert "--node-name lab-worker-30" in result and "10.85.35.3" in result
    else:
        assert out.read_text().splitlines() == [
            VERSION,
            WIRE_URL,
            INVITATION,
            "10.85.35.3",
            SERVER_PUB,
            WORKER_PRIVATE,
        ]
    installer("client", "--join", out, "--server", "lab.example.test", "--check")
    installer(*args, ok=False)
    # The fake live interface still reports only the old peer. Never reuse its next address.
    result = installer("invite", "--wireguard", "--out", tmp_path / "second", ok=False)
    assert "peers differ" in result


def encoded_invitation(tmp_path, *fields):
    import base64

    text = wire_file(tmp_path / "plain.join").read_text() + "\n".join(fields) + "\n"
    return "KL1-" + base64.b64encode(text.encode()).decode()


def test_compact_key_roundtrip(installer, tmp_path):
    path = tmp_path / "node.join"
    key = encoded_invitation(tmp_path, "lab.example.test", "worker-22")
    path.write_text(key + "\n")
    path.chmod(0o600)
    plan = installer("client", "--join", path, "--check")
    assert key not in plan
    assert "lab-worker-2" not in plan and "--node-name worker-22" in plan
    installer("client", "--join", path, "--server", "other.test", "--check", ok=False)
    installer("client", "--join", path, "--name", "other-name", "--check", ok=False)
    installer("client", "--join", path, "--prepare", "--check", ok=False)
    installer("client", "--prepare", "--check")
    for bad in (
        "KL1-???",
        key + "\nextra",
        encoded_invitation(tmp_path, "bad domain"),
        encoded_invitation(tmp_path, "a.test", "--flag"),
        encoded_invitation(tmp_path, "a.test", "ok", "unexpected"),
    ):
        path.write_text(bad)
        installer("client", "--join", path, "--check", ok=False)


def menu(tmp_path, *steps, flags=()):
    """Use a real controlling terminal while bash reads the program from a pipe."""
    import pty
    import select
    import signal

    pid, fd = pty.fork()
    if pid == 0:
        os.chdir(tmp_path)
        script = os.open(tmp_path / "install.sh", os.O_RDONLY)
        os.dup2(script, 0)
        os.execve(
            "/bin/bash",
            ["bash", "-s", "--", "menu", "--check", *flags],
            dict(
                HOME=str(tmp_path),
                PATH=f"{tmp_path}/bin:/usr/bin:/bin",
                KERNEL="6.8",
                INIT="systemd",
                ARCH="x86_64",
            ),
        )
    output = b""
    done = False
    try:
        for question, answer in steps:
            while question.encode() not in output:
                if not select.select([fd], [], [], 5)[0]:
                    pytest.fail("No installer prompt")
                output += os.read(fd, 4096)
            os.write(fd, answer.encode() + b"\n")
        while select.select([fd], [], [], 5)[0]:
            try:
                part = os.read(fd, 4096)
            except OSError:
                break
            if not part:
                break
            output += part
        else:
            pytest.fail("Interactive installer did not finish")
        _, status = os.waitpid(pid, 0)
        done = True
        assert os.waitstatus_to_exitcode(status) == 0, output.decode()
        assert not (tmp_path / "unexpected").exists()
        return output.decode()
    finally:
        if not done:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
        os.close(fd)


def test_interactive_install_from_stdin(installer, tmp_path):
    prompt = "选择安装角色"
    key = encoded_invitation(tmp_path, "lab.example.test")
    assert "Client only" in menu(tmp_path, (prompt, "2"), ("粘贴密钥", ""))
    result = menu(tmp_path, (prompt, "client"), ("粘贴密钥", key))
    assert key not in result and WORKER_PRIVATE not in result and INVITATION not in result
    assert "--node-name lab-worker-2" in result
    assert ".tar.zst" not in result
    offline = menu(tmp_path, (prompt, "2"), ("粘贴密钥", key), flags=("--offline-images",))
    assert "kernel-lab-runtime" in offline and key not in offline
    path = tmp_path / "kernel-lab.join"
    path.write_text(key)
    path.chmod(0o600)
    assert "Invitation format OK" in menu(tmp_path, (prompt, "2"), ("这份密钥", "y"))
    assert "Client only" in menu(tmp_path, (prompt, "2"), ("这份密钥", "n"), ("粘贴密钥", ""))
    assert "server" in menu(tmp_path, (prompt, "0"))
