#!/usr/bin/env python3
"""A query parameter the ORM refuses is a 400 naming it, never a 500.

What was wrong. ``FieldFilter`` validated the SHAPE of every filter parameter —
that the field is in ``filterset_fields``, that the lookup is one of a fixed
set, that both segments are plain identifiers — and then handed the values
straight to ``filter()``. The query builder has its own refusals, which the
shape checks cannot anticipate: a value the column cannot hold (``?price=abc``
on a money column) and a lookup whose stored form gives no recoverable answer
(``?price__icontains=1`` on the same column). Both raise a ``ValueError``,
which nothing on the filter path caught and nothing in the exception registry
maps, so the request boundary logged a traceback and answered 500.

Why it mattered. A 500 says the server broke. Here the server understood the
request perfectly and refuses it, which is a 400, and it knows exactly which
parameter it refuses and why — a fact a client needs and a 500 body cannot
carry. It also puts a client-triggerable traceback in the error log, so a
crawler walking query strings looks like an outage.

What this proves. Both shapes answer 400 with the unified ``detail``/``status``
/``errors`` body; the parameter is named in the detail and is the key of the
errors map; the reason the ORM gave travels with it; a filter the column CAN
answer still returns rows; and the refusal happens whichever position the bad
parameter takes among several good ones.

Measured peak RSS: 120 MB — one process, one small table, no server.

Run: uv run hyper-test rest_filter_bad_param

# hyper-test: db_isolated
"""

import asyncio
import decimal

from hyperdjango import HyperApp
from hyperdjango.database import Database, set_db
from hyperdjango.fields import MoneyField, create_field
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.rest import (
    AllowAny,
    APIRouter,
    FieldFilter,
    ModelSerializer,
    ModelViewSet,
)
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

# env-boundary: the suite-local database locator every db_isolated file
# resolves, not a framework configuration read.
DB_URL = isolated_database_url()

TABLE = "rest_filter_bad_param_items"


class PricedItem(TimestampMixin, Model):
    """A column whose stored form answers some questions and not others."""

    class Meta:
        table = TABLE

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(max_length=100)
    quantity: int = Field(default=0)
    price: decimal.Decimal = create_field(
        MoneyField(currency="USD", max_digits=12, decimal_places=2),
        default=decimal.Decimal("1.00"),
    )


class PricedItemSerializer(ModelSerializer):
    class Meta:
        model = PricedItem
        fields = "__all__"
        read_only_fields = ["id"]


class PricedItemViewSet(ModelViewSet):
    serializer_class = PricedItemSerializer
    model = PricedItem
    permission_classes = (AllowAny,)
    filter_backends = (FieldFilter,)
    filterset_fields = ("name", "quantity", "price")
    ordering = ("id",)


def build_app() -> HyperApp:
    app = HyperApp(title="rest-filter-bad-param-fixture", debug=False)
    router = APIRouter(prefix="/api")
    router.register("items", PricedItemViewSet)
    router.mount(app.router, namespace="api")
    return app


def check_refusal(client: TestClient, query: str, parameter: str, label: str) -> None:
    """One refused parameter: the status, the body shape, and what it names."""
    response = client.get(f"/api/items/?{query}")
    status = response.status
    check(f"{label}.answers 400", status == 400, f"answered {status}")
    if status != 400:
        return
    body = response.json()
    check(
        f"{label}.carries the unified body",
        set(body) >= {"detail", "status"},
        f"body keys {sorted(body)}",
    )
    check(
        f"{label}.the status field agrees",
        body.get("status") == 400,
        f"status field {body.get('status')!r}",
    )
    check(
        f"{label}.the detail names the parameter",
        parameter in str(body.get("detail", "")),
        f"detail {body.get('detail')!r}",
    )
    errors = body.get("errors")
    check(
        f"{label}.the errors map is keyed by the parameter",
        isinstance(errors, dict) and parameter in errors,
        f"errors {errors!r}",
    )
    check(
        f"{label}.and carries the reason the query builder gave",
        isinstance(errors, dict)
        and bool(errors.get(parameter))
        and len(str(errors[parameter][0])) > 10,
        f"errors {errors!r}",
    )


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        await db.execute(f"DROP TABLE IF EXISTS {TABLE} CASCADE")
        await create_table_for_model(PricedItem, db=db)
        await PricedItem.objects.create(
            name="widget", quantity=3, price=decimal.Decimal("9.50")
        )
        await PricedItem.objects.create(
            name="gadget", quantity=7, price=decimal.Decimal("21.00")
        )

        client = TestClient(build_app())

        print("\n── a value the column cannot hold ──")
        check_refusal(client, "price=abc", "price", "value")

        print("\n── a lookup the stored form cannot answer ──")
        check_refusal(client, "price__icontains=1", "price__icontains", "lookup")

        print("\n── the bad parameter is found among good ones ──")
        check_refusal(
            client, "name=widget&price=abc&quantity=3", "price", "among-others"
        )
        check_refusal(client, "price=abc&name=widget", "price", "first-of-several")

        print("\n── a filter the column can answer still works ──")
        ok = client.get("/api/items/?price__gte=10")
        check("supported.answers 200", ok.status == 200, f"{ok.status}")
        if ok.status == 200:
            payload = ok.json()
            rows = payload["results"] if isinstance(payload, dict) else payload
            names = sorted(row["name"] for row in rows)
            check(
                "supported.and returns the rows above the bound",
                names == ["gadget"],
                f"returned {names}",
            )

        plain = client.get("/api/items/?name=widget")
        check("exact.answers 200", plain.status == 200, f"{plain.status}")
        if plain.status == 200:
            payload = plain.json()
            rows = payload["results"] if isinstance(payload, dict) else payload
            check(
                "exact.and returns the matching row",
                [row["name"] for row in rows] == ["widget"],
                f"returned {rows}",
            )
    finally:
        await db.execute(f"DROP TABLE IF EXISTS {TABLE} CASCADE")
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
