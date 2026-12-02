#!/usr/bin/env python3
# hyper-test: unit
"""The metering engine reaches its generation without importing the auth package.

Run: uv run hyper-test generations_leaf

What was wrong
--------------
The metering engine keeps a named generation — the ``metering`` row of
``hyper_auth_generations`` — so every process learns when a meter or an
account it cached was deactivated elsewhere. The model for that table and the
two helpers that raise and read one of its rows lived in ``auth/user.py``, so
``hyperdjango.metering`` imported ``hyperdjango.auth.user`` for them, and with
it the whole ``hyperdjango.auth`` package: argon2 hashing, the RBAC models,
sessions. A usage-metering subsystem carried the authorization layer as a
dependency for three names that depend on nothing but the model layer.

What the fix is
---------------
``hyperdjango/generations.py`` is a leaf that holds ``AuthGeneration``,
``raise_named_generation`` and ``read_named_generation`` and imports only the
model layer. The auth package (the policy generation, the session models, the
RBAC table list) and the metering engine both import it. The table name,
columns and index are unchanged; the shipped-models migration diff keeps
proving the schema matches.

What this proves
----------------
* In a fresh interpreter, importing ``hyperdjango.metering`` loads no
  ``hyperdjango.auth`` module, and still registers ``hyper_auth_generations``.
* Importing ``hyperdjango.generations`` first loads neither auth nor metering.
* Every consumer holds the one model class — auth's RBAC table list, the
  session models and the metering engine name the same object — and that
  class still declares ``hyper_auth_generations`` with its ``name`` primary
  key, ``value`` and ``seq`` columns.

Measured peak RSS: 156 MB.
"""

import json
import subprocess
import sys
from pathlib import Path

from hyperdjango import generations, metering
from hyperdjango.auth import db_sessions, permissions
from hyperdjango.auth import user as auth_user
from hyperdjango.testkit import check, finish, run_main

_ROOT = Path(__file__).resolve().parent.parent

_WATCHED = (
    "hyperdjango.auth",
    "hyperdjango.auth.user",
    "hyperdjango.auth.permissions",
    "hyperdjango.metering",
)


def _probe(module: str) -> tuple[list[str], list[str]]:
    """Import ``module`` first in a fresh interpreter; (watched loaded, tables)."""
    proc = subprocess.run(
        [
            sys.executable,
            str(_ROOT / "scripts" / "_import_one.py"),
            module,
            "--report",
            ",".join(_WATCHED),
        ],
        capture_output=True,
        text=True,
        cwd=str(_ROOT),
        timeout=120,
    )
    check(
        f"{module} imports first in a fresh interpreter",
        proc.returncode == 0,
        proc.stdout + proc.stderr,
    )
    if proc.returncode != 0:
        return [], []
    report = json.loads(proc.stdout.strip().splitlines()[-1])
    return report["loaded"], report["tables"]


def check_metering_does_not_import_auth() -> None:
    loaded, tables = _probe("hyperdjango.metering")
    check(
        "importing metering loads no auth module",
        [m for m in loaded if m.startswith("hyperdjango.auth")] == [],
        repr(loaded),
    )
    check(
        "importing metering registers the generation table it writes",
        "hyper_auth_generations" in tables,
        repr(tables),
    )


def check_generations_is_a_leaf() -> None:
    loaded, _ = _probe("hyperdjango.generations")
    check(
        "importing generations loads neither auth nor metering",
        loaded == [],
        repr(loaded),
    )


def check_one_model_class() -> None:
    model = generations.AuthGeneration
    check(
        "auth's RBAC table list provisions the leaf's model",
        model in auth_user.RBAC_MODELS,
    )
    check(
        "the session models provision the leaf's model",
        model in db_sessions.SESSION_MODELS,
    )
    check(
        "the metering engine names the leaf's model", metering.AuthGeneration is model
    )
    check(
        "the policy generation is raised and read by the leaf's helpers",
        permissions.raise_named_generation is generations.raise_named_generation
        and permissions.read_named_generation is generations.read_named_generation,
    )
    check(
        "the metering generation is raised and read by the leaf's helpers",
        metering.raise_named_generation is generations.raise_named_generation
        and metering.read_named_generation is generations.read_named_generation,
    )
    check(
        "the table keeps its name",
        model._meta.table == "hyper_auth_generations",
        model._meta.table,
    )
    columns = [f for f in model._meta.fields if f not in ("created_at", "updated_at")]
    check(
        "the table keeps its columns",
        sorted(columns) == ["name", "seq", "value"],
        repr(columns),
    )
    check(
        "name is the primary key", model._meta.pk_field == "name", model._meta.pk_field
    )


def main() -> bool:
    check_metering_does_not_import_auth()
    check_generations_is_a_leaf()
    check_one_model_class()
    return finish()


if __name__ == "__main__":
    run_main(main)
