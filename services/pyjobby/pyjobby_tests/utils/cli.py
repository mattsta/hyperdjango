"""Driving ``hyper jobs ...`` in-process, and pointing it somewhere wrong.

Every command runs on an event loop of its own (the platform dispatcher's
``asyncio.run``), so a test never invokes one on the test's loop: the async
runners here hand :func:`jobs_cli` to a worker thread, and a synchronous
test calls it directly.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from urllib.parse import quote, urlsplit, urlunsplit

from hyperdjango.jobs import (
    commands,  # noqa: F401 -- registers every `hyper jobs` command
)
from hyperdjango.jobs.commandline import GROUP
from hyperdjango.jobs.doctor import CATEGORY
from hyperdjango.testkit import CommandRun, invoke_command


@dataclass(frozen=True, slots=True)
class Finding:
    """One check of the platform doctor's report, as its JSON carries it.

    ``status`` is upper-cased (``PASS``/``WARN``/``FAIL``/``SKIP``), the way
    every report format but the JSON prints it.
    """

    status: str
    message: str
    detail: str
    hint: str

    @property
    def pair(self) -> tuple[str, str]:
        """(status, message): what most assertions are about."""
        return (self.status, self.message)


def url_variant(
    database_url: str,
    *,
    database: str | None = None,
    host: str | None = None,
    port: int | None = None,
    user: str | None = None,
    password: str | None = None,
) -> str:
    """``database_url`` with the named components replaced and everything
    else -- its query string, the file's search_path options among them --
    kept. The way to point a command at a wrong database, port or role
    without hand-building a DSN."""
    parts = urlsplit(database_url)
    netloc_host = host if host is not None else (parts.hostname or "")
    if ":" in netloc_host:
        netloc_host = f"[{netloc_host}]"
    netloc_port = port if port is not None else parts.port
    netloc_user = user if user is not None else parts.username
    netloc_password = password if password is not None else parts.password
    auth = ""
    if netloc_user:
        auth = quote(netloc_user, safe="")
        if netloc_password:
            auth += f":{quote(netloc_password, safe='')}"
        auth += "@"
    netloc = f"{auth}{netloc_host}" + (f":{netloc_port}" if netloc_port else "")
    path = f"/{database}" if database is not None else parts.path
    return urlunsplit(parts._replace(netloc=netloc, path=path))


def jobs_cli(
    args: list[str], *, input: str | None = None, terminal: bool = False
) -> CommandRun:
    """Run ``hyper jobs <args>`` in-process, from a thread with no running
    event loop; ``input`` is what stdin reads (typed at a terminal when
    ``terminal``)."""
    return invoke_command([GROUP, *args], input=input, terminal=terminal)


async def run_cli(
    *args: str, input: str | None = None, terminal: bool = False
) -> CommandRun:
    """Invoke ``hyper jobs`` with exactly ``args``, in a worker thread."""
    return await asyncio.to_thread(jobs_cli, list(args), input=input, terminal=terminal)


async def run_doctor(database_url: str, *args: str) -> CommandRun:
    """Invoke ``hyper jobs doctor --json`` against ``database_url``, in a
    worker thread: the platform's JSON report, which :func:`doctor_findings`
    reads."""
    return await run_cli("--database", database_url, "doctor", "--json", *args)


def doctor_findings(report: str) -> dict[str, Finding]:
    """The ``jobs`` category of a platform doctor JSON report (``hyper
    jobs doctor --json`` / ``hyper doctor --json``), keyed by check name,
    in the order the checks ran."""
    findings: dict[str, Finding] = {}
    for category in json.loads(report)["categories"]:
        if category["name"] != CATEGORY:
            continue
        for check in category["checks"]:
            findings[check["name"]] = Finding(
                status=check["status"].upper(),
                message=check["message"],
                detail=check["detail"],
                hint=check["hint"],
            )
    return findings


def parse_checks(report: str) -> dict[str, tuple[str, str]]:
    """{check name: (status, message)} from a platform doctor JSON report."""
    return {name: f.pair for name, f in doctor_findings(report).items()}
