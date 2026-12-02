"""The native server reports each connection's own peer, on both families.

The listener records a connection's peer address when it accepts it (the
address accept() hands over) in a table indexed by fd, and every request on the
connection reads it from there instead of asking the kernel with getpeername().
fd numbers are reused the moment a connection closes, so the property that
matters is that a request NEVER sees a previous connection's peer:

* every connection's reported port is the client socket's own local port —
  ephemeral ports differ per connection, so a stale slot shows the old one;
* connections alternate between IPv4 (127.0.0.1) and IPv6 (::1, the companion
  listener) and close after one request, so the same fd number is handed to
  the other family over and over and the reported address must flip with it;
* a keep-alive connection reports the same peer on every request.

Both connection models, reactor and threaded, read through the same table.

    uv run hyper-test native_peer_address
"""

# hyper-test: e2e

import json
import os
import socket
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import TEST_PORTS, AppRunner  # noqa: E402

from hyperdjango import HyperApp, Response  # noqa: E402

# Enough sequential connections that the server reuses its fds many times over.
CONNECTIONS = 120
KEEPALIVE_REQUESTS = 5

app = HyperApp(title="PeerAddressFixture")


@app.get("/peer")
async def peer(request):
    client = request.scope["client"]
    return Response.json({"ip": request.peer_ip, "port": client[1]})


PASS = 0
FAIL = 0


def check(name: str, condition: bool, detail: str = "") -> None:
    global PASS, FAIL
    if condition:
        PASS += 1
    else:
        FAIL += 1
        print(f"  FAIL {name}: {detail}")


def _request(sock: socket.socket, close: bool) -> dict[str, str | int]:
    connection = "close" if close else "keep-alive"
    sock.sendall(
        f"GET /peer HTTP/1.1\r\nHost: x\r\nConnection: {connection}\r\n\r\n".encode()
    )
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = sock.recv(4096)
        if not chunk:
            break
        data += chunk
    head, _, body = data.partition(b"\r\n\r\n")
    length = 0
    for line in head.split(b"\r\n")[1:]:
        name, _, value = line.partition(b":")
        if name.strip().lower() == b"content-length":
            length = int(value.strip())
    while len(body) < length:
        chunk = sock.recv(4096)
        if not chunk:
            break
        body += chunk
    return json.loads(body[:length])


def _connect(family: socket.AddressFamily, host: str, port: int) -> socket.socket:
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.settimeout(10)
    sock.connect((host, port))
    return sock


def run(port: int, model: str) -> None:
    families = (
        (socket.AF_INET, "127.0.0.1"),
        (socket.AF_INET6, "::1"),
    )
    mismatched = 0
    for index in range(CONNECTIONS):
        family, host = families[index % 2]
        with _connect(family, host, port) as sock:
            local_port = sock.getsockname()[1]
            got = _request(sock, close=True)
        if got != {"ip": host, "port": local_port}:
            mismatched += 1
            if mismatched <= 3:
                print(
                    f"  {model}: connection {index} from {host}:{local_port} saw {got}"
                )
    check(
        f"{model}: every connection sees its own peer (v4/v6 alternating, fds reused)",
        mismatched == 0,
        f"{mismatched} of {CONNECTIONS} saw another connection's peer",
    )

    for family, host in families:
        with _connect(family, host, port) as sock:
            local_port = sock.getsockname()[1]
            seen = [
                _request(sock, close=index == KEEPALIVE_REQUESTS - 1)
                for index in range(KEEPALIVE_REQUESTS)
            ]
        check(
            f"{model}: keep-alive over {host} reports the same peer on every request",
            all(got == {"ip": host, "port": local_port} for got in seen),
            str(seen),
        )


def main() -> bool:
    print("=" * 64)
    print("Native server: per-connection peer address")
    print("=" * 64)
    scripts_dir = str(Path(__file__).resolve().parent)
    existing = os.environ.get("PYTHONPATH", "")
    pythonpath = scripts_dir + (os.pathsep + existing if existing else "")
    for model in ("reactor", "threaded"):
        port = TEST_PORTS[f"native_peer_address_{model}"]
        with AppRunner(
            "test_native_peer_address:app",
            port=port,
            env={"PYTHONPATH": pythonpath, "HYPER_HTTP_SERVER_MODEL": model},
        ) as runner:
            run(runner.port, model)
    print(f"\nResults: {PASS} passed, {FAIL} failed")
    return FAIL == 0


if __name__ == "__main__":
    sys.exit(0 if main() else 1)
