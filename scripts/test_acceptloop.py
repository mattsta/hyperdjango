"""testkit.acceptloop closes a listener only after its accept thread has left.

What was wrong: test servers closed their listening socket from one thread
while another was parked in, or about to enter, ``accept()`` on it. The
descriptor number is free the moment it is closed and the next socket the
process opens can get it; an accept thread that had already passed its stop
check then accepted on the NEXT server's listener and answered with the old
server's handler (``serviceclient_unit``: a fresh 409 server returned the
previous 404 server's ``{"detail": "d404"}``), seen under load only.

What this proves, over many rounds of close-then-open:
  * after ``close()`` the accept thread is not alive and the listener is
    closed, whatever the thread was doing (parked, or serving inline);
  * a connection to the next loop reaches the next loop's handler, never a
    closed loop's — the old handler is never called again after its close;
  * ``close()`` twice is a no-op.

Setup: none (loopback sockets only). Peak RSS: well under 100 MB.

Run: uv run hyper-test acceptloop
"""

# hyper-test: unit

from __future__ import annotations

import socket
import threading

from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.acceptloop import AcceptLoop

ROUNDS = 200
CONNECT_TIMEOUT_S = 5.0


def _recorder(name: str, log: list[str], lock: threading.Lock):
    def on_accept(conn: socket.socket) -> None:
        with lock:
            log.append(name)
        conn.close()

    return on_accept


def test_rounds_never_cross() -> None:
    print("\n-- close-then-open rounds --")
    log: list[str] = []
    lock = threading.Lock()
    crossed = 0
    alive_after_close = 0
    previous: AcceptLoop | None = None
    for i in range(ROUNDS):
        loop = AcceptLoop(on_accept=_recorder(f"loop{i}", log, lock))
        if previous is not None:
            previous.close()
            if previous._thread.is_alive():
                alive_after_close += 1
        with socket.create_connection(
            ("127.0.0.1", loop.port), timeout=CONNECT_TIMEOUT_S
        ) as s:
            s.recv(1)  # the handler closes it: EOF once it has run
        with lock:
            last = log[-1] if log else ""
        if last != f"loop{i}":
            crossed += 1
        previous = loop
    if previous is not None:
        previous.close()
    check(
        "no accept thread is alive after close()",
        alive_after_close == 0,
        str(alive_after_close),
    )
    check(
        f"every connection reached its own loop's handler ({ROUNDS} rounds)",
        crossed == 0,
        f"{crossed} crossed",
    )
    names = {f"loop{i}" for i in range(ROUNDS)}
    with lock:
        seen = set(log)
    check(
        "no handler ran for a connection it was not sent",
        seen <= names,
        str(seen - names),
    )


def test_close_waits_for_an_inline_handler() -> None:
    print("\n-- close() during an inline handler --")
    entered = threading.Event()
    release = threading.Event()

    def slow(conn: socket.socket) -> None:
        entered.set()
        release.wait(CONNECT_TIMEOUT_S)
        conn.close()

    loop = AcceptLoop(on_accept=slow)
    client = socket.create_connection(
        ("127.0.0.1", loop.port), timeout=CONNECT_TIMEOUT_S
    )
    check("the handler started", entered.wait(CONNECT_TIMEOUT_S))
    closer = threading.Thread(target=loop.close)
    closer.start()
    release.set()
    closer.join(CONNECT_TIMEOUT_S * 3)
    check("close() returned once the handler finished", not closer.is_alive())
    check("the accept thread left", not loop._thread.is_alive())
    check("the listener is closed", loop._listener.fileno() == -1)
    client.close()
    loop.close()
    check("a second close() is a no-op", loop._listener.fileno() == -1)


def main() -> bool:
    print("=" * 70)
    print("testkit.acceptloop")
    print("=" * 70)
    test_rounds_never_cross()
    test_close_waits_for_an_inline_handler()
    return finish()


if __name__ == "__main__":
    run_main(main)
