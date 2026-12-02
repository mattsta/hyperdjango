#!/usr/bin/env python3
# hyper-test: unit
"""The ORM, the response layer and the task queue no longer reach up a layer to work.

Run: uv run hyper-test import_cycles_broken

What was wrong
--------------
Three functions imported a higher layer inside themselves because the
module-level import would close a cycle. ``QuerySet.guard_filter`` imported the
guard SQL generator: asking for ``hyperdjango.guard.sql`` runs the guard package,
which reaches ``auth.user`` — a model — and the model layer is built on
``query``. The query compiler's nullability reader imported the model layer
for its annotation helpers, and the model layer imports ``query`` at its top.
A streaming response imported the tenancy layer on every streamed body to
re-enter its tenant, and tenancy reaches ``response`` through its exceptions.
Each was a trip through the import machinery on the call and a layering
inversion the import graph could not show. Beside them, ``HyperApp.task``
imported the task queue inside itself because the queue pulled in the whole
tenancy layer — the ``Tenant`` model included — for the four context functions
it needs.

What the fix is
---------------
The shared pieces moved to leaves: ``guard/compiled.py`` holds the compiled
policy records so the registry can own the SQL generator
(``PolicyRegistry.where_clause``) and the ORM calls the registry it is handed;
``model_annotations.py`` holds the annotation reader; ``tenantref.py`` holds
``TenantRef`` and the ``ContextVar`` carrying it. Each old name is re-exported
where it was, so no caller changes.

What this proves
----------------
* ``guard_filter`` compiles a policy's WHERE clause and its parameter into the
  query, and a resource with no policy denies every row; the registry answers
  None for a resource it does not hold.
* The tenancy layer's context names ARE the leaf's objects — one ContextVar,
  not two that a reader and a writer could split across.
* A streamed body advances inside the tenant that created it, and outside it
  none is active.
* The nullability reader still sees ``X | None`` and ``default=None`` columns.
* In a fresh interpreter: importing ``query`` loads no guard, auth or tenancy
  module; importing ``response`` loads no tenancy module; importing ``tasks``
  loads no tenancy module and registers no table; importing ``app`` registers
  exactly the tables it did before the task queue and file router moved to its
  top.

Measured peak RSS: 215 MB.
"""

import asyncio
import json
import subprocess
import sys
from pathlib import Path

from hyperdjango import response as response_module
from hyperdjango import tenancy, tenantref
from hyperdjango.guard.registry import PolicyRegistry
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model
from hyperdjango.query import _model_nullable_columns
from hyperdjango.testkit import check, finish, run_main

_ROOT = Path(__file__).resolve().parent.parent

#: The modules a probe reports on: the layers the ORM and the response must not
#: need, and the table registry an import populates.
_WATCHED = (
    "hyperdjango.guard",
    "hyperdjango.auth.user",
    "hyperdjango.tenancy",
    "hyperdjango.models",
)

#: What ``import hyperdjango.app`` registered before this change: the three
#: tables of the modules app has always imported at its top.
_APP_TABLES = [
    "hyper_cache",
    "hyper_query_cache_versions",
    "hyper_security_log",
    "hyper_slow_queries",
]


class IcForum(TimestampMixin, Model):
    class Meta:
        table = "ic_forums"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(max_length=100)
    is_public: bool = Field(default=False)
    note: str | None = Field(default=None)
    summary: str = Field(default=None)


_POLICY = """
resource IcForum {
    allow read where {
        resource.is_public = true
    }
}
"""


def check_guard_filter_asks_the_registry() -> None:
    registry = PolicyRegistry()
    registry.load_string(_POLICY)

    compiled = IcForum.objects.guard_filter(None, "read", registry=registry).to_sql()
    check(
        "guard_filter puts the policy predicate into the WHERE clause",
        '"is_public"' in compiled.sql and "FALSE" not in compiled.sql,
        compiled.sql,
    )
    check(
        "guard_filter binds the policy's value as a parameter",
        list(compiled.params) == [True],
        repr(compiled.params),
    )

    denied = IcForum.objects.guard_filter(
        None, "read", registry=registry, resource_name="NoSuchResource"
    ).to_sql()
    check(
        "a resource with no policy denies every row",
        "FALSE" in denied.sql and not denied.params,
        denied.sql,
    )
    check(
        "the registry answers None for a resource it does not hold",
        registry.where_clause(
            "NoSuchResource", "read", user_fields=None, table_name="t"
        )
        is None,
    )
    fragment = registry.where_clause(
        "IcForum", "read", user_fields=None, table_name="ic_forums"
    )
    check(
        "the registry qualifies the predicate by the table it is given",
        fragment is not None and '"ic_forums"' in fragment.sql,
        "" if fragment is None else fragment.sql,
    )


def check_one_tenant_context() -> None:
    check(
        "tenancy re-exports the leaf's ContextVar itself",
        tenancy._current_tenant is tenantref._current_tenant,
    )
    check(
        "tenancy re-exports the leaf's TenantRef and TenantKind",
        tenancy.TenantRef is tenantref.TenantRef
        and tenancy.TenantKind is tenantref.TenantKind,
    )
    with tenancy.tenant_context(7, kind=tenancy.TenantKind.TEAM):
        seen = tenantref.get_tenant()
    check(
        "a tenant set through tenancy is the one the leaf reads",
        seen is not None
        and seen.tenant_id == 7
        and seen.kind is tenantref.TenantKind.TEAM,
        repr(seen),
    )


async def _chunks_seen() -> tuple[list[int | None], int | None]:
    async def body():
        for _ in range(3):
            current = tenantref.get_tenant()
            yield None if current is None else current.tenant_id

    with tenantref.tenant_context(41, hierarchy=(1, 41), slug="acme"):
        stream = response_module._bind_stream_tenant(body())
    outside = tenantref.get_tenant()
    seen = [chunk async for chunk in stream]
    return seen, (None if outside is None else outside.tenant_id)


def check_stream_binds_its_tenant() -> None:
    seen, outside = asyncio.run(_chunks_seen())
    check(
        "every chunk of a streamed body is produced inside its tenant",
        seen == [41, 41, 41],
        repr(seen),
    )
    check("the tenant does not leak past the stream", outside is None, repr(outside))
    body = iter(())
    check(
        "with no tenant active the body is returned unchanged",
        response_module._bind_stream_tenant(body) is body,
    )


def check_nullable_columns() -> None:
    nullable = _model_nullable_columns(IcForum)
    check(
        "the nullability reader sees `X | None` and default=None columns",
        {"note", "summary"} <= nullable,
        repr(sorted(nullable)),
    )
    check(
        "a required column is not nullable",
        "title" not in nullable and "id" not in nullable,
        repr(sorted(nullable)),
    )


def _probe(module: str) -> dict[str, list[str]]:
    """Import ``module`` first in a fresh interpreter; what it loaded and registered."""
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
    if proc.returncode != 0:
        return {"error": [proc.stdout + proc.stderr]}
    return json.loads(proc.stdout.strip().splitlines()[-1])


def check_fresh_interpreter_layering() -> None:
    query = _probe("hyperdjango.query")
    check(
        "importing query loads no guard, auth, tenancy or model module",
        query.get("loaded") == [],
        repr(query),
    )
    response = _probe("hyperdjango.response")
    check(
        "importing response loads no tenancy module",
        "hyperdjango.tenancy" not in response.get("loaded", ["?"]),
        repr(response),
    )
    tasks = _probe("hyperdjango.tasks")
    check(
        "importing tasks loads no tenancy module and registers no table",
        "hyperdjango.tenancy" not in tasks.get("loaded", ["?"])
        and tasks.get("tables") == [],
        repr(tasks),
    )
    app = _probe("hyperdjango.app")
    check(
        "importing app registers exactly the tables it always did",
        app.get("tables") == _APP_TABLES,
        repr(app),
    )


def main() -> bool:
    check_guard_filter_asks_the_registry()
    check_one_tenant_context()
    check_stream_binds_its_tenant()
    check_nullable_columns()
    check_fresh_interpreter_layering()
    return finish()


if __name__ == "__main__":
    run_main(main)
