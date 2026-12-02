# hyper-test: e2e
"""Who is allowed to take a reserved test port away from a running server.

``AppRunner.start`` reclaimed its port by running ``lsof -ti :<port>`` and
sending SIGKILL to every pid that came back. Two things were wrong with that
set, and both were load-bearing on a machine where several checkouts of this
repository run their suites and benchmarks at the same time over one shared
port registry.

The set contained servers that belonged to somebody else. A run starting its
server on port P killed whatever was listening on P, including a live server a
sibling worktree was in the middle of measuring. The victim's load generator
saw its in-flight connections reset (``Socket errors: read …, write …``) and
its next connection refused, with no traceback anywhere, because SIGKILL
leaves none — and then, once the killer's server had bound the port, the
victim's client was served by a *different process* whose session secret was
different, so every cookie minted before the theft came back 401. A control
application with an in-memory session store and no database on its request
path produced a storm of ``not_authenticated`` denials for exactly this
reason, which is why the cause looked like the database and was not.

The set also contained processes that were merely *connected* to the port —
``lsof -i :<port>`` matches the remote end as well as the local one. The load
generator was in it. So was the test process itself whenever it happened to be
holding a connection open, which made starting a second server on a port a way
for a run to SIGKILL itself.

So: only listeners are candidates, and only listeners this checkout started
(``AppRunner`` runs every child in the repository root, which is what says so).
A listener from elsewhere raises :class:`PortHeldElsewhereError` naming it,
because refusing to start is recoverable and quietly measuring the wrong
process is not.

These checks prove the outcomes: a foreign server survives and keeps
authenticating the session it issued, an orphan of our own is still reclaimed,
and a client connection is never a reason to kill anything.

The HTTP benchmark harness carried its own copy of the old ``lsof -ti`` +
SIGKILL, so it reproduced both defects in the process that runs longest and is
likeliest to be running while a sibling worktree measures something. It goes
through the same reclaim now, and the last check proves it by giving the
benchmark a port another checkout is serving on: it refuses, names the holder,
and leaves it running.

Run: uv run hyper-test e2e_port_ownership
"""

import http.server
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from e2e_helper import (  # noqa: E402
    _TEST_PORT_BASES,
    TEST_PORTS,
    AppRunner,
    ForeignServerError,
    Session,
    http_get,
    reclaim_port,
    test_port_offset,
    verify_ready_body,
)

import hyperdjango.testkit.e2e as _e2e  # noqa: E402
from benchmarks.http.fixtures import ServerFixture  # noqa: E402
from hyperdjango import HyperApp  # noqa: E402
from hyperdjango.auth.sessions import SessionAuth, build_session_data  # noqa: E402
from hyperdjango.guard import Require, guard  # noqa: E402
from hyperdjango.response import Response  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    PortHeldElsewhereError,
    check,
    finish,
    run_main,
    wait_for_port_free,
)

PORT = TEST_PORTS["port_ownership"]
FOREIGN_SECRET = "port-ownership-foreign-secret-0123456789"
# The offset in force for this process, resolved once at import the same way
# the registry resolved it.
_RESOLVED_OFFSET = test_port_offset()


# ── Child modes ─────────────────────────────────────────────────────────────
#
# The test re-executes itself to play the other processes in the scenario: a
# server in another checkout is a process whose working directory is not this
# repository root, which is precisely what a temporary directory gives us.


def _hold_listener(port: int) -> int:
    """Listen on ``port`` and stay there until killed."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", port))
    sock.listen(16)
    while True:
        time.sleep(3600)


def _hold_client(port: int) -> int:
    """Hold one open connection to ``port`` and nothing else."""
    with socket.create_connection(("127.0.0.1", port), timeout=5.0):
        while True:
            time.sleep(3600)


def _serve_app(port: int, secret: str) -> int:
    """Run a session-authenticated server, the way another checkout would."""
    app = HyperApp(title="port-ownership-foreign")
    auth = SessionAuth(secret=secret)
    app.use(auth)

    @app.get("/_ready")
    async def ready(request):
        return {"ok": True}

    @app.post("/login")
    async def login(request):
        resp = Response.json({"ok": True})
        # A session is built by the platform's builder: it names the account by
        # ``id`` and records the account source; a hand-written dict keyed
        # ``user_id`` is refused at login.
        session = await build_session_data(1, None, groups=[], username="foreign")
        auth.login(resp, session, request)
        return resp

    @app.get("/bench")
    @guard(Require.authenticated())
    async def bench(request):
        return {"ok": True}

    app.run(host="127.0.0.1", port=port)
    return 0


# ── Helpers ─────────────────────────────────────────────────────────────────


def _spawn(args: list[str], cwd: Path) -> subprocess.Popen:
    """Re-execute this file in one of its child modes, from ``cwd``."""
    return subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), *args],
        cwd=str(cwd),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def _await_listening(port: int, deadline_s: float = 30.0) -> bool:
    deadline = time.monotonic() + deadline_s
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.05)
    return False


def _await_socket_on_port(pid: int, port: int, deadline_s: float = 30.0) -> bool:
    """Wait until ``pid`` holds any socket on ``port`` — the state the check needs.

    This is the condition ``lsof -ti :<port>`` reported, which is what put a
    mere client in the kill set; waiting for it is what makes the check about
    the kill set rather than about how long a connect takes.
    """
    deadline = time.monotonic() + deadline_s
    while time.monotonic() < deadline:
        found = subprocess.run(
            ["lsof", "-t", "-nP", f"-iTCP:{port}"],
            capture_output=True,
            text=True,
            check=False,
        )
        if str(pid) in found.stdout.split():
            return True
        time.sleep(0.05)
    return False


def _await_exit(proc: subprocess.Popen, deadline_s: float = 10.0) -> int | None:
    deadline = time.monotonic() + deadline_s
    while time.monotonic() < deadline:
        code = proc.poll()
        if code is not None:
            return code
        time.sleep(0.05)
    return proc.poll()


def _reap(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.kill()
    proc.wait(timeout=10)


# ── Checks ──────────────────────────────────────────────────────────────────


def _check_foreign_listener_refused(scratch: Path) -> None:
    """A listener from another checkout is named, not killed."""
    holder = _spawn(["--hold-listener", str(PORT)], cwd=scratch)
    try:
        check("the foreign listener is up", _await_listening(PORT), "never listened")
        refusal: PortHeldElsewhereError | None = None
        try:
            reclaim_port(PORT)
        except PortHeldElsewhereError as exc:
            refusal = exc
        check(
            "reclaiming the port refuses when another checkout holds it",
            refusal is not None,
            "no refusal was raised",
        )
        check(
            "the refusal names the process holding it",
            refusal is not None and str(holder.pid) in str(refusal),
            f"pid {holder.pid} missing from {refusal}",
        )
        check(
            "and the foreign listener is still running",
            _await_exit(holder, 2.0) is None,
            f"exited with {holder.poll()}",
        )
    finally:
        _reap(holder)
        wait_for_port_free(PORT)


def _check_the_runner_reads_the_reserved_table() -> None:
    """The runner decides the band from e2e_helper's literal table, read
    without importing it; what it reads is the table the files use."""
    bases = _e2e.reserved_port_bases(ROOT / "scripts" / "e2e_helper.py")
    check(
        "every reserved base port is read, in order",
        bases == tuple(_TEST_PORT_BASES.values()),
        f"{len(bases)} read, {len(_TEST_PORT_BASES)} declared",
    )


def _check_an_explicit_offset_is_used_as_given() -> None:
    with mock.patch.dict(os.environ, {"HYPER_TEST_PORT_OFFSET": "4000"}):
        band = _e2e.choose_port_band((PORT,))
    check(
        "HYPER_TEST_PORT_OFFSET wins and nothing is probed",
        band == _e2e.PortBand(offset=4000, source="explicit", blocked=()),
        band,
    )


def _check_the_runner_steps_over_a_held_band(scratch: Path) -> None:
    """A foreign listener in this checkout's own band moves the whole run to
    the next clear band, naming what held it, instead of failing each file."""
    own = _e2e._port_band_candidates()[0]
    held_port = PORT
    holder = _spawn(["--hold-listener", str(held_port)], cwd=scratch)
    try:
        check(
            "the foreign listener is up", _await_listening(held_port), "never listened"
        )
        env = {k: v for k, v in os.environ.items() if k != "HYPER_TEST_PORT_OFFSET"}
        # A private lease directory: the runner running this file holds its
        # own band's lease on the host's.
        env[_e2e.BANDS_DIR_ENV] = str(scratch / "held-band-leases")
        with mock.patch.dict(os.environ, env, clear=True):
            band = _e2e.choose_port_band((held_port - own,))
        os.close(band.lease_fd)
        check("the band moved", band.source == "moved", band)
        check(
            "to a band other than the held one",
            band.offset != own,
            band,
        )
        check(
            "and the move names the port and the process holding it",
            len(band.blocked) >= 1
            and str(held_port) in band.blocked[0]
            and str(holder.pid) in band.blocked[0],
            band.blocked,
        )
        check(
            "the foreign listener was left running",
            _await_exit(holder, 1.0) is None,
            f"exited with {holder.poll()}",
        )
    finally:
        _reap(holder)
        wait_for_port_free(held_port)


def _check_two_runs_started_together_take_two_bands(scratch: Path) -> None:
    """Two runners choosing at the same instant see the same clear ports —
    neither has bound anything yet — so the probe alone gave both the same
    band and the second one's servers met the first's on every port (a
    ForeignServerError per file). The band is leased: the second chooser
    steps over the first's lease, and the band is free again once the first
    lets go."""
    env = {k: v for k, v in os.environ.items() if k != "HYPER_TEST_PORT_OFFSET"}
    env[_e2e.BANDS_DIR_ENV] = str(scratch / "concurrent-band-leases")
    with mock.patch.dict(os.environ, env, clear=True):
        first = _e2e.choose_port_band((PORT,))
        second = _e2e.choose_port_band((PORT,))
        check(
            "the first run holds a lease on its band",
            first.lease_fd >= 0,
            first,
        )
        check(
            "the second run takes another band, naming the first's lease",
            second.lease_fd >= 0
            and second.offset != first.offset
            and second.source == "moved"
            and any(
                f"offset {first.offset}: leased by another run (pid={os.getpid()}" in b
                for b in second.blocked
            ),
            second,
        )
        os.close(first.lease_fd)
        os.close(second.lease_fd)
        third = _e2e.choose_port_band((PORT,))
        os.close(third.lease_fd)
    check(
        "a released band is chosen again",
        third.offset == first.offset,
        f"{third.offset} after {first.offset}",
    )


def _check_own_orphan_reclaimed() -> None:
    """An orphan this checkout left behind is still reclaimed."""
    holder = _spawn(["--hold-listener", str(PORT)], cwd=ROOT)
    try:
        check("the orphan listener is up", _await_listening(PORT), "never listened")
        reclaim_port(PORT)
        check(
            "an orphan started from this checkout is killed",
            _await_exit(holder) is not None,
            "the orphan survived",
        )
    finally:
        _reap(holder)
        wait_for_port_free(PORT)


def _check_client_connection_survives() -> None:
    """Being connected to the port is not a reason to be killed."""
    listener = _spawn(["--hold-listener", str(PORT)], cwd=ROOT)
    client: subprocess.Popen | None = None
    try:
        check("the listener is up", _await_listening(PORT), "never listened")
        client = _spawn(["--hold-client", str(PORT)], cwd=ROOT)
        check(
            "the client process is connected",
            _await_socket_on_port(client.pid, PORT),
            f"the client never held a socket on {PORT} (exit {client.poll()})",
        )
        reclaim_port(PORT)
        check(
            "the listener is reclaimed",
            _await_exit(listener) is not None,
            "the listener survived",
        )
        check(
            "a process merely connected to the port is left alone",
            client.poll() is None,
            f"the client was killed ({client.poll()})",
        )
    finally:
        if client is not None:
            _reap(client)
        _reap(listener)
        wait_for_port_free(PORT)


def _check_foreign_session_survives(scratch: Path) -> None:
    """The outcome both defects were: a live server and a valid session."""
    server = _spawn(["--serve-app", str(PORT), FOREIGN_SECRET], cwd=scratch)
    try:
        check(
            "the foreign server is up", _await_listening(PORT, 60.0), "never listened"
        )
        base = f"http://127.0.0.1:{PORT}"
        session = Session(base_url=base)
        login = session.post("/login")
        check("it issued a session", login.status == 200, f"{login.status}")
        cookie = session._cookie_header()
        before = http_get(f"{base}/bench", headers={"Cookie": cookie})
        check("the session authenticates", before.status == 200, f"{before.status}")

        runner = AppRunner("services.hello.app:app", port=PORT)
        refusal: PortHeldElsewhereError | None = None
        try:
            runner.start()
        except PortHeldElsewhereError as exc:
            refusal = exc
        finally:
            runner.stop()
        check(
            "a run that wants the port is refused rather than given it",
            refusal is not None,
            "the runner started on a port another checkout was serving",
        )
        check(
            "the foreign server was not killed",
            server.poll() is None,
            f"it exited with {server.poll()}",
        )
        # A refused connection is one of the two shapes the defect took (the
        # other is a 401 from the process that took the port), so it is a
        # failed check with the errno named, not a traceback out of the file.
        try:
            after = http_get(f"{base}/bench", headers={"Cookie": cookie})
            served = f"{after.status} {after.body[:120]}"
            authenticated = after.status == 200
        except OSError as exc:
            served = f"the port no longer answers: {exc}"
            authenticated = False
        check(
            "and the session it issued still authenticates",
            authenticated,
            served,
        )
    finally:
        _reap(server)
        wait_for_port_free(PORT)


def _check_benchmark_harness_uses_the_same_reclaim(scratch: Path) -> None:
    """The HTTP benchmark takes its port the same way, or it takes it wrongly.

    ``benchmarks/http/fixtures.py`` carried its own copy — ``lsof -ti tcp:<port>``
    and SIGKILL to everything it named — which is both defects again, in the
    harness that runs longest and is likeliest to be running while another
    checkout measures something. It goes through the testkit now, so a port a
    sibling worktree is serving on stops the benchmark instead of being taken
    from it.
    """
    holder = _spawn(["--hold-listener", str(PORT)], cwd=scratch)
    try:
        check(
            "the foreign listener is up for the benchmark check",
            _await_listening(PORT),
            "never listened",
        )
        fixture = ServerFixture(
            framework="hyperdjango-threaded",
            host="127.0.0.1",
            port=PORT,
            workers=2,
        )
        refusal: PortHeldElsewhereError | None = None
        other: Exception | None = None
        try:
            fixture.start()
        except PortHeldElsewhereError as exc:
            refusal = exc
        # blind-except: any other failure means the harness did NOT refuse; it
        # is reported as a failed check naming what happened instead, because a
        # traceback out of this file would say nothing about the port.
        except Exception as exc:
            other = exc
        finally:
            fixture.stop()
        check(
            "the benchmark refuses a port another checkout is serving on",
            refusal is not None,
            "the benchmark took the port and would have measured the wrong "
            f"process (it raised {other!r} instead)",
        )
        check(
            "and the refusal names the process holding it",
            refusal is not None and str(holder.pid) in str(refusal),
            f"pid {holder.pid} missing from {refusal}",
        )
        check(
            "the foreign listener survived the benchmark's start",
            _await_exit(holder, 2.0) is None,
            f"exited with {holder.poll()}",
        )
    finally:
        _reap(holder)
        wait_for_port_free(PORT)


def _check_port_offset_lever() -> None:
    """The way out the refusal names has to actually shift the ports."""
    check(
        "every reserved port carries the offset this process resolved",
        all(
            TEST_PORTS[name] == base + _RESOLVED_OFFSET
            for name, base in _TEST_PORT_BASES.items()
        ),
        f"offset {_RESOLVED_OFFSET} is not applied uniformly",
    )
    with mock.patch.dict(os.environ, {"HYPER_TEST_PORT_OFFSET": "1500"}):
        check(
            "a named offset is what the registry would shift by",
            test_port_offset() == 1500,
            f"{test_port_offset()}",
        )
    for bad in ("-5", "twelve", str(41000)):
        with mock.patch.dict(os.environ, {"HYPER_TEST_PORT_OFFSET": bad}):
            rejected = False
            try:
                test_port_offset()
            except ValueError:
                rejected = True
            check(
                f"an offset of {bad!r} is refused rather than silently ignored",
                rejected,
                "it was accepted",
            )
    _check_worktree_default_band()


# The first port the kernel hands out for outgoing connections (macOS, and
# Linux's default ip_local_port_range starts higher still at 32768 only when
# tuned down; the platform's hosts use the IANA 49152 default).
_EPHEMERAL_FIRST = 49152


def _check_worktree_default_band() -> None:
    """Concurrent agent worktrees stop meeting on the main checkout's ports.

    With no HYPER_TEST_PORT_OFFSET, the main checkout (``.git`` a directory)
    stays unshifted and a linked worktree (``.git`` a file) takes a band of its
    own, derived from its path, that stays clear of the ephemeral range.
    """
    top_base = max(_TEST_PORT_BASES.values())
    env = {k: v for k, v in os.environ.items() if k != "HYPER_TEST_PORT_OFFSET"}
    with tempfile.TemporaryDirectory(prefix="port-band-") as tmp:
        main_root = Path(tmp) / "main"
        (main_root / ".git").mkdir(parents=True)
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(_e2e, "_REPO_ROOT", main_root),
        ):
            main_offset = test_port_offset()
        check(
            "the main checkout keeps the unshifted ports",
            main_offset == 0,
            str(main_offset),
        )

        offsets: list[int] = []
        for i in range(64):
            wt_root = Path(tmp) / f"wt-{i}"
            wt_root.mkdir()
            (wt_root / ".git").write_text("gitdir: /elsewhere\n", encoding="utf-8")
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch.object(_e2e, "_REPO_ROOT", wt_root),
            ):
                offsets.append(test_port_offset())
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch.object(_e2e, "_REPO_ROOT", wt_root),
            ):
                repeat = test_port_offset()
            if repeat != offsets[-1]:
                check(
                    "a worktree's band is stable", False, f"{offsets[-1]} then {repeat}"
                )
    check(
        "every worktree band is a whole band past the main checkout's ports",
        all(o % 2000 == 0 and 2000 <= o <= 28000 for o in offsets),
        str(sorted(set(offsets))),
    )
    check(
        "no band reaches the ephemeral range",
        all(top_base + o < _EPHEMERAL_FIRST for o in offsets),
        f"top reserved base {top_base}, largest offset {max(offsets)}",
    )
    check(
        "worktree paths spread over several bands",
        len(set(offsets)) >= 8,
        str(sorted(set(offsets))),
    )
    with (
        mock.patch.dict(
            os.environ, {**env, "HYPER_TEST_PORT_OFFSET": "1500"}, clear=True
        ),
        mock.patch.object(_e2e, "_REPO_ROOT", Path(tmp)),
    ):
        check(
            "a named offset still wins over the worktree default",
            test_port_offset() == 1500,
            str(test_port_offset()),
        )


class _ImpostorHandler(http.server.BaseHTTPRequestHandler):
    """An orphan's answer: 200 on every readiness path, naming ITS pid."""

    def do_GET(self) -> None:  # noqa: N802 - http.server's method name
        body = json.dumps({"status": "ready", "pid": os.getpid()}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return


def _check_impostor_answering_ready_is_refused() -> None:
    """A server that answers readiness but is not our child is refused.

    The scenario that produced a whole suite of timeouts: an orphan of an
    earlier run still holds the port, answers ``/_ready`` before the launched
    child has even imported, and the launcher takes that answer as its own
    child's. Reclaim is patched out here because reclaim is the OTHER defence
    (checked above); this proves the identity check stands on its own.
    """
    print("\n── an impostor answering /_ready ──")
    unit_ok = verify_ready_body('{"status": "ready", "pid": 4242}', 4242) == 4242
    check("a body naming our own pid is accepted", unit_ok, "it was refused")
    for body, why in (
        ('{"status": "ready"}', "a body naming no pid"),
        ('{"status": "ready", "pid": 1}', "a body naming another pid"),
        ("ready", "a body that is not JSON"),
    ):
        refused = False
        try:
            verify_ready_body(body, 4242)
        except ForeignServerError:
            refused = True
        check(f"{why} is refused", refused, "it was accepted")

    impostor = http.server.ThreadingHTTPServer(("127.0.0.1", PORT), _ImpostorHandler)
    serving = threading.Thread(target=impostor.serve_forever, daemon=True)
    serving.start()
    runner = AppRunner("services.hello.app:app", port=PORT)
    try:
        check("the impostor is up", _await_listening(PORT), "never listened")
        refused = False
        message = ""
        with mock.patch.object(_e2e, "reclaim_port", lambda port: None):
            try:
                runner.start()
            except ForeignServerError as exc:
                message = str(exc)
                refused = True
        check(
            "AppRunner refuses a readiness answer from a process it did not start",
            refused,
            f"start() returned or raised something else: {message[:200]!r}",
        )
        check(
            "the refusal names the impostor and the child",
            f"pid {os.getpid()}" in message and "this run started" in message,
            message[:200],
        )
        check(
            "the runner's own child was taken down, not left to fight for the port",
            runner._proc is None,
            "the child is still tracked",
        )
        check(
            "the impostor was not signalled",
            serving.is_alive() and _await_listening(PORT, deadline_s=2.0),
            "the impostor is gone",
        )
    finally:
        runner.stop()
        impostor.shutdown()
        impostor.server_close()
        wait_for_port_free(PORT)


def main() -> bool:
    print("\n── the offset the refusal points at ──")
    _check_port_offset_lever()
    _check_impostor_answering_ready_is_refused()
    with tempfile.TemporaryDirectory(prefix="hd-port-ownership-") as tmp:
        scratch = Path(tmp)
        print("\n── a listener from another checkout ──")
        _check_foreign_listener_refused(scratch)
        print("\n── the run's port band ──")
        _check_the_runner_reads_the_reserved_table()
        _check_an_explicit_offset_is_used_as_given()
        _check_the_runner_steps_over_a_held_band(scratch)
        _check_two_runs_started_together_take_two_bands(scratch)
        print("\n── an orphan from this one ──")
        _check_own_orphan_reclaimed()
        print("\n── a process that is only connected ──")
        _check_client_connection_survives()
        print("\n── a live server and the session it issued ──")
        _check_foreign_session_survives(scratch)
        print("\n── the benchmark harness takes its port the same way ──")
        _check_benchmark_harness_uses_the_same_reclaim(scratch)
    return finish()


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--hold-listener":
        raise SystemExit(_hold_listener(int(sys.argv[2])))
    if len(sys.argv) > 1 and sys.argv[1] == "--hold-client":
        raise SystemExit(_hold_client(int(sys.argv[2])))
    if len(sys.argv) > 1 and sys.argv[1] == "--serve-app":
        raise SystemExit(_serve_app(int(sys.argv[2]), sys.argv[3]))

    run_main(main)
