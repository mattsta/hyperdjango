"""The front in process: the service's routes on a ``HyperApp`` bound to this
test file's database, driven by the platform's ``TestClient``.

The app is assembled the way ``services/pyjobby/app.py`` assembles it -- the
browser web stack, ``SessionAuth.from_settings()``, the platform's account
routes, :func:`hyperdjango.jobs.front.install_front` -- so the routes, guards and CSRF
check a test meets are the ones the service serves. What differs is only what
a test must control: the process default database is the test's own, the
settings it judges by are the test's, and nothing starts (no lifespan: the
metric collectors are bound by the fixture, ttl 0).

A client is either anonymous or signed in, through ``POST /auth/login``, as a
fresh account holding one PyJobby role (or none). A signed-in client echoes
the CSRF cookie on every unsafe request, as the admin's own htmx buttons do;
:meth:`FrontHarness.forged_headers` is what a cross-site page sends: the
session cookie, never the token.

The live feed's socket is opened on the app's ASGI interface
(:meth:`FrontHarness.connect`): the platform's own WebSocket dispatch and
pre-upgrade guard, run on the test's loop, so the feed's registry, outbox
and counters are the test's to read. The native server's upgrade is the
e2e's (scripts/test_e2e_pyjobby.py).
"""

from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import dataclass, field

from hyperdjango import HyperApp
from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.auth.signin import mount_account_routes
from hyperdjango.conf import get_setting, scrape_authorization, scrape_token
from hyperdjango.database import Database
from hyperdjango.enums import StrEnum
from hyperdjango.jobs.access import (
    OPERATOR_ROLE,
    VIEWER_ROLE,
    AccessRoles,
    ensure_roles,
)
from hyperdjango.jobs.front import TEMPLATE_DIR, Front, FrontSettings, install_front
from hyperdjango.jobs.keys import front_key_auth
from hyperdjango.jobs.live_feed import LiveFeed
from hyperdjango.testing import TestClient, TestResponse
from hyperdjango.web_stack import WebProfile, use_web_stack

#: A password the default policy accepts; every test account shares it.
PASSWORD = "violet-harbour-lantern-47"
#: Signs the test process's session cookies (SessionAuth.from_settings reads it).
SECRET_KEY = "pyjobby-front-tests-3f9c2e7a51d84b06a9e1"

_UNSAFE = frozenset({"POST", "PUT", "PATCH", "DELETE"})


class Role(StrEnum):
    """What a test account may do: the roles of hyperdjango.jobs.access, or nothing."""

    VIEWER = VIEWER_ROLE
    OPERATOR = OPERATOR_ROLE
    NONE = ""


class FrontClient(TestClient):
    """The platform's TestClient, sending the CSRF token it was issued on
    every unsafe request -- what a page the front served does."""

    __test__ = False

    def scrape(self) -> TestResponse:
        """``GET /metrics`` as Prometheus makes it: presenting the platform's
        scrape token (``TELEMETRY_SCRAPE_TOKEN``), which the suite sets."""
        return self.get(
            "/metrics", headers={"authorization": scrape_authorization(scrape_token())}
        )

    def request(
        self,
        method: str,
        path: str,
        json=None,
        data: dict[str, str] | bytes | str | None = None,
        files: dict[str, tuple[str, bytes, str]] | None = None,
        headers: dict[str, str] | None = None,
        query_string: str = "",
    ) -> TestResponse:
        token = self.cookie(get_setting("CSRF_COOKIE_NAME"))
        if method in _UNSAFE and token is not None:
            headers = {get_setting("CSRF_HEADER_NAME"): token, **(headers or {})}
        return super().request(
            method,
            path,
            json=json,
            data=data,
            files=files,
            headers=headers,
            query_string=query_string,
        )


@dataclass
class RecordingOutbox:
    """A client's outbox that keeps what the feed queued for it, in order:
    the feed driven directly, with no socket between (``LiveFeed.connect``
    or a hand-built ``ClientConnection``)."""

    sent: list[dict] = field(default_factory=list)

    def put(self, event: dict) -> None:
        self.sent.append(event)


class SocketRefused(Exception):
    """The upgrade was refused before the handshake, with ``status``."""

    def __init__(self, status: int) -> None:
        Exception.__init__(self, f"upgrade refused: {status}")
        self.status = status


@dataclass
class FrontSocket:
    """A client WebSocket on the front's ASGI interface: the platform's own
    dispatch (the ``/ws`` route, its pre-upgrade guard, the platform
    ``WebSocket``) on the test's loop, with the transport two queues.

    Frames are JSON objects; :meth:`receive` answers None once the front has
    closed the socket (its close code in :attr:`close_code`).
    """

    to_app: asyncio.Queue[dict[str, str | int]]
    from_app: asyncio.Queue[dict[str, str | int | bytes]]
    task: asyncio.Task[None]
    close_code: int | None = None

    async def send_json(self, payload: object) -> None:
        await self.send_str(json.dumps(payload))

    async def send_str(self, text: str) -> None:
        await self.to_app.put({"type": "websocket.receive", "text": text})

    async def receive(self, timeout: float = 5.0) -> dict | None:
        """The next frame the front sent, or None once it closed."""
        if self.close_code is not None:
            return None
        message = await asyncio.wait_for(self.from_app.get(), timeout)
        if message["type"] == "websocket.close":
            self.close_code = int(message["code"])
            return None
        assert message["type"] == "websocket.send", message
        return json.loads(message["text"])

    @property
    def closed(self) -> bool:
        return self.close_code is not None or self.task.done()

    async def close(self) -> None:
        """Disconnect, and wait for the front's handler to finish."""
        if not self.task.done():
            await self.to_app.put({"type": "websocket.disconnect", "code": 1000})
            await asyncio.wait_for(self.task, 10)


def build_front(
    settings: FrontSettings, database: Database, feed: LiveFeed | None = None
) -> tuple[HyperApp, Front]:
    """The front, as app.py builds it, with ``settings`` (no database URL:
    the process default is the test's), its jobs database and live feed
    bound to ``database`` -- startup never runs, so nothing else binds
    them."""
    app = HyperApp(title="PyJobby", templates=TEMPLATE_DIR)
    auth = SessionAuth.from_settings()
    keys = front_key_auth()
    use_web_stack(app, WebProfile.BROWSER, session=auth, identities=(keys,))
    mount_account_routes(app, auth=auth, templates=True, allow_register=False)
    front = install_front(app, settings, auth=auth, keys=keys, feed=feed)
    front.bind(database)
    return app, front


@dataclass
class FrontHarness:
    """One test's front and the accounts it signs in as."""

    app: HyperApp
    feed: LiveFeed
    front: Front
    database: Database
    roles: AccessRoles
    settings: FrontSettings
    accounts: list[str] = field(default_factory=list)
    #: Each account's user id, by username (what revokes or ends it).
    account_ids: dict[str, int] = field(default_factory=dict)
    sockets: list[FrontSocket] = field(default_factory=list)

    @staticmethod
    def build(
        settings: FrontSettings,
        database: Database,
        roles: AccessRoles,
        feed: LiveFeed | None = None,
    ) -> FrontHarness:
        app, front = build_front(settings, database, feed)
        assert front.feed is not None
        return FrontHarness(
            app=app,
            feed=front.feed,
            front=front,
            database=database,
            roles=roles,
            settings=settings,
        )

    def with_settings(self, settings: FrontSettings) -> FrontHarness:
        """Another front on the same database, judging by ``settings`` (a
        deployment that declared another ceiling or liveness grace). Its
        sockets are this one's to close."""
        derived = FrontHarness.build(settings, self.database, self.roles)
        derived.sockets = self.sockets
        return derived

    def with_feed(self, feed: LiveFeed) -> FrontHarness:
        """Another front on the same database serving ``feed`` (one built
        with the limits a test means to exercise). Its sockets are this
        one's to close."""
        derived = FrontHarness.build(self.settings, self.database, self.roles, feed)
        derived.sockets = self.sockets
        return derived

    async def connect(
        self, client: FrontClient | None = None, path: str = "/ws"
    ) -> FrontSocket:
        """Open ``path`` as ``client``'s browser would (its session cookie in
        the handshake; none for None). A refused upgrade raises
        :class:`SocketRefused` with the status the guard chose."""
        if client is None:
            return await self.connect_with_cookie(None, path)
        name = get_setting("SESSION_COOKIE_NAME")
        value = client.cookie(name)
        assert value is not None, "the client is not signed in"
        return await self.connect_with_cookie(f"{name}={value}", path)

    async def connect_with_cookie(
        self, cookie: str | None, path: str = "/ws"
    ) -> FrontSocket:
        """Open ``path`` with exactly this ``Cookie`` header (None: none)."""
        return await self.connect_with_headers(
            {} if cookie is None else {"cookie": cookie}, path
        )

    async def connect_with_key(self, key: str, path: str = "/ws") -> FrontSocket:
        """Open ``path`` as a script does: no cookie, the API key in
        ``Authorization: Bearer``."""
        return await self.connect_with_headers({"authorization": f"Bearer {key}"}, path)

    async def connect_with_headers(
        self, extra: dict[str, str], path: str = "/ws", query_string: str = ""
    ) -> FrontSocket:
        """Open ``path`` (with ``query_string``) and these handshake headers
        beside ``Host``."""
        headers: list[tuple[bytes, bytes]] = [(b"host", b"testserver")]
        headers.extend((name.encode(), value.encode()) for name, value in extra.items())
        scope = {
            "type": "websocket",
            "path": path,
            "raw_path": path.encode(),
            "headers": headers,
            "query_string": query_string.encode(),
            "subprotocols": [],
            "client": ("127.0.0.1", 50000),
            "server": ("testserver", 80),
            # The denial-response extension: a refusal carries its real
            # HTTP status, as the native server writes it.
            "extensions": {"websocket.http.response": {}},
        }
        to_app: asyncio.Queue[dict[str, str | int]] = asyncio.Queue()
        from_app: asyncio.Queue[dict[str, str | int | bytes]] = asyncio.Queue()
        task = asyncio.create_task(self.app(scope, to_app.get, from_app.put))
        await to_app.put({"type": "websocket.connect"})
        first = await asyncio.wait_for(from_app.get(), 10)
        if first["type"] == "websocket.http.response.start":
            await asyncio.wait_for(task, 10)
            raise SocketRefused(int(first["status"]))
        if first["type"] == "websocket.close":
            await asyncio.wait_for(task, 10)
            raise SocketRefused(int(first["code"]))
        assert first["type"] == "websocket.accept", first
        socket = FrontSocket(to_app=to_app, from_app=from_app, task=task)
        self.sockets.append(socket)
        return socket

    async def close_sockets(self) -> None:
        """Disconnect every socket this front opened (the fixture's
        teardown)."""
        for socket in self.sockets:
            await socket.close()
        self.feed.unlisten()

    def anonymous(self) -> FrontClient:
        """A client nobody signed in on."""
        return FrontClient(self.app)

    async def account(self, role: Role) -> str:
        """A fresh account holding ``role``; its username."""
        username = f"u{uuid.uuid4().hex[:12]}"
        checker = PermissionChecker(self.database)
        user = await checker.create_user(username, PASSWORD)
        if role is not Role.NONE:
            await checker.grant_role(user.id, str(role))
        self.accounts.append(username)
        self.account_ids[username] = user.id
        return username

    def sign_in(self, username: str) -> FrontClient:
        """A client signed in as ``username`` through the account route."""
        client = FrontClient(self.app)
        page = client.get("/auth/login")
        assert page.status == 200, page.text()
        response = client.post(
            "/auth/login", json={"username": username, "password": PASSWORD}
        )
        assert response.status == 200, response.text()
        return client

    async def client(self, role: Role = Role.OPERATOR) -> FrontClient:
        """A client signed in as a fresh account holding ``role``."""
        return self.sign_in(await self.account(role))

    async def mint_key(
        self, role: Role = Role.OPERATOR, scopes: tuple[str, ...] = ()
    ) -> MintedKey:
        """A key minted the way an operator mints one: signed in as a fresh
        account holding ``role``, ``POST /api/keys``. ``scopes`` empty is
        every permission the account holds."""
        owner = await self.client(role)
        response = owner.post(
            "/api/keys", json={"name": "script", "scopes": list(scopes)}
        )
        assert response.status == 201, response.text()
        minted = response.json()
        return MintedKey(key=minted["key"], id=minted["id"], owner=owner)

    def script(self, key: str, header: str = "authorization") -> TestClient:
        """A client that is a script: no cookie jar it was ever signed in
        through, never a CSRF header, the key on every request
        (``Authorization: Bearer``, or ``X-API-Key``)."""
        client = TestClient(self.app)
        if header == "authorization":
            return client.set_auth(key)
        return client.set_api_key(key, header)

    def forged_headers(self, signed_in: FrontClient) -> dict[str, str]:
        """What a cross-site page in the signed-in browser sends: every
        cookie the browser holds for the front rides along (the browser
        attaches them), and no CSRF header (the page cannot read the token).
        Sent through a plain TestClient, whose jar is empty, so this cookie
        header is the one the request carries."""
        cookies = [
            f"{name}={value}"
            for name in (
                get_setting("SESSION_COOKIE_NAME"),
                get_setting("CSRF_COOKIE_NAME"),
            )
            if (value := signed_in.cookie(name)) is not None
        ]
        return {"cookie": "; ".join(cookies)}


@dataclass(frozen=True, slots=True)
class MintedKey:
    """A key as its mint returned it, and the signed-in client that minted
    it (what revokes it: ``DELETE /api/keys/{id}``)."""

    key: str
    id: str
    owner: FrontClient


async def provision_access(database: Database) -> AccessRoles:
    """PyJobby's roles in this file's schema (idempotent). The account and
    RBAC tables are the schema install's (conftest), as they are hyper
    setup's for the service."""
    return await ensure_roles(PermissionChecker(database))


__all__ = [
    "PASSWORD",
    "SECRET_KEY",
    "FrontClient",
    "FrontHarness",
    "FrontSocket",
    "MintedKey",
    "RecordingOutbox",
    "Role",
    "SocketRefused",
    "build_front",
    "provision_access",
]
