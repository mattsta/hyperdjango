"""The federation e2e files' routers: marketplaces on their own databases, peered.

Each :class:`Router` is one marketplace on the native server with its own
database (the file declares ``# hyper-test-databases: router_b, router_c``;
router A is the file's own), its own ``IRX_HOST``, its own signing key and so
its own ``/.well-known/irx``, seeded by ``hyper setup`` with its deployments
pointed at one fake provider (``scripts/_fake_provider.py``). This process
acts AS a router through :func:`acting` (its ``IRX_HOST`` and its database
the platform's for the block) to call the federation verbs directly.

:func:`peer` makes one router import another the way two operators would:
each keeps ONE fresh organization for the other (the other's traffic
here, and — at a consumer — the peer provider's organization; its owner a
buyer, so its keys may accept requests) and one peer row for it, made the
first time either direction needs them; the origin mints the consumer a key
of the organization it keeps for it, and the consumer imports with it.
"""

import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import timedelta

from e2e_helper import (
    AppRunner,
    HyperSetupError,
    hyper_setup,
    service_app,
    service_seed,
)

from hyperdjango.auth import seed_password
from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import User
from hyperdjango.database import Database, set_db
from hyperdjango.jws import generate_key
from hyperdjango.orgs import Organization
from hyperdjango.testkit import override_setting
from services.marketplace.app import BUYER_ROLE, orgs
from services.marketplace.federation.identity import (
    ALLOW_HTTP,
    ALLOWED_PRIVATE_NETWORKS,
    HOST,
    PURPOSE,
)
from services.marketplace.federation.peers import (
    activate_peer,
    enable_import,
    propose_peer,
)
from services.marketplace.models import PeerRouter, PeerTier
from services.marketplace.spot import POLICY_MIN_INTERVAL

APP = service_app("marketplace")
SEED = service_seed("marketplace")
FAKE_APP = "scripts._fake_provider:app"
DAY = timedelta(days=1)


@dataclass(slots=True)
class Router:
    """One marketplace router of the topology."""

    name: str
    port: int
    db_url: str
    upstream_port: int
    db: Database | None = None
    runner: AppRunner | None = None
    peers: dict[str, PeerRouter] = field(default_factory=dict)
    orgs: dict[str, tuple[Organization, User]] = field(default_factory=dict)
    keys_minted: int = 0
    extra_env: dict[str, str] = field(default_factory=dict)

    @property
    def host(self) -> str:
        return f"127.0.0.1:{self.port}"

    @property
    def router_id(self) -> str:
        return f"irx:{self.host}"

    @property
    def url(self) -> str:
        return f"http://{self.host}"

    def env(self) -> dict[str, str]:
        return {
            "HYPER_DATABASE_URL": self.db_url,
            "HYPER_MARKETPLACE_SEED_BASE_URL": (
                f"http://127.0.0.1:{self.upstream_port}/{{provider}}/{{region}}"
            ),
            "HYPER_MARKETPLACE_GATEWAY_ALLOW_HTTP": "1",
            "HYPER_MARKETPLACE_GATEWAY_ALLOWED_PRIVATE_NETWORKS": "127.0.0.1/32",
            "HYPER_IRX_HOST": self.host,
            "HYPER_IRX_SCHEME": "http",
            "HYPER_IRX_ALLOW_HTTP": "1",
            "HYPER_IRX_ALLOWED_PRIVATE_NETWORKS": "127.0.0.1/32",
            # The test drives every export, import and pull itself, step by
            # step, and asserts what each step leaves; the routers' own
            # scheduled passes and wake-driven pulls would move that state at
            # moments the test does not choose.
            "HYPER_MARKETPLACE_IRX_JOBS": "0",
            # A peer's quote is answered by a server on this same host, under
            # whatever else the suite runs: the production bound (2 s) would
            # let the host's load decide whether a call is served.
            "HYPER_IRX_QUOTE_TIMEOUT_MS": "30000",
            **self.extra_env,
        }

    def seed(self) -> str:
        """``hyper setup --drop --seed`` into this router's database; ``""``
        or why it failed."""
        try:
            hyper_setup(APP, seed=SEED, drop=True, env={**os.environ, **self.env()})
        except HyperSetupError as exc:
            return str(exc)[:500]
        return ""

    def serve(self) -> AppRunner:
        self.runner = AppRunner(
            APP, port=self.port, readiness_path="/health", env=self.env()
        )
        return self.runner

    @property
    def database(self) -> Database:
        if self.db is None:
            raise RuntimeError(f"router {self.name} is not connected")
        return self.db


@contextmanager
def acting(router: Router) -> Iterator[Database]:
    """This process as ``router`` for the block: its ``IRX_HOST``, and its
    database the platform's (the verbs that read ``get_db()``)."""
    set_db(router.database)
    with (
        override_setting(HOST, router.host),
        override_setting(ALLOW_HTTP, True),
        override_setting(ALLOWED_PRIVATE_NETWORKS, ["127.0.0.0/8"]),
        # One process acting as several routers shares one in-process
        # limiter, and spot-policy changes are throttled by offer id — which
        # names a different offer in each router's database. Each router is
        # its own process in production; here the throttle is off (the
        # setting's own test value).
        override_setting(POLICY_MIN_INTERVAL, 0),
    ):
        yield router.database


async def connect(router: Router) -> None:
    router.db = Database(router.db_url, max_size=6)
    await router.db.connect()
    with acting(router) as db:
        now = await db.query_val("SELECT clock_timestamp()")
        await generate_key(
            PURPOSE,
            f"{router.name}1",
            not_before=now - DAY,
            expires=now + 30 * DAY,
            db=db,
        )


async def disconnect(router: Router) -> None:
    if router.db is not None:
        await router.db.disconnect()


async def _org_for(router: Router, remote: Router) -> tuple[Organization, User]:
    """The organization ``router`` keeps for ``remote`` (made once, its
    owner a buyer): the remote's traffic here, and — when ``router``
    imports from it — the peer provider's organization."""
    held = router.orgs.get(remote.name)
    if held is not None:
        return held
    slug = f"peer-{remote.name}-at-{router.name}"
    with acting(router) as db:
        checker = PermissionChecker(db)
        owner = await checker.create_user(
            slug, seed_password(slug), email=f"{slug}@irx.example"
        )
        await checker.grant_user_perm(owner.id, "create", "organization")
        org = await orgs.create_org(owner, slug, slug)
        await orgs.set_roles(owner, org, owner, ("owner", BUYER_ROLE))
    router.orgs[remote.name] = (org, owner)
    return org, owner


async def _row(router: Router, remote: Router, tier: PeerTier) -> PeerRouter:
    """``router``'s peer row for ``remote``, proposed and activated once."""
    held = router.peers.get(remote.name)
    if held is not None:
        return held
    org, _owner = await _org_for(router, remote)
    with acting(router) as db:
        row = await propose_peer(
            remote.url, tier, org.id, f"peers {remote.name}", by=None, db=db
        )
        await activate_peer(row.id, "agreed", agreement_ref="IRX-E2E", by=None, db=db)
    router.peers[remote.name] = row
    return row


async def key_at(router: Router, remote: Router) -> str:
    """A key of the organization ``router`` keeps for ``remote`` — what
    ``remote`` presents at ``router``."""
    org, owner = await _org_for(router, remote)
    router.keys_minted += 1
    with acting(router):
        _key, raw = await orgs.create_api_key(
            owner, org, name=f"irx-{remote.name}-{router.keys_minted}"
        )
    return raw


async def peer(
    consumer: Router,
    origin: Router,
    *,
    markup_bps: int = 0,
    tier: PeerTier = PeerTier.BILATERAL,
) -> PeerRouter:
    """``consumer`` imports from ``origin`` (module docstring); the
    consumer's row for the origin."""
    await _row(origin, consumer, tier)
    key = await key_at(origin, consumer)
    row = await _row(consumer, origin, tier)
    with acting(consumer) as db:
        row = await enable_import(row.id, markup_bps, key, "import", by=None, db=db)
    consumer.peers[origin.name] = row
    return row
