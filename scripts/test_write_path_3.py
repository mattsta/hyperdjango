"""The write path's last holes: a chosen password, a racing get-or-create, a flash message two requests touch, a bulk item that is not an object.

What was wrong, and what each section proves against real tables in this
file's own schema:

* ``PermissionChecker.create_user`` hashed whatever it was given. Every
  bundled service's registration handler creates accounts through it, and
  ``ensure_admin_user`` creates the admin panel's account through it from the
  operator's configured password, so "123456" became a real account's password
  on every one of those paths while ``User.set_password`` refused it. Proven:
  a weak password and one too like the username are refused and no row is
  written; the refusal is the unified 400 with the messages under
  ``errors.password``; a strong password creates a user whose password checks.

* ``get_or_create``/``update_or_create`` read, then insert when the read found
  nothing, and tell two racing callers apart only by the unique violation the
  second insert raises. On a lookup no unique key covers nothing raises: both
  callers "create" and the table holds two rows. Proven: such a lookup is
  refused by name (model, fields, the fix) before anything is written; a
  lookup the primary key, a unique column, a ``unique_together`` tuple or a
  unique index covers goes through, and its answer is remembered on the
  table metadata, pinned; two concurrent calls on a covered lookup make one
  row.

* Flash messages were read, changed and written back as part of the whole
  session. Two requests of one session each wrote their own copy, so the
  last to finish decided the list: a page that spent message A and a
  request that added message B, finishing in either order, lost B or
  brought A back. Proven, through ``SessionAuth`` and ``MessageMiddleware``
  on both the in-memory and the database store, in both finishing orders:
  the list ends holding B only. The store's merge keeps the newest
  ``FLASH_MAX_PENDING``.

* A REST bulk item that was not an object reached code that assumed one: a
  string item answered ``"id" in item`` as a substring test, a bulk delete
  item without the key raised ``KeyError`` outside the per-item guard (a 500
  for the whole batch), and field permissions filtered a non-object as if it
  had fields (a 500). Proven: each is a per-item error naming what was sent,
  the other items still apply, and a single create whose body is not an
  object is refused as a 400 by name.

* The REST test double answered a missing row with ``ValueError`` when it had
  no model, which the views read as a server failure. Proven: it raises the
  model base's ``DoesNotExist`` and a retrieve through it is the 404.

Peak RSS from the run JSON: 157 MB (the interpreter and the native module; the
file writes a few dozen rows).

Run: uv run hyper-test write_path_3
"""

# hyper-test: db_isolated

import asyncio
import json

from test_rest import MockQuerySet

from hyperdjango.auth.db_sessions import DatabaseSessionStore, ensure_session_tables
from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.sessions import InMemorySessionStore, SessionAuth
from hyperdjango.auth.user import User, ensure_rbac_tables
from hyperdjango.auth.validators import PasswordValidationError
from hyperdjango.database import Database, set_db
from hyperdjango.exceptions import exception_to_response
from hyperdjango.flash import FLASH_KEY, FLASH_MAX_PENDING, FlashChange
from hyperdjango.immortal import is_immortal
from hyperdjango.messages import MessageMiddleware, success
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Index, Model, create_table_for_model
from hyperdjango.query import RaceUnsafeLookupError
from hyperdjango.request import Request
from hyperdjango.response import Response
from hyperdjango.rest import (
    AllowAny,
    APIException,
    BulkModelViewSet,
    ModelSerializer,
    ModelViewSet,
)
from hyperdjango.serializers import Serializer, SerializerField
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

STRONG = "Quartz-Lantern-8261"
SECRET = "write-path-3-session-secret-0123456789"


# ── Models ────────────────────────────────────────────────────────────────


class Wp3Loose(TimestampMixin, Model):
    """No unique key but the primary key."""

    class Meta:
        table = "wp3_loose"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(default="")
    kind: str = Field(default="")


class Wp3Keyed(TimestampMixin, Model):
    """One unique column, one unique_together pair, one unique index."""

    class Meta:
        table = "wp3_keyed"
        unique_together = [("region", "code")]
        indexes = [Index(fields=("slot", "-shelf"), unique=True)]

    id: int = Field(primary_key=True, auto=True)
    handle: str = Field(unique=True)
    region: str = Field(default="")
    code: str = Field(default="")
    slot: int = Field(default=0)
    shelf: int = Field(default=0)
    note: str = Field(default="")


class Wp3Partial(TimestampMixin, Model):
    """Unique only among some rows: a partial unique index per state."""

    class Meta:
        table = "wp3_partial"
        indexes = [
            Index(fields=("owner",), unique=True, where="state = 'live'"),
            Index(fields=("badge",), unique=True, where="retired IS NULL"),
        ]

    id: int = Field(primary_key=True, auto=True)
    owner: str = Field(default="")
    state: str = Field(default="draft")
    badge: str = Field(default="")
    retired: str | None = Field(default=None)


class Wp3Row(TimestampMixin, Model):
    class Meta:
        table = "wp3_rows"

    id: int = Field(primary_key=True, auto=True)
    label: str = Field(default="")
    owner: str = Field(default="")


# ── 1. create_user validates the password it is given ─────────────────────


async def test_create_user_validates(db: Database) -> None:
    print("\n=== create_user: the password meets the validators ===")
    checker = PermissionChecker(db)

    async def refusal(username: str, password: str) -> PasswordValidationError | None:
        try:
            await checker.create_user(username, password)
        except PasswordValidationError as exc:
            return exc
        return None

    weak = await refusal("wp3-weak", "123456")
    check("a weak password is refused", weak is not None)
    rows = await User.objects.filter(username="wp3-weak").count()
    check("and no account row is written", rows == 0, rows)

    similar = await refusal("wp3-similar", "wp3-similar-2026")
    check(
        "a password too like the username is refused",
        similar is not None
        and any("username" in message for message in similar.messages),
        similar,
    )

    response = exception_to_response(weak)
    body = json.loads(response.body)
    check(
        "the refusal is the unified 400 naming the password's problems",
        response.status == 400
        and body["status"] == 400
        and body["errors"]["password"] == weak.messages
        and all(message in body["detail"] for message in weak.messages),
        body,
    )

    made = await checker.create_user("wp3-strong", STRONG)
    stored = await User.objects.filter(username="wp3-strong").first()
    check(
        "a strong password creates the account and checks",
        stored is not None
        and stored.id == made.id
        and stored.check_password(STRONG)
        and not stored.check_password("123456"),
    )


# ── 2. get_or_create / update_or_create refuse an uncovered lookup ────────


async def test_race_unsafe_lookup(db: Database) -> None:
    print("\n=== get_or_create: a lookup no unique key covers is refused ===")
    await create_table_for_model(Wp3Loose, db=db, drop=True)
    await create_table_for_model(Wp3Keyed, db=db, drop=True)

    async def refused(call) -> RaceUnsafeLookupError | None:
        try:
            await call
        except RaceUnsafeLookupError as exc:
            return exc
        return None

    exc = await refused(Wp3Loose.objects.get_or_create(name="a", kind="b"))
    check(
        "get_or_create on unkeyed fields is refused, naming model and fields",
        exc is not None
        and "Wp3Loose" in str(exc)
        and "'kind', 'name'" in str(exc)
        and "unique constraint" in str(exc),
        exc,
    )
    exc = await refused(Wp3Loose.objects.update_or_create(name="a", defaults={}))
    check("update_or_create on an unkeyed field is refused", exc is not None, exc)
    count = await Wp3Loose.objects.count()
    check("and neither wrote a row", count == 0, count)

    exc = await refused(Wp3Keyed.objects.get_or_create(handle__iexact="x"))
    check("a non-equality lookup on a unique column is refused", exc is not None)
    exc = await refused(Wp3Keyed.objects.get_or_create(region="eu"))
    check("half of a unique_together pair is refused", exc is not None)
    exc = await refused(Wp3Keyed.objects.get_or_create(slot=1))
    check("half of a unique index is refused", exc is not None)

    made, created = await Wp3Keyed.objects.get_or_create(
        handle="h1", defaults={"region": "eu", "code": "1", "slot": 1, "shelf": 1}
    )
    check("a unique column covers the lookup", created and made.id is not None)
    again, created = await Wp3Keyed.objects.get_or_create(handle__exact="h1")
    check("__exact on it is the same lookup", not created and again.id == made.id)
    by_pk, created = await Wp3Keyed.objects.get_or_create(pk=made.id)
    check("the primary key covers it", not created and by_pk.id == made.id)
    pair, created = await Wp3Keyed.objects.get_or_create(region="eu", code="1", slot=1)
    check("a unique_together tuple within the lookup covers it", not created)
    slot, created = await Wp3Keyed.objects.update_or_create(
        slot=1, shelf=1, defaults={"note": "moved"}
    )
    check(
        "a unique index (a descending column included) covers it",
        not created and slot.note == "moved",
    )

    memo = Wp3Keyed._meta.race_safe_lookups
    remembered = [key for key in memo if key == "handle"]
    check(
        "the answer is remembered on the table metadata, pinned",
        remembered == ["handle"]
        and is_immortal(memo)
        and all(is_immortal(key) for key in memo),
        sorted(memo),
    )
    check(
        "a refused lookup is not remembered",
        "kind,name" not in Wp3Loose._meta.race_safe_lookups,
    )

    # A partial unique index constrains only the rows its predicate holds
    # for: it covers a lookup only when the lookup's values pin it.
    await create_table_for_model(Wp3Partial, db=db, drop=True)
    exc = await refused(Wp3Partial.objects.get_or_create(owner="ann"))
    check(
        "a partial unique index does not cover a lookup that leaves its "
        "predicate open (the row written is a draft, which it never constrains)",
        exc is not None and "partial unique index" in str(exc),
        exc,
    )
    exc = await refused(Wp3Partial.objects.get_or_create(owner="ann", state="draft"))
    check("nor one whose values make it false", exc is not None, exc)
    made, created = await Wp3Partial.objects.get_or_create(owner="ann", state="live")
    check("a lookup that pins the predicate is covered", created and made.id)
    exc = await refused(Wp3Partial.objects.get_or_create(badge="b1"))
    check("an IS NULL predicate left open is refused", exc is not None, exc)
    kept, created = await Wp3Partial.objects.get_or_create(badge="b1", retired=None)
    check("and covered when the lookup pins it", created and kept.id)
    check(
        "a partial index's answer depends on the values, so it is never "
        "remembered by the lookup's shape",
        "owner,state" not in Wp3Partial._meta.race_safe_lookups,
        sorted(Wp3Partial._meta.race_safe_lookups),
    )

    results = await asyncio.gather(
        Wp3Keyed.objects.get_or_create(handle="race", defaults={"slot": 9}),
        Wp3Keyed.objects.get_or_create(handle="race", defaults={"slot": 9}),
        return_exceptions=True,
    )
    rows = await Wp3Keyed.objects.filter(handle="race").count()
    check(
        "two concurrent covered calls make one row",
        rows == 1 and not any(isinstance(r, BaseException) for r in results),
        (rows, results),
    )


# ── 3. Flash messages: two requests of one session ────────────────────────


def _request(cookie_name: str, signed: str, headers: dict[str, str]) -> Request:
    return Request(
        method="GET",
        path="/",
        query_string="",
        headers={"cookie": f"{cookie_name}={signed}", **headers},
        body=b"",
    )


async def _race(store, page_first: bool) -> list[str]:
    """One session holding message A. Request 1 adds B; request 2 renders a
    page (spending A). Both load before either writes; ``page_first`` picks
    which one finishes — and writes — first."""
    auth = SessionAuth(secret=SECRET, store=store)
    seeded = store.create({FLASH_KEY: [{"id": "a", "level": 25, "text": "A"}]})
    sid = await seeded if asyncio.iscoroutine(seeded) else seeded
    signed = auth._sign_session_id(sid)
    middleware = MessageMiddleware()
    loaded_1 = asyncio.Event()
    loaded_2 = asyncio.Event()
    first_done = asyncio.Event()

    async def adds(request):
        loaded_1.set()
        await loaded_2.wait()
        if page_first:
            await first_done.wait()
        success(request, "B")
        return Response.redirect("/next")

    async def page(request):
        loaded_2.set()
        await loaded_1.wait()
        if not page_first:
            await first_done.wait()
        return Response.html("<p>page</p>")

    async def run_adds():
        await auth(
            _request(auth.cookie_name, signed, {}),
            lambda request: middleware(request, adds),
        )
        if not page_first:
            first_done.set()

    async def run_page():
        await auth(
            _request(auth.cookie_name, signed, {}),
            lambda request: middleware(request, page),
        )
        if page_first:
            first_done.set()

    await asyncio.gather(run_adds(), run_page())
    got = store.get(sid)
    data = await got if asyncio.iscoroutine(got) else got
    return [m["text"] for m in data.get(FLASH_KEY, [])]


async def test_flash_race(db: Database) -> None:
    print("\n=== flash messages: two requests of one session both land ===")
    memory = InMemorySessionStore()
    check(
        "in-memory store, page finishes first: B kept, A spent",
        await _race(memory, page_first=True) == ["B"],
    )
    check(
        "in-memory store, page finishes last: B kept, A spent",
        await _race(memory, page_first=False) == ["B"],
    )

    await ensure_session_tables(db=db, drop=True)
    database = DatabaseSessionStore()
    got = await _race(database, page_first=True)
    check("database store, page finishes first: B kept, A spent", got == ["B"], got)
    got = await _race(database, page_first=False)
    check("database store, page finishes last: B kept, A spent", got == ["B"], got)

    sid = await database.create({"cart": "x"})
    flood = FlashChange(
        added=[
            {"id": f"m{i}", "level": 25, "text": f"m{i}"}
            for i in range(FLASH_MAX_PENDING + 5)
        ],
        spent=["m0"],
    )
    await database.update(sid, {"cart": "y", FLASH_KEY: []}, flood)
    data = await database.get(sid)
    texts = [m["text"] for m in data[FLASH_KEY]]
    check(
        "the database merge keeps the newest FLASH_MAX_PENDING, in order",
        len(texts) == FLASH_MAX_PENDING
        and texts[0] == "m5"
        and texts[-1] == f"m{FLASH_MAX_PENDING + 4}",
        texts[:2],
    )
    check(
        "every other key is the whole-session write's",
        data["cart"] == "y",
        data,
    )
    await database.update(sid, {"cart": "z"})
    data = await database.get(sid)
    check(
        "a write that did not touch the flash list keeps it",
        len(data[FLASH_KEY]) == FLASH_MAX_PENDING and data["cart"] == "z",
    )
    spend_all = FlashChange(added=[], spent=[m["id"] for m in data[FLASH_KEY]])
    await database.update(sid, {"cart": "z"}, spend_all)
    data = await database.get(sid)
    check("a list spent to empty leaves no key", FLASH_KEY not in data, data)


# ── 4. REST bulk items that are not objects ───────────────────────────────


class Wp3RowSerializer(ModelSerializer):
    class Meta:
        model = Wp3Row
        fields = ["id", "label", "owner"]


class Wp3RowViewSet(BulkModelViewSet):
    model = Wp3Row
    serializer_class = Wp3RowSerializer
    permission_classes = [AllowAny]
    field_permissions_model = "wp3_rows"


def _rest(method: str, body: object, user: User) -> Request:
    req = Request(method=method, path="/wp3/bulk", headers={})
    req._json = body
    req.user = user
    return req


async def test_rest_non_object_items(db: Database) -> None:
    print("\n=== REST: a bulk item that is not an object ===")
    await create_table_for_model(Wp3Row, db=db, drop=True)
    user = await PermissionChecker(db).create_user("wp3-rest", STRONG)
    kept = Wp3Row(label="kept")
    await kept.save()

    create = Wp3RowViewSet.as_view(actions={"post": "bulk_create"})
    resp = await create(_rest("POST", ["label", {"label": "made"}], user))
    body = json.loads(resp.body)
    check(
        "bulk create: a string item is a per-item error, the object is created",
        resp.status == 200
        and "a string" in body["errors"]["0"]["non_field_errors"][0]
        and [r["label"] for r in body["results"]] == ["made"],
        body,
    )

    patch = Wp3RowViewSet.as_view(actions={"patch": "bulk_update"})
    resp = await patch(
        _rest("PATCH", ["id", ["id"], {"id": kept.id, "label": "moved"}], user)
    )
    body = json.loads(resp.body)
    moved = await Wp3Row.objects.filter(id=kept.id).first()
    check(
        "bulk update: string and list items are per-item errors, not lookups",
        resp.status == 200
        and "a string" in body["errors"]["0"]["non_field_errors"][0]
        and "an array" in body["errors"]["1"]["non_field_errors"][0]
        and moved.label == "moved",
        body,
    )

    delete = Wp3RowViewSet.as_view(actions={"delete": "bulk_destroy"})
    resp = await delete(_rest("DELETE", [{"label": "x"}, [kept.id], kept.id], user))
    body = json.loads(resp.body)
    gone = await Wp3Row.objects.filter(id=kept.id).count()
    check(
        "bulk delete: an object without the key and a nested list are per-item "
        "errors; the plain id is deleted",
        resp.status == 200
        and "required" in body["errors"]["0"]["id"][0]
        and "an array" in body["errors"]["1"]["id"][0]
        and body["deleted"] == [kept.id]
        and gone == 0,
        body,
    )

    single = Wp3RowViewSet.as_view(actions={"post": "create"})
    try:
        resp = await single(_rest("POST", "label", user))
    except APIException as exc:
        resp = exception_to_response(exc)
    body = json.loads(resp.body)
    check(
        "a single create whose body is not an object is a 400 by name",
        resp.status == 400 and "Expected a JSON object" in body["detail"],
        body,
    )


# ── 5. The REST test double's missing row ─────────────────────────────────


class _Wp3PlainSerializer(Serializer):
    id: int = SerializerField(read_only=True)


class _Wp3MockViewSet(ModelViewSet):
    queryset = MockQuerySet([])
    serializer_class = _Wp3PlainSerializer
    permission_classes = [AllowAny]


async def test_mock_queryset_not_found() -> None:
    print("\n=== REST test double: a missing row is not-found ===")
    try:
        await MockQuerySet([]).get(id=1)
        raised = None
    except (Model.DoesNotExist, ValueError) as exc:
        raised = exc
    check(
        "a model-less double raises the model base's DoesNotExist",
        isinstance(raised, Model.DoesNotExist),
        repr(raised),
    )
    retrieve = _Wp3MockViewSet.as_view(actions={"get": "retrieve"})
    req = Request(method="GET", path="/wp3/1", headers={})
    req.user = None
    try:
        resp = await retrieve(req, id=1)
    except APIException as exc:
        resp = exception_to_response(exc)
    check("a retrieve of a missing row is the 404", resp.status == 404, resp.status)


# ── Runner ────────────────────────────────────────────────────────────────


async def run() -> bool:
    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    try:
        await ensure_rbac_tables(db=db)
        await test_create_user_validates(db)
        await test_race_unsafe_lookup(db)
        await test_flash_race(db)
        await test_rest_non_object_items(db)
        await test_mock_queryset_not_found()
    finally:
        await db.disconnect()
    return finish()


def main() -> bool:
    return asyncio.run(run())


if __name__ == "__main__":
    run_main(main)
