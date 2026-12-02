"""Seed data for HyperAI — two organizations, three people, two plans.

Every membership, role grant, plan binding and meter account is written through
:class:`~hyperdjango.orgs.OrgService`, the single organization write authority,
so the seeded state is exactly the state the running product produces.

What it builds:

``demo-labs`` (``pro``)
    ``demo`` owns it and ``teammate`` is a member. They share one token
    allowance and one bill, which is what the member breakdown on the account
    page and the shared quota exist to show.

``solo`` (``trial``)
    ``admin``'s own organization, on the plan that grants no ``api_keys``
    entitlement and a thousand tokens a month — the state a fresh sign-up is
    in, and the one the quota refuses from.

The demo organization key is shown once, like every key: the seed writes its
plaintext 0600 to ``tokens.json`` (under ``"Demo Key"``) in
``services/hyperai/.demo/`` (override: ``HYPERAI_DEMO_DIR``) — the demo
stand-in for a deployment's credential distribution — and never logs it.

Idempotent: a second run finds ``demo`` and stops, after checking the key on
file still verifies against this database (a key that does not is rotated and
the file rewritten).

Usage:
    uv run hyper setup --app services.hyperai.app:app --drop \
        --seed services.hyperai.seed:run
"""

from datetime import timedelta
from pathlib import Path

from hyperdjango.auth import seed_password
from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.seed_utils import SeedCredential, hand_out_credentials
from hyperdjango.auth.user import User
from hyperdjango.database import get_db
from hyperdjango.logging import logger
from hyperdjango.orgs import Organization, org_context
from hyperdjango.orgs.keys import OrgAPIKey
from services.hyperai.app import CONFIG, app, orgs
from services.hyperai.models import Conversation, Message, MessageRole

OWNER = "demo"
TEAMMATE = "teammate"
OPERATOR = "admin"

DEMO_ORG = "demo-labs"
SOLO_ORG = "solo"
#: The demo organization key's name, and its entry in the tokens file.
DEMO_KEY = "Demo Key"


async def run(db=None) -> None:
    """Create the demonstration organizations, or report they already exist.

    Inside the application's lifespan: the startup the server runs creates
    what a fresh deployment has (the pool, the organization tables and role
    templates, the API-key indexes, the meters), and the shutdown — the meter
    flusher writing what the seed buffered, the pools closing — runs when the
    seed returns or raises.
    """
    async with app.lifespan():
        await _seed(db)


async def _seed(db) -> None:
    if db is None:
        db = get_db()

    demo = await User.objects.filter(username=OWNER).first()
    if demo is not None:
        labs = await Organization.objects.filter(slug=DEMO_ORG).first()
        if labs is not None:
            await _hand_out_demo_key(demo, labs)
        logger.info("  hyperai: already seeded")
        return

    checker = PermissionChecker(db)
    await checker.ensure_tables()

    # The HyperAdmin panel account, and the owner of the trial organization
    # below. Everything else it might have done — creating the shared
    # organization, then handing it over — is done by the owner directly, so no
    # operator ever appears in a company's member breakdown.
    operator = await checker.ensure_admin_user()

    # Creating an organization is privileged under the invitation-only shape
    # and the demo has to work in both, so the demo owner is GRANTED the
    # privilege. It is a permission, never a boolean column — a column would be
    # a second authorization authority able to disagree with the permission.
    demo = await checker.create_user(
        OWNER, seed_password(OWNER), email="demo@example.test"
    )
    await checker.grant_user_perm(demo.id, "create", "organization")
    teammate = await checker.create_user(
        TEAMMATE, seed_password(TEAMMATE), email="teammate@example.test"
    )

    # Under the multi-membership shape the personal-organization hook has
    # already given each new account one of its own; this is the shared
    # workspace on top of that.
    labs = await orgs.create_org(demo, DEMO_ORG, "Demo Labs", plan="pro")
    # Adding an existing account asks for its consent unless an operator does
    # it; the seed is the operator provisioning the demonstration.
    await orgs.add_member(operator, labs, teammate, roles=("member",))
    logger.info("  hyperai: {org} on the 'pro' plan, demo + teammate", org=DEMO_ORG)

    solo = await orgs.create_org(operator, SOLO_ORG, "Solo", plan="trial")
    logger.info("  hyperai: {org} on the 'trial' plan", org=SOLO_ORG)

    await _hand_out_demo_key(demo, labs)

    await _thread(
        labs.id,
        demo.id,
        "Getting Started with HyperDjango",
        "What is HyperDjango and how does it compare to Django?",
        (
            "HyperDjango extends Django with native Zig performance: a compiled "
            "native HTTP server, SIMD validation, a native PostgreSQL driver and "
            "a Zig-compiled template engine. Use it as a Django extension or "
            "standalone with its own HyperApp class."
        ),
    )
    await _thread(
        solo.id,
        operator.id,
        "Kicking the tyres",
        "How much does a trial include?",
        "A thousand tokens a month, shared by everyone in the organization.",
    )
    logger.info("  hyperai: sample conversations created")

    logger.success(
        "hyperai seeded in the {shape} shape — log in as {owner}; see the "
        "seed_password log lines for credentials.",
        shape=CONFIG.membership,
        owner=OWNER,
    )


async def _hand_out_demo_key(demo: User, labs: Organization) -> None:
    """The demo organization key, verified against this database, in the
    tokens file (:func:`~hyperdjango.auth.seed_utils.hand_out_credentials`).

    Minted by the write authority as the demo owner -- the authorization and
    audit record a key minted from the account page gets; a key on file that
    no longer verifies is replaced by rotating the live demo key (no overlap:
    the file's key was already dead), or by minting one when none is live.
    """

    async def verifies(raw_key: str) -> bool:
        key = await OrgAPIKey.verify(raw_key)
        return (
            key is not None
            and key.org_id == labs.id
            and key.name == DEMO_KEY
            and key.superseded_at is None
        )

    async def issue() -> str:
        live = await OrgAPIKey.objects.filter(
            org_id=labs.id, name=DEMO_KEY, is_active=True, superseded_at=None
        ).first()
        if live is None:
            _key, raw_key = await orgs.create_api_key(demo, labs, name=DEMO_KEY)
            return raw_key
        _new, raw_key, _old = await orgs.rotate_api_key(
            demo, labs, live.id, overlap=timedelta(0)
        )
        return raw_key

    tokens_path = Path(CONFIG.demo_dir) / "tokens.json"
    await hand_out_credentials(
        tokens_path, [SeedCredential(name=DEMO_KEY, verifies=verifies, issue=issue)]
    )
    logger.info("  hyperai: demo API key → {path}", path=tokens_path)


async def _thread(
    org_id: int, author_id: int, title: str, question: str, answer: str
) -> None:
    """One conversation inside one organization.

    Written inside ``org_context``: that is how a seed or a background job
    states which organization it acts for, and the only way a tenant-scoped row
    gets an owner — there is no way to give it the wrong one.
    """
    with org_context(org_id):
        conversation = await Conversation.objects.create(
            created_by_user_id=author_id, title=title
        )
        await Message.objects.create(
            conversation_id=conversation.id,
            role=MessageRole.USER,
            content=question,
            token_count=len(question.split()),
        )
        await Message.objects.create(
            conversation_id=conversation.id,
            role=MessageRole.ASSISTANT,
            content=answer,
            token_count=len(answer.split()),
        )
