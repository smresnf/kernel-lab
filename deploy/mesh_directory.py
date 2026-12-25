"""Socket-activated directory of public WireGuard routing information, only on klwg."""

import ipaddress
import socket
import subprocess
from http.server import BaseHTTPRequestHandler

NETWORK = ipaddress.ip_network("10.85.35.0/24")


def read_wg(field):
    return subprocess.check_output(
        ["/usr/bin/wg", "show", "klwg", field], timeout=5, text=True
    ).splitlines()


def directory():
    # An invitation reserves a key, but only an authenticated handshake learns an endpoint.
    addresses = dict(line.split("\t") for line in read_wg("allowed-ips"))
    peers = []
    for line in read_wg("endpoints"):
        key, address = line.split("\t")
        if key not in addresses:
            continue
        # After a server restart, keep established direct links until the next handshake.
        if address == "(none)":
            address = "-"
        route = ipaddress.ip_network(addresses[key])
        if route.prefixlen != 32 or not route.subnet_of(NETWORK):
            raise ValueError("unexpected WireGuard peer network")
        peers.append(f"{key}\t{route.network_address}\t{address}\n")
    return "".join(peers).encode("ascii")


class Directory(BaseHTTPRequestHandler):
    server_version = "KernelLab"
    sys_version = ""

    def log_message(self, *_):
        pass

    def do_GET(self):
        if self.path != "/peers" or ipaddress.ip_address(self.client_address[0]) not in NETWORK:
            self.send_error(404)
            return
        data = directory()
        self.send_response(200)
        self.send_header("Content-Type", "text/tab-separated-values")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)


if __name__ == "__main__":
    with socket.socket(fileno=0) as connection:
        connection.settimeout(5)
        Directory(connection, connection.getpeername(), None)
