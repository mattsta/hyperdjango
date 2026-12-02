"""Validation gate: a bundled service's port is written in one place, the service registry.

``hyperdjango/services_registry.py`` gives every bundled service its port
(the 8600-8699 block); ``hyper service run``, ``hyper service install``, the
companion URLs and the generated docs tables all read it there. The mesh that
predates the registry kept ports of its own -- 8960 (HyperSecret), 8970
(HyperManager), 8980 (the live_config storefront) -- as defaults in the apps'
``__main__`` blocks, the storefront's config, the client docstrings, the
provisioning CLI, the READMEs and the deployment examples. Nothing bound them
any more, and a reader who copied one pointed a client at a port no service
listens on.

So: in what ``services/`` and ``hyperdjango/`` ship, outside the registry, no
file writes a port the registry assigns, nor one of the retired mesh ports, in
a port position (``host:PORT``, ``--port PORT``, ``port=PORT``,
``port: int = PORT``, ``port PORT``, ``PORT=PORT``, ``else PORT``,
``listen PORT``, a ``| PORT |`` table cell). Code reads
``get_service(name).port``; a URL a deployment configures is required
configuration (refused by name when absent); a document names the command that
prints the URL (``hyper service info <name>``) or a placeholder.

``scripts/e2e_helper.py``'s ``TEST_PORTS`` (18100-19999) are the suite's own
band, held by ``tests/test_ports_come_from_the_registry.py``.
"""

import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

# Other test files create and delete files of their own while this scan runs;
# a file gone between the listing and the read is read as nothing.
from _treescan import read_source, shipped  # noqa: E402

from hyperdjango.services_registry import SERVICES  # noqa: E402

REGISTRY = REPO_ROOT / "hyperdjango" / "services_registry.py"
ROOTS = (REPO_ROOT / "services", REPO_ROOT / "hyperdjango")

#: The ports the bundled mesh used before the registry owned ports, by the
#: service that used each. Retired: written nowhere, so a copied example can
#: not point at a port no service binds.
RETIRED_PORTS: frozendict[int, str] = frozendict(
    {8960: "hypersecret", 8970: "hypermanager", 8980: "live_config"}
)

#: A number in a port position: after ``:`` (an authority), ``--port``,
#: ``port =``/``port:``/``port: int =``, ``port`` in prose, ``PORT=``,
#: ``else``, ``listen`` or a table cell's ``|``.
PORT_POSITION = re.compile(
    r"(?:(?<=:)|(?<=--port[ =])|\bport\s*(?::\s*int\s*)?[:=]?\s*"
    r"|\bPORT=|\belse\s+|\blisten\s+|\|\s*)(?P<port>\d{4,5})\b"
)

#: Files that are not text a reader copies a port from.
_BINARY_SUFFIXES = frozenset(
    {".so", ".png", ".jpg", ".jpeg", ".gif", ".ico", ".woff", ".woff2", ".gz"}
)


def owned_ports() -> dict[int, str]:
    """Every port a bundled service owns or once owned, by service name."""
    ports = {service.port: name for name, service in SERVICES.items()}
    ports.update(RETIRED_PORTS)
    return ports


def port_literals(text: str, ports: dict[int, str]) -> list[tuple[int, int, str]]:
    """``(line, port, service)`` for each owned port ``text`` writes in a port
    position."""
    found: list[tuple[int, int, str]] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        for match in PORT_POSITION.finditer(line):
            port = int(match.group("port"))
            if port in ports:
                found.append((lineno, port, ports[port]))
    return found


def _sources() -> list[Path]:
    files: list[Path] = []
    for root in ROOTS:
        files.extend(
            path
            for path in shipped(root, "*")
            if path != REGISTRY and path.suffix not in _BINARY_SUFFIXES
        )
    return files


def test_no_shipped_file_writes_a_service_port():
    ports = owned_ports()
    offenders: list[str] = []
    for path in _sources():
        text = read_source(path)
        if text is None:
            continue
        for lineno, port, service in port_literals(text, ports):
            offenders.append(
                f"{path.relative_to(REPO_ROOT)}:{lineno}: {port} ({service})"
            )
    assert not offenders, (
        "a bundled service's port is the service registry's: read "
        "get_service(name).port, require a configured URL, or name "
        "`hyper service info <name>` in prose:\n\n" + "\n".join(offenders)
    )


def test_the_detector_sees_every_spelling_the_mesh_used():
    """Each line is a spelling a retired port was written in before this gate;
    the last two are numbers that are not ports."""
    ports = owned_ports()
    seen = [
        "    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8960",
        "    uv run hyper start --app services.hypermanager.app:app --port 8970",
        "    port: int = 8980",
        '        base_url="https://secrets.internal:8960",',
        "    export HYPERSECRET_URL=http://127.0.0.1:8960",
        "        proxy_pass http://127.0.0.1:8960;",
        '    - targets: ["secrets.internal:8960"]',
        "uv run hyper service run org_saas                     # port 8625",
        "| **HyperSecret**  | 8613 | Secret store (ciphertext only) |",
        "│  (:8613)         │   subject                  │  (:8611)          │",
    ]
    for line in seen:
        assert port_literals(line, ports), line
    unseen = ["an instant as ISO 8601 text", '"max_age": 8601']
    for line in unseen:
        assert not port_literals(line, ports), line


def test_the_gate_reads_both_trees():
    """A gate that scanned nothing would pass forever."""
    sources = _sources()
    for root in ROOTS:
        assert sum(1 for path in sources if path.is_relative_to(root)) > 50, root
