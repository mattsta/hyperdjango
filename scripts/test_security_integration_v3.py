"""Integration tests for this round's security + correctness hardening.

Each fix below has a dedicated unit file. This file is the cross-cutting
contract: every guarantee exercised through its public API, in one place, so a
later refactor that quietly drops one is caught here even if the owning suite
was not run.

Covers:

  - CacheMiddleware never stores the body of a response that issues a cookie
  - RFC 9111 qualified directives (``private ="Set-Cookie"``) bypass the cache
  - every registered full-match validator rejects a trailing newline
  - URLField / EmailField reject NUL, CR and LF
  - EmailMessage refuses Bcc / To / From passed through headers=
  - feed and sitemap output still parses after a control character
  - composite rate-limit keys are injective across component boundaries
  - Field(ge=0, le=100) rejects ±10**30 through both validation engines
  - validate_emails_batch scores an un-encodable str invalid, not fatal
  - Field(multiple_of=0) is refused at class creation
  - filter(x__in=<exhausted iterable>) compiles to FALSE
  - filter(pk=...) compiles to the model's real primary-key column
  - a WebSocket upgrade is refused with 405 / 404 BEFORE any 101
  - "Save as new" without can_add is 403 and inserts nothing

The admin leg needs a database, so the whole file runs in the db_isolated lane.
"""

# hyper-test: db_isolated

from __future__ import annotations

import asyncio
import base64
import os
import socket
import sys
import unittest
from dataclasses import dataclass, field
from typing import Annotated
from xml.etree import ElementTree

from _test_meta import make_model
from e2e_helper import TEST_PORTS
from test_cache_security import _run_twice
from test_http_input_fuzz import FULL_MATCH_VALIDATORS
from test_security_integration_v2 import _HarnessResult

from hyperdjango.admin import HyperAdmin
from hyperdjango.app import HyperApp
from hyperdjango.audit import ActivityEvent
from hyperdjango.auth.user import User
from hyperdjango.cache import LocMemCache
from hyperdjango.cache_adapters import CacheMiddleware
from hyperdjango.cachecontrol import split_directive_names
from hyperdjango.database import Database, set_db
from hyperdjango.fields import EmailField, URLField
from hyperdjango.mail import EmailMessage, clear_outbox, configure_mail, get_outbox
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field as ModelField
from hyperdjango.models import Model, create_table_for_model
from hyperdjango.query import QuerySet
from hyperdjango.ratelimit import composite_key
from hyperdjango.request import Request
from hyperdjango.sitemaps import Sitemap, _render_sitemap_xml
from hyperdjango.syndication import Feed, _render_atom, _render_rss
from hyperdjango.testkit import AppRunner, finish, isolated_database_url, run_main
from hyperdjango.validation.core.batch import (
    validate_emails_batch,
    validate_model_batch,
)
from hyperdjango.validation.core.fields import Field
from hyperdjango.validation.core.model import BaseModel

DB_URL = isolated_database_url()
WS_HOST = "127.0.0.1"
WS_PORT = TEST_PORTS["security_integration_v3_ws"]

# Characters XML 1.0 has no representation for at all: one of these in a value
# does not corrupt its own element, it makes the whole document unparseable.
XML_ILLEGAL = ["\x00", "\x01", "\x0b", "\x1b", "\x1f"]


class CacheCookieTest(unittest.TestCase):
    """A response that issues a cookie is per-client, so its body is never stored."""

    def test_structured_cookie_blocks_caching(self) -> None:
        mw = CacheMiddleware(LocMemCache(), ttl=60)
        calls, _r1, r2 = asyncio.run(
            _run_twice(mw, {}, {"content-type": "text/html"}, ["sid=abc; Path=/"])
        )
        self.assertEqual(calls, 2)
        self.assertNotEqual(r2.headers.get("X-Cache"), "HIT")

    def test_raw_set_cookie_header_blocks_caching(self) -> None:
        mw = CacheMiddleware(LocMemCache(), ttl=60)
        calls, _r1, _r2 = asyncio.run(
            _run_twice(
                mw, {}, {"content-type": "text/html", "Set-Cookie": "csrftoken=t"}
            )
        )
        self.assertEqual(calls, 2)

    def test_cookieless_response_still_cached(self) -> None:
        """The guard must not be so broad that nothing caches any more."""
        mw = CacheMiddleware(LocMemCache(), ttl=60)
        calls, _r1, r2 = asyncio.run(_run_twice(mw, {}, {"content-type": "text/html"}))
        self.assertEqual(calls, 1)
        self.assertEqual(r2.headers.get("X-Cache"), "HIT")


class QualifiedCacheControlTest(unittest.TestCase):
    """A directive may carry an argument, with whitespace before the ``=``."""

    QUALIFIED = [
        'private="Set-Cookie"',
        'private ="Set-Cookie"',
        'no-cache = "x"',
        'no-store ="x"',
        'PRIVATE ="x"',
        'max-age=60, private ="Set-Cookie"',
    ]

    def test_qualified_directives_bypass_the_cache(self) -> None:
        for spelling in self.QUALIFIED:
            mw = CacheMiddleware(LocMemCache(), ttl=60)
            calls, _r1, _r2 = asyncio.run(
                _run_twice(
                    mw, {}, {"content-type": "text/html", "Cache-Control": spelling}
                )
            )
            self.assertEqual(calls, 2, spelling)

    def test_directive_names_split_before_normalizing(self) -> None:
        names = split_directive_names('max-age=60, private ="Set-Cookie"')
        self.assertIn("private", names)
        self.assertIn("max-age", names)
        # An '=' inside the argument must not produce a second name.
        self.assertEqual(split_directive_names('private="a=b"'), {"private"})


class FullMatchValidatorTest(unittest.TestCase):
    """`$` matches before a trailing newline; a full-match validator must not."""

    def test_registry_is_populated(self) -> None:
        # A floor, so a validator cannot quietly leave the sweep. It went from
        # 11 to 10 when the two byte-identical email regexes were merged into
        # one authority: the rule is still swept, under its new home, and the
        # entry that went was a duplicate of the one that stayed.
        self.assertGreaterEqual(len(FULL_MATCH_VALIDATORS), 10)

    def test_every_validator_rejects_a_trailing_newline(self) -> None:
        for name, pattern, good in FULL_MATCH_VALIDATORS:
            self.assertTrue(pattern.match(good), name)
            self.assertIsNone(pattern.match(good + "\n"), name)
            self.assertIsNone(pattern.match(good + "\r\n"), name)


class FieldControlCharTest(unittest.TestCase):
    """URL and email values are single-line text that lands in headers and HTML."""

    CONTROLS = ["\x00", "\r", "\n", "\r\n"]

    def test_urlfield_rejects_controls(self) -> None:
        url = URLField()
        self.assertEqual(url.validate("https://example.com/a"), "https://example.com/a")
        for char in self.CONTROLS:
            with self.assertRaises(ValueError, msg=repr(char)):
                url.validate(f"https://example.com/a{char}")
            with self.assertRaises(ValueError, msg=repr(char)):
                url.validate(f"https://exam{char}ple.com/a")

    def test_emailfield_rejects_controls(self) -> None:
        email = EmailField()
        self.assertEqual(email.validate("a@b.co"), "a@b.co")
        for char in self.CONTROLS:
            with self.assertRaises(ValueError, msg=repr(char)):
                email.validate(f"a@b.co{char}")


class MailHeaderTest(unittest.TestCase):
    """headers= appends, so a reserved name would add a SECOND header, not replace."""

    def _send_error(self, headers: dict[str, str]) -> str:
        configure_mail(backend="memory")
        clear_outbox()
        try:
            asyncio.run(
                EmailMessage(
                    subject="Hi",
                    body="x",
                    recipients=["a@example.com"],
                    bcc=["blind@example.com"],
                    headers=headers,
                ).send()
            )
        except ValueError as exc:
            return str(exc)
        return ""

    def test_bcc_header_rejected(self) -> None:
        for spelling in ("Bcc", "bcc", "BCC", " Bcc "):
            message = self._send_error({spelling: "spy@example.com"})
            self.assertIn("bcc=", message, spelling)
            self.assertEqual(get_outbox(), [])

    def test_owned_headers_rejected(self) -> None:
        for spelling, argument in (("From", "from_email"), ("TO", "recipients")):
            message = self._send_error({spelling: "x@example.com"})
            self.assertIn(argument, message, spelling)
            self.assertEqual(get_outbox(), [])

    def test_custom_header_still_accepted(self) -> None:
        self.assertEqual(self._send_error({"X-Campaign-Id": "spring"}), "")
        self.assertEqual(len(get_outbox()), 1)


@dataclass
class _PoisonFeed(Feed):
    """Every value this feed emits carries the same illegal control character."""

    language: str = "en"
    feed_type: str = "rss"
    poison: str = ""

    def title(self) -> str:
        return f"Feed{self.poison}"

    def link(self) -> str:
        return "https://example.com/"

    def description(self) -> str:
        return f"Description{self.poison}"

    def items(self) -> list[str]:
        return [f"Item{self.poison}"]

    def item_title(self, item: object) -> str:
        assert isinstance(item, str)
        return item

    def item_link(self, item: object) -> str:
        return "https://example.com/i"

    def item_description(self, item: object) -> str:
        assert isinstance(item, str)
        return item


class _PoisonSitemap(Sitemap):
    changefreq = "daily"
    priority = 0.8
    poison = ""

    def items(self) -> list[str]:
        return [f"/articles/one{self.poison}"]

    def location(self, item: object) -> str:
        assert isinstance(item, str)
        return item


class XmlOutputTest(unittest.TestCase):
    """One illegal byte in one value must not take the whole document offline."""

    def test_feed_parses_with_control_chars(self) -> None:
        request = Request(method="GET", path="/feed/", headers={})
        for char in XML_ILLEGAL:
            feed = _PoisonFeed(poison=char)
            for render in (_render_rss, _render_atom):
                body = render(feed, request).decode("utf-8")
                self.assertNotIn(char, body)
                ElementTree.fromstring(body)  # raises ParseError on failure

    def test_sitemap_parses_with_control_chars(self) -> None:
        for char in XML_ILLEGAL:
            sitemap = _PoisonSitemap()
            sitemap.poison = char
            body = _render_sitemap_xml(sitemap, 1, f"example.com{char}").decode("utf-8")
            self.assertNotIn(char, body)
            root = ElementTree.fromstring(body)
            ns = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
            self.assertEqual(
                [u.findtext(f"{ns}loc") for u in root.findall(f"{ns}url")],
                ["https://example.com/articles/one"],
            )


@dataclass
class _KeyRequest:
    left: str
    right: str


class RateLimitKeyTest(unittest.TestCase):
    """Every component holds user-controlled text, so the join must be injective."""

    def test_component_boundary_cannot_be_forged(self) -> None:
        key = composite_key(lambda r: r.left, lambda r: r.right)
        a = key(_KeyRequest(left="x|y", right="z"))
        b = key(_KeyRequest(left="x", right="y|z"))
        self.assertNotEqual(a, b)
        # A bare separator join collapses exactly this pair, which is the defect.
        self.assertEqual("|".join(["x|y", "z"]), "|".join(["x", "y|z"]))

    def test_key_is_deterministic_and_distinct(self) -> None:
        key = composite_key(lambda r: r.left, lambda r: r.right)
        req = _KeyRequest(left="tenant-a", right="user-1")
        self.assertEqual(key(req), key(req))
        self.assertNotEqual(key(req), key(_KeyRequest(left="tenant-a", right="user-2")))


class _Ranged(BaseModel):
    n: Annotated[int, Field(ge=0, le=100)]


class IntBoundsTest(unittest.TestCase):
    """A bounded field stays bounded when the value overflows the 64-bit window."""

    HUGE = 10**30

    def _accepts(self, **kwargs: int) -> bool:
        try:
            _Ranged(**kwargs)
        except Exception:
            return False
        return True

    def test_model_engine_rejects_both_directions(self) -> None:
        self.assertTrue(self._accepts(n=50))
        self.assertFalse(self._accepts(n=self.HUGE))
        self.assertFalse(self._accepts(n=-self.HUGE))

    def test_batch_engine_agrees(self) -> None:
        results = validate_model_batch(
            [{"n": 50}, {"n": self.HUGE}, {"n": -self.HUGE}], _Ranged
        )
        self.assertIsNone(results[0])
        self.assertIsNotNone(results[1])
        self.assertIsNotNone(results[2])

    def test_rejection_leaves_no_pending_exception(self) -> None:
        self.assertFalse(self._accepts(n=self.HUGE))
        self.assertTrue(self._accepts(n=7))


class EmailBatchTest(unittest.TestCase):
    def test_unencodable_str_is_invalid_not_fatal(self) -> None:
        result = validate_emails_batch(["\ud800", "a@b.com"])
        self.assertEqual(result.results, [False, True])
        # A pending exception would surface here as SystemError.
        self.assertEqual(validate_emails_batch(["a@b.com"]).results, [True])

    def test_embedded_newline_is_not_an_address(self) -> None:
        self.assertEqual(
            validate_emails_batch(["a@b.co\n", "a\n@b.co", "a@b.co"]).results,
            [False, False, True],
        )


class FieldConstraintTest(unittest.TestCase):
    """An impossible constraint is refused where it is written, not at use."""

    def test_zero_divisor_refused(self) -> None:
        for divisor in (0, 0.0):
            with self.assertRaises(ValueError, msg=repr(divisor)):
                Field(multiple_of=divisor)

    def test_inverted_lengths_refused(self) -> None:
        with self.assertRaises(ValueError):
            Field(min_length=5, max_length=2)

    def test_negative_length_refused(self) -> None:
        with self.assertRaises(ValueError):
            Field(min_length=-1)

    def test_workable_constraints_still_build(self) -> None:
        Field(multiple_of=3)
        Field(min_length=2, max_length=5)


class QueryCompileTest(unittest.TestCase):
    """to_sql() compiles without a database, so the SQL contract is testable here."""

    def test_exhausted_in_iterable_compiles_to_false(self) -> None:
        model = make_model("users", ["id", "name"])
        compiled = QuerySet(model).filter(name__in=iter([])).to_sql()
        self.assertIn("FALSE", compiled.sql)
        self.assertEqual(compiled.params, [])

    def test_in_iterable_is_materialized_once(self) -> None:
        model = make_model("users", ["id", "name"])
        from_iter = QuerySet(model).filter(name__in=iter(["a", "b"])).to_sql()
        from_list = QuerySet(model).filter(name__in=["a", "b"]).to_sql()
        self.assertEqual(from_iter.sql, from_list.sql)
        self.assertEqual(from_iter.params, from_list.params)

    def test_pk_alias_addresses_the_real_column(self) -> None:
        model = make_model("users", ["id", "name"])
        compiled = QuerySet(model).filter(pk=1).to_sql()
        self.assertIn('"id" = $1', compiled.sql)
        self.assertNotIn(" pk ", compiled.sql)
        self.assertEqual(compiled.params, [1])

    def test_pk_alias_follows_a_renamed_primary_key(self) -> None:
        model = make_model("things", ["uid", "name"], pk="uid", auto_pk=False)
        compiled = QuerySet(model).filter(pk="x").to_sql()
        self.assertIn('"uid" = $1', compiled.sql)


class SaveAsDocV3(TimestampMixin, Model):
    class Meta:
        table = "secint_v3_saveas_docs"

    id: int = ModelField(primary_key=True, auto=True)
    title: str = ModelField(max_length=200)


@dataclass
class _AdminPost:
    """Minimal authenticated admin POST for the save-as branch of the edit view."""

    admin: HyperAdmin
    form_data: dict[str, list[str]]
    permissions: set[str]
    method: str = "POST"
    path: str = "/admin/saveasdocv3/"
    GET: dict[str, str] = field(default_factory=dict)
    headers: dict[str, str] = field(default_factory=dict)
    cookies: dict[str, str] = field(default_factory=dict)
    body: bytes = b""
    path_params: dict[str, str] = field(default_factory=lambda: {"id": "1"})

    def __post_init__(self) -> None:
        self._admin_user = {
            "id": 1,
            "user_id": 1,
            "username": "tester",
            "is_staff": True,
            "is_superuser": False,
            "_permissions": self.permissions,
        }
        # `_form` is the name the admin's CSRF check reads the parsed body from.
        self._form = dict(self.form_data)
        self._form["_csrf_token"] = [self.admin._generate_csrf_token(self)]

    async def form(self) -> dict[str, list[str]]:
        return self._form


class AdminSaveAsTest(unittest.TestCase):
    """ "Save as new" INSERTs a row, so it is an add operation wearing an edit URL."""

    def test_change_only_user_cannot_duplicate_a_row(self) -> None:
        asyncio.run(self._run())

    async def _run(self) -> None:
        db = Database(DB_URL)
        await db.connect()
        set_db(db)
        try:
            await create_table_for_model(SaveAsDocV3, db=db, drop=True)
            await create_table_for_model(User, db=db)
            await create_table_for_model(ActivityEvent, db=db)
            await SaveAsDocV3(title="original").save()

            admin = HyperAdmin(
                HyperApp(title="secint-v3"), prefix="/admin", require_auth=True
            )
            config = admin.register(SaveAsDocV3, save_as=True)
            handler = admin._make_edit_handler(config)
            table = SaveAsDocV3._meta.table

            change_only = {f"change_{config.slug}", f"view_{config.slug}"}
            before = await db.query_val(f"SELECT COUNT(*) FROM {table}")

            denied = await handler(
                _AdminPost(admin, {"title": ["copy"], "_save_as": ["1"]}, change_only)
            )
            self.assertEqual(denied.status, 403)
            self.assertEqual(
                await db.query_val(f"SELECT COUNT(*) FROM {table}"), before
            )

            allowed = await handler(
                _AdminPost(
                    admin,
                    {"title": ["copy"], "_save_as": ["1"]},
                    change_only | {f"add_{config.slug}"},
                )
            )
            self.assertEqual(allowed.status, 302)
            self.assertEqual(
                await db.query_val(f"SELECT COUNT(*) FROM {table}"), before + 1
            )
        finally:
            await db.execute("DROP TABLE IF EXISTS secint_v3_saveas_docs CASCADE")
            await db.disconnect()


def _raw_upgrade(request_line: str) -> bytes:
    """Send one handshake attempt and return the server's raw first response."""
    key = base64.b64encode(os.urandom(16)).decode()
    sock = socket.create_connection((WS_HOST, WS_PORT), timeout=5)
    sock.settimeout(5)
    try:
        sock.sendall(
            (
                f"{request_line}\r\nHost: {WS_HOST}\r\nUpgrade: websocket\r\n"
                f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                f"Sec-WebSocket-Version: 13\r\nContent-Length: 0\r\n\r\n"
            ).encode()
        )
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = sock.recv(4096)
            if not chunk:
                break
            data += chunk
        return data
    finally:
        sock.close()


class WebSocketUpgradeGateTest(unittest.TestCase):
    """The upgrade is decided while it is still an HTTP request — before any 101."""

    runner: AppRunner | None = None

    @classmethod
    def setUpClass(cls) -> None:
        cls.runner = AppRunner(
            "scripts._ws_gate_fixture:app",
            host=WS_HOST,
            port=WS_PORT,
            readiness_path="/health",
        )
        cls.runner.start()

    @classmethod
    def tearDownClass(cls) -> None:
        if cls.runner is not None:
            cls.runner.stop()

    def test_post_upgrade_is_405_with_no_handshake(self) -> None:
        response = _raw_upgrade("POST /ws/echo HTTP/1.1")
        self.assertIn(b"405", response.split(b"\r\n", 1)[0])
        self.assertNotIn(b"101", response)

    def test_unregistered_path_is_404_with_no_handshake(self) -> None:
        response = _raw_upgrade("GET /ws/nope HTTP/1.1")
        self.assertIn(b"404", response.split(b"\r\n", 1)[0])
        self.assertNotIn(b"101", response)

    def test_registered_path_still_upgrades(self) -> None:
        """The gate refuses the wrong requests without refusing the right one."""
        response = _raw_upgrade("GET /ws/echo HTTP/1.1")
        self.assertIn(b"101", response.split(b"\r\n", 1)[0])


def main() -> bool:
    suite = unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])
    suite.run(_HarnessResult())
    return finish()


if __name__ == "__main__":
    run_main(main)
