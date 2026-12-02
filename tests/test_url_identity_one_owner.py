"""Gate: "which database does this URL reach" and "this URL without its
password" are answered by the connection-parameter parser, never by string
surgery on the URL.

``Database.cache_source_now`` keyed its fallback result identity (a cluster
whose system id the role cannot read) on ``_password_free_url``: an
``rsplit("@")`` on the authority and a ``password=`` filter on the query.
It missed ``?host=``, ``passfile`` and every other libpq spelling, so two
URLs reaching one database keyed two caches (they differ in
``application_name`` or ``sslmode``), while ``Database.__eq__`` already asked
the parser (``connparams.database_identity``).

The owners: ``hyperdjango.connparams`` (``database_identity``; the URL
builders) and ``hyperdjango.urlsafe`` (``redact_url_password``, held to
parity with the native ``redactDsn``).

Refused in ``hyperdjango/`` and ``services/`` (their test directories
aside): ``rsplit("@", 1)`` -- splitting a URL's credentials off by hand --
outside those two modules, except where the split is not an identity or a
redaction (listed with why).
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

from hyperdjango.connparams import database_identity

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

_ROOTS = ("hyperdjango", "services")
_TEST_DIRS = frozenset({"pyjobby_tests", "tests"})
OWNERS = frozenset({"hyperdjango/connparams.py", "hyperdjango/urlsafe.py"})

#: Credential splits that are neither an identity nor a redaction, with why.
NOT_IDENTITY: frozendict[str, str] = frozendict(
    {
        "hyperdjango/conf.py": (
            "resolve_database_url keeps the URL's own credentials and splits "
            "off the host list only to fill libpq's PG* environment defaults "
            "into it"
        ),
    }
)

AT_SPLIT = re.compile(r"""\.rsplit\(\s*["']@["']""")


def splits_in(source: str, label: str) -> list[str]:
    return [
        f"{label}:{number}: {line.strip()}"
        for number, line in enumerate(source.splitlines(), start=1)
        if AT_SPLIT.search(line)
    ]


def _scan() -> list[str]:
    found: list[str] = []
    for root in _ROOTS:
        for path in shipped(REPO_ROOT / root, "*.py"):
            rel = path.relative_to(REPO_ROOT)
            label = str(rel)
            if label in OWNERS or label in NOT_IDENTITY or _TEST_DIRS & set(rel.parts):
                continue
            source = read_source(path)
            if source is not None:
                found += splits_in(source, label)
    return found


def test_the_gate_finds_a_credential_split() -> None:
    assert splits_in('userinfo, host = netloc.rsplit("@", 1)\n', "a.py")
    assert not splits_in('name.split("@")\n', "b.py")


def test_every_exemption_is_still_needed() -> None:
    for label in NOT_IDENTITY:
        source = read_source(REPO_ROOT / label)
        assert source is not None, f"{label} is gone; drop its exemption"
        assert splits_in(source, label), f"{label} splits nothing now; drop it"


def test_url_identity_lives_only_in_the_parser() -> None:
    found = _scan()
    assert not found, (
        "a URL's credentials split by hand -- ask connparams.database_identity "
        "or urlsafe.redact_url_password:\n" + "\n".join(found)
    )


def test_session_labels_do_not_change_the_database() -> None:
    plain = "postgresql://app:pw@db.example:5432/shop"
    assert database_identity(plain) == database_identity(
        "postgresql://app:other@db.example:5432/shop?application_name=x&sslmode=require"
    )
    assert database_identity(plain) != database_identity(
        "postgresql://app:pw@db.example:5432/other"
    )
