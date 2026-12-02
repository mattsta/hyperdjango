#!/usr/bin/env python3
"""Print the CREATE TABLE / CREATE INDEX statements for every registered Model.

The DDL generator is the platform's single schema authority, so a change to it
is a change to every table at once. This dumps the whole surface in a stable
order, so two runs can be diffed and the blast radius of a generator change read
off directly instead of guessed at.

Usage:
    uv run python scripts/dump_all_model_ddl.py > logs/ddl_all.txt
"""

from __future__ import annotations

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "services"))

import hyperticket.models  # noqa: E402, F401  — the deepest mixin stack shipped

import hyperdjango.admin  # noqa: E402, F401  — registers the admin models
import hyperdjango.auth.sessions  # noqa: E402, F401
import hyperdjango.auth.user  # noqa: E402, F401
import hyperdjango.cache  # noqa: E402, F401
import hyperdjango.metering  # noqa: E402, F401
import hyperdjango.orgs.api_keys  # noqa: E402, F401
import hyperdjango.orgs.models  # noqa: E402, F401
import hyperdjango.pricing  # noqa: E402, F401
import hyperdjango.ratelimit  # noqa: E402, F401
import hyperdjango.tenancy  # noqa: E402, F401
import hyperdjango.timeline  # noqa: E402, F401
from hyperdjango.models import _model_registry, generate_ddl_for_model  # noqa: E402


def main() -> None:
    for table in sorted(_model_registry):
        model_cls = _model_registry[table]
        print(f"### {table}  ({model_cls.__module__}.{model_cls.__qualname__})")
        for stmt in generate_ddl_for_model(model_cls):
            print(stmt)
        print()


if __name__ == "__main__":
    main()
