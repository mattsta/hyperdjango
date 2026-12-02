#!/usr/bin/env python3
"""A nested route's parent key reaches the view — on the native server too.

What was wrong. ``NestedRouter`` mounts ``/owners/{owner_id:int}/pets/``
beside the parent's own ``/owners/{id:int}``. The native server resolves both
through one radix trie, and a trie's parameter node is SHARED by every pattern
that walks it — so it held ONE name, the first one registered: ``id``. Every
capture a match produced was keyed by the node's name, so the nested route's
handler was called with ``{"id": 1}`` for a path its pattern declares as
``{owner_id}``. The Python router had stopped trusting the trie's names long
ago (it relabels captures with the route record's own); the native HTTP path,
the WebSocket gate and the fast routes had not. Under ``TestClient`` (the
Python router) the nested list was right; served natively it was empty.

Why nobody saw it. The view read ``self.kwargs.get("owner_id")``, got ``None``
and filtered ``owner_id IS NULL`` — a well-formed query answering
``{"count": 0, "results": []}`` with a 200. The bookstore e2e check guarding
it sat behind ``if results:``. ``NestedViewSetMixin`` did worse on the same
miss: it skipped the filter and served every parent's rows.

What this proves, over the Python router (``TestClient``) AND the native
server (``AppRunner``), against one live table:

  * the nested list counts and returns exactly the named parent's rows, for
    each parent — the platform ``NestedViewSetMixin`` and a hand-written
    ``get_queryset`` reading ``self.path_param`` alike;
  * the nested detail finds a child through its parent and 404s a child of
    another parent (the scope holds on the detail route);
  * the parent's own detail route, which registered the shared node first,
    still reads its ``id``;
  * a view reading a path parameter its route does not capture answers the
    unified 500 — a nested-scoped viewset mounted on a plain router, and a
    detail view whose lookup kwarg the route does not name — never an empty
    200, every parent's rows, or a 404.

Measured peak RSS: 356 MB (this process and the native server it starts).

Run: uv run hyper-test rest_nested_router_live
"""

# hyper-test: e2e

import asyncio
import os
import sys
from collections.abc import Callable
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import TEST_PORTS, AppRunner, http_get  # noqa: E402

from hyperdjango import HyperApp  # noqa: E402
from hyperdjango.database import Database, set_db  # noqa: E402
from hyperdjango.mixins import TimestampMixin  # noqa: E402
from hyperdjango.models import Field, Model  # noqa: E402
from hyperdjango.rest import (  # noqa: E402
    AllowAny,
    APIRouter,
    ModelSerializer,
    NestedRouter,
    NestedViewSetMixin,
    PageNumberPagination,
    ReadOnlyModelViewSet,
)
from hyperdjango.testing import TestClient  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    hyper_setup,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.reads import field, objs  # noqa: E402
from hyperdjango.types import JSONValue  # noqa: E402

# env-boundary: the suite-local database locator every e2e file resolves, not
# a framework configuration read.
DB_URL = isolated_database_url()
PORT = TEST_PORTS["rest_nested_router_live"]

#: Rows the seed gives each owner, by name. Ids are assigned in this order.
PETS = {"alice": ("rex", "tom", "fido"), "bob": ("kit",)}


class NestedOwner(TimestampMixin, Model):
    class Meta:
        table = "rest_nested_live_owners"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(max_length=100)


class NestedPet(TimestampMixin, Model):
    class Meta:
        table = "rest_nested_live_pets"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(max_length=100)
    owner_id: int = Field(foreign_key=NestedOwner)


class NestedOwnerSerializer(ModelSerializer):
    class Meta:
        model = NestedOwner
        fields = ["id", "name"]


class NestedPetSerializer(ModelSerializer):
    class Meta:
        model = NestedPet
        fields = ["id", "name", "owner_id"]


class OwnerViewSet(ReadOnlyModelViewSet):
    serializer_class = NestedOwnerSerializer
    model = NestedOwner
    permission_classes = (AllowAny,)


class OwnerPetsViewSet(NestedViewSetMixin, ReadOnlyModelViewSet):
    """The platform way: the mixin scopes by the parent the URL names."""

    serializer_class = NestedPetSerializer
    model = NestedPet
    permission_classes = (AllowAny,)
    pagination_class = PageNumberPagination
    parent_lookup_field = "owner_id"


class OwnerPetsByHandViewSet(ReadOnlyModelViewSet):
    """A hand-written scope, reading the parent through ``path_param``."""

    serializer_class = NestedPetSerializer
    model = NestedPet
    permission_classes = (AllowAny,)

    def get_queryset(self):
        return NestedPet.objects.filter(owner_id=self.path_param("owner_id"))


class MisroutedDetailViewSet(ReadOnlyModelViewSet):
    """A detail view reading a lookup kwarg its route does not capture."""

    serializer_class = NestedPetSerializer
    model = NestedPet
    permission_classes = (AllowAny,)
    lookup_url_kwarg = "pet_id"


app = HyperApp(title="RestNestedLiveFixture", database=DB_URL)
_router = APIRouter(prefix="/api")
_router.register("owners", OwnerViewSet)
# Scoped by its parent, but mounted where no parent is named: every request
# to it must be refused rather than served every owner's pets.
_router.register("loose-pets", OwnerPetsViewSet, basename="loose-pet")
_router.register("misrouted", MisroutedDetailViewSet, basename="misrouted")
_nested = NestedRouter(parent_router=_router, parent_prefix="owners", lookup="owner_id")
_nested.register("pets", OwnerPetsViewSet)
_nested.register("hand-pets", OwnerPetsByHandViewSet, basename="hand-pet")
_router.mount(app.router, namespace="api")
_nested.mount(app.router, namespace="api")


async def seed(db=None) -> None:
    for owner_name, pet_names in PETS.items():
        owner = NestedOwner(name=owner_name)
        await owner.save()
        for pet_name in pet_names:
            await NestedPet(name=pet_name, owner_id=owner.id).save()


#: One GET, answered as (status, parsed body) by whichever server is under test.
Fetch = Callable[[str], tuple[int, JSONValue]]


def run_checks(label: str, get: Fetch) -> None:
    print(f"\n── {label} ──")

    # alice is owner 1 with pets 1..3; bob is owner 2 with pet 4.
    for owner_id, names in ((1, PETS["alice"]), (2, PETS["bob"])):
        for route in ("pets", "hand-pets"):
            status, body = get(f"/api/owners/{owner_id}/{route}/")
            check(
                f"{label}: {route} of owner {owner_id} answers 200",
                status == 200,
                f"{status} {body}",
            )
            if status != 200:
                continue
            rows = objs(body, "results") if route == "pets" else objs(body)
            if route == "pets":
                check(
                    f"{label}: {route} of owner {owner_id} counts its rows",
                    field(body, "count", int) == len(names),
                    f"{body}",
                )
            check(
                f"{label}: {route} of owner {owner_id} returns exactly its rows",
                sorted(field(r, "name", str) for r in rows) == sorted(names)
                and all(field(r, "owner_id", int) == owner_id for r in rows),
                f"{body}",
            )

    status, body = get("/api/owners/1/pets/2")
    check(
        f"{label}: nested detail finds a child through its parent",
        status == 200 and field(body, "name", str) == "tom",
        f"{status} {body}",
    )
    status, body = get("/api/owners/2/pets/2")
    check(
        f"{label}: nested detail 404s another parent's child",
        status == 404,
        f"{status} {body}",
    )

    status, body = get("/api/owners/1")
    check(
        f"{label}: the parent's own detail still reads its id",
        status == 200 and field(body, "name", str) == "alice",
        f"{status} {body}",
    )

    for path, what in (
        ("/api/loose-pets/", "a parent-scoped list with no parent in its route"),
        ("/api/misrouted/1", "a detail view whose lookup the route does not name"),
    ):
        status, body = get(path)
        check(
            f"{label}: {what} is the unified 500",
            status == 500
            and field(body, "status", int) == 500
            and field(body, "detail", str) != "",
            f"{status} {body}",
        )


async def run_in_process() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        client = TestClient(app)

        def get(path: str) -> tuple[int, JSONValue]:
            response = client.get(path)
            return response.status, response.json()

        run_checks("python router", get)
    finally:
        await db.disconnect()


def main() -> bool:
    scripts_dir = str(Path(__file__).resolve().parent)
    existing = os.environ.get("PYTHONPATH", "")
    pythonpath = scripts_dir + (os.pathsep + existing if existing else "")
    module = Path(__file__).stem
    env = {**os.environ, "PYTHONPATH": pythonpath, "DATABASE_URL": DB_URL}

    hyper_setup(f"{module}:app", seed=f"{module}:seed", env=env)

    asyncio.run(run_in_process())

    base = f"http://127.0.0.1:{PORT}"

    def get(path: str) -> tuple[int, JSONValue]:
        response = http_get(base + path)
        return response.status, response.json

    with AppRunner(f"{module}:app", port=PORT, env=env):
        run_checks("native server", get)
    return finish()


if __name__ == "__main__":
    run_main(main)
