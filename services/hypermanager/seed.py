"""
HyperManager seed — demo bootstrap.

Creates identities + prefix grants and a few sample change records.
Tokens are written 0600 to ``services/hypermanager/.demo/tokens.json``
(override: ``HYPERMANAGER_DEMO_DIR``) — the demo stand-in for your
deployment pipeline's credential distribution. Every token in the file
verifies against this database: a rerun keeps a valid file untouched and
re-mints (and logs) any token that no longer verifies.
"""

from pathlib import Path

from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import ensure_rbac_tables
from hyperdjango.logging import logger

from .config import load_hypermanager_config
from .models import ChangeEvent, ManagerIdentity, TopicGrant

IDENTITIES = frozendict(
    {
        # name: (scopes, [(prefix, publish, subscribe), ...])
        # Scopes are coarse capabilities: "feed" is required for the whole
        # change-notification API (publish, replay, position, live feed); "admin" for
        # provisioning. Prefix grants authorize which subjects on top of the scope.
        "operator:admin": ("admin,feed", [("", False, False)]),
        "producer:hypersecret": ("feed", [("secrets/", True, False)]),
        "producer:hyperpager": ("feed", [("pager/", True, False)]),
        "service:pager-automation": ("feed", [("pager/", False, True)]),
        "service:platform-api": ("feed", [("secrets/prod/", False, True)]),
        "service:staging-worker": ("feed", [("secrets/staging/", False, True)]),
    }
)

SAMPLE_EVENTS = [
    ("producer:hypersecret", "secrets/prod/api/stripe_key", "created", {"version": 1}),
    (
        "producer:hypersecret",
        "secrets/staging/api/db_password",
        "created",
        {"version": 1},
    ),
]


async def run(db=None):
    """Seed HyperManager. Idempotent and resumable: identities, grants and
    sample events are each get-or-create, and the tokens file is checked
    against this database on every run (see the module docstring)."""
    demo_dir = Path(load_hypermanager_config().demo_dir)
    demo_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    logger.info("  Seeding HyperManager (demo state → {d})...", d=demo_dir)

    tokens_path = demo_dir / "tokens.json"
    identities = await ManagerIdentity.seed_identities(
        {name: scopes for name, (scopes, _grants) in IDENTITIES.items()},
        tokens_path,
    )
    granted = 0
    for name, (_scopes, grants) in IDENTITIES.items():
        identity = identities[name]
        for prefix, can_publish, can_subscribe in grants:
            if not prefix:
                continue
            if await TopicGrant.objects.filter(
                identity_id=identity.id, prefix=prefix
            ).exists():
                continue
            await TopicGrant(
                identity_id=identity.id,
                prefix=prefix,
                can_publish=can_publish,
                can_subscribe=can_subscribe,
                granted_by="seed",
            ).save()
            granted += 1
    logger.info(
        "    {n} identities ({g} grants created), tokens → {p}",
        n=len(identities),
        g=granted,
        p=tokens_path,
    )

    created = 0
    for producer, subject, kind, metadata in SAMPLE_EVENTS:
        if await ChangeEvent.objects.filter(
            producer=producer, subject=subject, kind=kind
        ).exists():
            continue
        await ChangeEvent(
            producer=producer, subject=subject, kind=kind, metadata=metadata
        ).save()
        created += 1
    logger.info("    {n} sample events created", n=created)

    await ensure_rbac_tables(db=db)
    checker = PermissionChecker(db)
    await checker.ensure_admin_user()
    logger.info("    hyper_users: admin ensured for HyperAdmin panel")

    logger.success(
        "  HyperManager seeded: {i} identities, {e} events",
        i=len(IDENTITIES),
        e=len(SAMPLE_EVENTS),
    )
