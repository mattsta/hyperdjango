"""Throwaway PostgreSQL clusters a test starts, owns and stops.

For the tests that need a server shaped in a way the shared one is not -- TLS
with a test CA, a hot standby, a read-only primary, revoked certificates -- and
must not touch the shared server's configuration: each cluster is ``initdb``-ed
into a directory under ``logs/``, listens on a port from the e2e port registry
(the caller passes it) and on a Unix socket in :func:`socket_dir` of that
directory (under :data:`SOCKET_ROOT`; see there for why it is not under
``logs/``), and is stopped with ``pg_ctl stop -m immediate`` on every exit path
(:meth:`Cluster.stop`, registered by the caller on an ``ExitStack``).
:func:`stop_leftovers` stops what a killed earlier run left behind;
:func:`remove_work` removes a finished run's directories.

Every external command (initdb, pg_ctl, psql, openssl) is bounded by
:data:`COMMAND_TIMEOUT_S`.
"""

# hyper-test-scans: scratch

from __future__ import annotations

import os
import pwd
import shutil
import stat
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from hyperdjango._zig_toolchain import resolve_openssl_prefix
from hyperdjango.native._crypto import sha256_hex_truncated

#: Every external command (initdb, pg_ctl, openssl) is bounded by this.
COMMAND_TIMEOUT_S: Final = 120

#: Where every throwaway cluster's Unix socket directory lives: a short root
#: in the user's own home (read from the password database, not ``HOME``,
#: which a test may point at a scratch directory). A Unix socket's path must
#: fit ``sun_path`` -- 104 bytes with its NUL on macOS, 108 on Linux -- and a
#: socket under the checkout's ``logs/`` does not when the checkout is a
#: worktree (``.claude/worktrees/agent-<id>/logs/pg_tls/sock/.s.PGSQL.<port>``),
#: so PostgreSQL refused to start ("could not create any Unix-domain
#: sockets"). Under this root the path is the same length from every
#: checkout. The root is the user's (0700); each run's directory in it
#: (:func:`socket_dir`) is made 0700 by :func:`make_socket_dir` and removed
#: by :func:`remove_work` / :func:`stop_leftovers`.
SOCKET_ROOT: Final = Path(pwd.getpwuid(os.getuid()).pw_dir) / ".hyper-test-sock"

#: Hex digits of the SHA-256 of a cluster directory's path that name its
#: socket directory: two checkouts, or two tests of one, never share one.
SOCKET_NAME_HEX: Final = 16

#: The longest socket path this module makes: macOS's ``sun_path`` (104
#: bytes) less its NUL. Linux allows 107; the smaller bound holds on both.
SOCKET_PATH_MAX: Final = 103

#: The longest name PostgreSQL gives a file in its socket directory
#: (``.s.PGSQL.65535.lock``, the lock file beside the socket).
_SOCKET_FILE_MAX: Final = len("/.s.PGSQL.65535.lock")


def socket_dir(work: Path) -> Path:
    """The Unix socket directory of the clusters kept in ``work``: under
    :data:`SOCKET_ROOT`, named by the hash of ``work``'s resolved path, so it
    is short and the same length from any checkout. Pure: nothing is made
    (see :func:`make_socket_dir`)."""
    return SOCKET_ROOT / sha256_hex_truncated(
        str(work.resolve()).encode(), SOCKET_NAME_HEX
    )


def make_socket_dir(path: Path) -> Path:
    """Make ``path`` (a :func:`socket_dir`) fresh and 0700, its root the
    user's own and 0700; what a killed earlier run left there is removed.

    Refuses by name a root that is not this user's directory (a symlink, or
    another user's) and a home so long that a socket path would not fit
    ``sun_path``."""
    longest = len(str(path)) + _SOCKET_FILE_MAX
    if longest > SOCKET_PATH_MAX:
        raise RuntimeError(
            f"a socket in {path} would be {longest} bytes, past the "
            f"{SOCKET_PATH_MAX}-byte sun_path bound: PostgreSQL could not "
            "create it"
        )
    SOCKET_ROOT.mkdir(mode=0o700, exist_ok=True)
    root = SOCKET_ROOT.lstat()
    if not stat.S_ISDIR(root.st_mode) or root.st_uid != os.getuid():
        raise RuntimeError(
            f"{SOCKET_ROOT} is not a directory this user owns; the throwaway "
            "clusters' sockets go there and nowhere else"
        )
    if stat.S_IMODE(root.st_mode) != 0o700:
        SOCKET_ROOT.chmod(0o700)
    shutil.rmtree(path, ignore_errors=True)
    path.mkdir(mode=0o700)
    return path


def remove_work(work: Path) -> None:
    """Remove a finished run's cluster directory ``work`` and its socket
    directory. The root stays: another run may be making its own in it."""
    shutil.rmtree(work, ignore_errors=True)
    shutil.rmtree(socket_dir(work), ignore_errors=True)


def pg_bindir() -> Path | None:
    """Where initdb / pg_ctl / pg_basebackup live: PATH, then pg_config, then
    the Debian layout."""
    found = shutil.which("initdb")
    if found:
        return Path(found).parent
    pg_config = shutil.which("pg_config")
    if pg_config:
        out = subprocess.run(
            [pg_config, "--bindir"], capture_output=True, text=True, timeout=30
        )
        if out.returncode == 0 and (Path(out.stdout.strip()) / "initdb").exists():
            return Path(out.stdout.strip())
    for candidate in sorted(Path("/usr/lib/postgresql").glob("*/bin"), reverse=True):
        if (candidate / "initdb").exists():
            return candidate
    return None


def openssl_cli() -> str | None:
    prefix = resolve_openssl_prefix()
    if prefix is not None and (prefix / "bin" / "openssl").exists():
        return str(prefix / "bin" / "openssl")
    return shutil.which("openssl")


def run(cmd: list[str], env: dict[str, str] | None = None) -> None:
    proc = subprocess.run(
        cmd, capture_output=True, text=True, timeout=COMMAND_TIMEOUT_S, env=env
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"{' '.join(cmd)} exited {proc.returncode}: {proc.stdout}{proc.stderr}"
        )


# ── certificates ─────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Certs:
    ca: Path
    ca_key: Path
    other_ca: Path
    primary_cert: Path
    primary_key: Path
    standby_cert: Path
    standby_key: Path
    client_cert: Path
    client_key: Path
    client_key_open: Path


def make_certs(openssl: str, where: Path) -> Certs:
    where.mkdir(parents=True, exist_ok=True)

    def ca(name: str) -> tuple[Path, Path]:
        key, crt = where / f"{name}.key", where / f"{name}.crt"
        run(
            [
                openssl,
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-days",
                "2",
                "-subj",
                f"/CN={name}",
                "-keyout",
                str(key),
                "-out",
                str(crt),
                "-addext",
                "basicConstraints=critical,CA:TRUE",
                "-addext",
                "keyUsage=critical,keyCertSign,cRLSign",
            ]
        )
        return key, crt

    ca_key, ca_crt = ca("hd-test-ca")
    _, other_crt = ca("hd-other-ca")

    def leaf(name: str, cn: str, san: str | None) -> tuple[Path, Path]:
        key, csr, crt = (
            where / f"{name}.key",
            where / f"{name}.csr",
            where / f"{name}.crt",
        )
        run(
            [
                openssl,
                "req",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-subj",
                f"/CN={cn}",
                "-keyout",
                str(key),
                "-out",
                str(csr),
            ]
        )
        ext = where / f"{name}.ext"
        ext.write_text(
            "basicConstraints=CA:FALSE\n" + (f"subjectAltName={san}\n" if san else "")
        )
        run(
            [
                openssl,
                "x509",
                "-req",
                "-in",
                str(csr),
                "-CA",
                str(ca_crt),
                "-CAkey",
                str(ca_key),
                "-CAcreateserial",
                "-days",
                "2",
                "-out",
                str(crt),
                "-extfile",
                str(ext),
            ]
        )
        key.chmod(0o600)
        return crt, key

    primary_cert, primary_key = leaf("primary", "localhost", "DNS:localhost")
    standby_cert, standby_key = leaf("standby", "127.0.0.1", "IP:127.0.0.1")
    client_cert, client_key = leaf("client", "certuser", None)
    open_key = where / "client-open.key"
    open_key.write_bytes(client_key.read_bytes())
    open_key.chmod(0o644)
    return Certs(
        ca_crt,
        ca_key,
        other_crt,
        primary_cert,
        primary_key,
        standby_cert,
        standby_key,
        client_cert,
        client_key,
        open_key,
    )


# ── clusters ─────────────────────────────────────────────────────────────────


@dataclass(slots=True)
class Cluster:
    """One throwaway cluster: its data directory is ``work/name``, its log
    ``work/name.log``, its Unix socket in ``socket_dir``."""

    name: str
    port: int
    bindir: Path
    work: Path
    socket_dir: Path
    superuser: str
    data: Path = field(init=False)
    started: bool = False

    def __post_init__(self) -> None:
        self.data = self.work / self.name

    def pg_ctl(self, *args: str) -> None:
        run([str(self.bindir / "pg_ctl"), "-D", str(self.data), *args])

    def start(self, *settings: str) -> None:
        opts = " ".join([f"-p {self.port}", f"-k {self.socket_dir}", *settings])
        self.pg_ctl(
            "-w",
            "-t",
            "60",
            "-l",
            str(self.work / f"{self.name}.log"),
            "-o",
            opts,
            "start",
        )
        self.started = True

    def stop(self) -> None:
        if not self.started:
            return
        self.started = False
        subprocess.run(
            [
                str(self.bindir / "pg_ctl"),
                "-D",
                str(self.data),
                "-m",
                "immediate",
                "-w",
                "-t",
                "60",
                "stop",
            ],
            capture_output=True,
            timeout=COMMAND_TIMEOUT_S,
        )

    def restart(self, mode: str = "fast") -> None:
        """Restart the running cluster with the options it was started with
        (``pg_ctl restart -m mode``): ``immediate`` is a crash, and the start
        after it a crash recovery."""
        self.pg_ctl(
            "-w",
            "-t",
            "60",
            "-m",
            mode,
            "-l",
            str(self.work / f"{self.name}.log"),
            "restart",
        )

    def promote(self) -> None:
        """Promote a standby to a primary, waiting until it takes writes."""
        self.pg_ctl("-w", "-t", "60", "promote")

    def query_value(self, sql: str, database: str = "postgres") -> str:
        """``sql``'s one value, as psql prints it unaligned ("" for none)."""
        proc = subprocess.run(
            [
                str(self.bindir / "psql"),
                "-h",
                str(self.socket_dir),
                "-p",
                str(self.port),
                "-U",
                self.superuser,
                "-d",
                database,
                "-At",
                "-v",
                "ON_ERROR_STOP=1",
                "-c",
                sql,
            ],
            capture_output=True,
            text=True,
            timeout=COMMAND_TIMEOUT_S,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"psql exited {proc.returncode}: {proc.stderr}")
        return proc.stdout.strip()

    def psql(self, sql: str, database: str = "postgres") -> None:
        run(
            [
                str(self.bindir / "psql"),
                "-h",
                str(self.socket_dir),
                "-p",
                str(self.port),
                "-U",
                self.superuser,
                "-d",
                database,
                "-v",
                "ON_ERROR_STOP=1",
                "-c",
                sql,
            ],
            # The read-only-by-default cluster is set up as its superuser
            # would: with the default lifted for these sessions alone.
            # env-boundary: psql is handed this process's environment (PATH, HOME) with one setting added for it; nothing here is a platform setting.
            env={**os.environ, "PGOPTIONS": "-c default_transaction_read_only=off"},
        )


def make_crl(
    openssl: str, certs: Certs, where: Path, revoked: tuple[Path, ...]
) -> Path:
    """A certificate revocation list from the test CA, revoking ``revoked``
    (none: an empty list), written to ``where/<n>.crl`` (PEM). Uses
    ``openssl ca`` with a minimal database in ``where``."""
    where.mkdir(parents=True, exist_ok=True)
    index = where / "index.txt"
    index.write_text("")
    (where / "crlnumber").write_text("01\n")
    conf = where / "ca.cnf"
    conf.write_text(
        "[ ca ]\ndefault_ca = test_ca\n"
        "[ test_ca ]\n"
        f"database = {index}\n"
        f"crlnumber = {where / 'crlnumber'}\n"
        "default_md = sha256\ndefault_crl_days = 2\n"
    )
    for cert in revoked:
        run(
            [
                openssl,
                "ca",
                "-config",
                str(conf),
                "-cert",
                str(certs.ca),
                "-keyfile",
                str(certs.ca_key),
                "-revoke",
                str(cert),
            ]
        )
    out = where / f"{len(revoked)}.crl"
    run(
        [
            openssl,
            "ca",
            "-config",
            str(conf),
            "-cert",
            str(certs.ca),
            "-keyfile",
            str(certs.ca_key),
            "-gencrl",
            "-out",
            str(out),
        ]
    )
    return out


def crl_hash(openssl: str, crl: Path) -> str:
    """The subject-name hash ``openssl rehash`` names a CRL's file by."""
    proc = subprocess.run(
        [openssl, "crl", "-hash", "-noout", "-in", str(crl)],
        capture_output=True,
        text=True,
        timeout=COMMAND_TIMEOUT_S,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"openssl crl -hash exited {proc.returncode}: {proc.stderr}")
    return proc.stdout.strip()


def stop_leftovers(bindir: Path, work: Path) -> None:
    """Stop the clusters a run that was killed left behind in ``work``, then
    clear it and its socket directory."""
    if not work.exists():
        shutil.rmtree(socket_dir(work), ignore_errors=True)
        return
    for pid_file in work.glob("*/postmaster.pid"):
        subprocess.run(
            [
                str(bindir / "pg_ctl"),
                "-D",
                str(pid_file.parent),
                "-m",
                "immediate",
                "-w",
                "-t",
                "60",
                "stop",
            ],
            capture_output=True,
            timeout=COMMAND_TIMEOUT_S,
        )
    remove_work(work)


def initdb(bindir: Path, data: Path, *, superuser: str, password: str) -> None:
    """``initdb`` a cluster at ``data``: trust on the Unix socket,
    scram-sha-256 over TCP, the superuser's password ``password``."""
    pwfile = data.parent / f"{data.name}.pwfile"
    data.parent.mkdir(parents=True, exist_ok=True)
    pwfile.write_text(password + "\n")
    run(
        [
            str(bindir / "initdb"),
            "-D",
            str(data),
            "-U",
            superuser,
            "--pwfile",
            str(pwfile),
            "--auth-local=trust",
            "--auth-host=scram-sha-256",
            "--no-instructions",
            "--no-sync",
            "-E",
            "UTF8",
            "--locale=C",
        ]
    )


def common_conf(data: Path, extra: str) -> None:
    """The settings every throwaway cluster runs with (loopback only, no
    fsync, small), and ``extra``."""
    with (data / "postgresql.conf").open("a") as fh:
        fh.write(
            "listen_addresses = '127.0.0.1'\n"
            "fsync = off\nsynchronous_commit = off\nfull_page_writes = off\n"
            "shared_buffers = 16MB\nmax_connections = 40\n"
            "wal_level = replica\nmax_wal_senders = 4\nhot_standby = on\n" + extra
        )


__all__ = [
    "COMMAND_TIMEOUT_S",
    "SOCKET_PATH_MAX",
    "SOCKET_ROOT",
    "Certs",
    "Cluster",
    "common_conf",
    "crl_hash",
    "initdb",
    "make_certs",
    "make_crl",
    "make_socket_dir",
    "openssl_cli",
    "pg_bindir",
    "remove_work",
    "run",
    "socket_dir",
    "stop_leftovers",
]
