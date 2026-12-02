"""Page rules, quiet hours, and sending a page's messages (row B7).

The writer of :mod:`services.hyperpager.models.paging`, and the step from a
:class:`~services.hyperpager.models.escalation_runs.Page` (a person paged at
one step of an escalation) to the messages that reach them:

* :func:`set_rules` replaces a person's rules for one urgency — each a
  verified contact method of THEIRS and a delay of 0 to 60 minutes;
  :func:`set_quiet_hours` replaces their quiet hours (a zone and spans of the
  local week; ``hyperdjango.windows.WeeklyWindow`` decides wrap and overlap);
* :func:`on_pages` runs in the transaction that wrote the pages, with what
  the page-stage routing rules decided for each person (``PagePlan``,
  ``decide.decide_page``): an inbox row (``hyperdjango.notifications``, kind
  :data:`PAGE_KIND`), and the messages of the decided delivery (``page via
  <channel> after <delay>`` — each of the person's verified contacts on that
  channel) or, when no rule decided one, of the person's own rules for the
  incident's urgency (no rules: each verified contact method, at once). A
  message due inside their quiet hours follows the decided quiet mode:
  ``hold`` waits until they end (the built-in rule for a low-urgency page),
  ``deliver`` sends (the built-in rule otherwise), ``skip`` and
  ``escalate_through`` withhold it. A
  message due at the page's instant is sent in that transaction
  (``hyperdjango.messaging.send_message`` enqueues it there); a later one is a
  deadline (:data:`SEND_KIND`) whose firing sends it only while the incident
  is still triggered and the page is its run's current step, so an
  acknowledgement stops the messages not yet sent, and a run that moved on
  (a next level, a reassignment, a re-trigger) stops the old step's.

Every message's idempotency key is ``page:<page id>:<contact>:<delay>``: one
message per rule per page however often anything is retried.
"""

import sys
from dataclasses import dataclass
from datetime import timedelta

from hyperdjango.audit import EntityRef
from hyperdjango.civil import zone_info
from hyperdjango.database import Database
from hyperdjango.deadlines import DeadlineKind, Due, register_deadline_kind, schedule
from hyperdjango.exceptions import register_exception_status
from hyperdjango.immortal import pin_class
from hyperdjango.logging import logger
from hyperdjango.messaging import ContactMethod, send_message
from hyperdjango.notifications import Delivery, NotificationKind, notify, register_kind
from hyperdjango.onetime import LinkPurpose, mint, register_link_purpose
from hyperdjango.orgs import require_org_id
from hyperdjango.telemetry import metrics as _tel_metrics
from hyperdjango.windows import WeeklyWindow
from hyperdjango.write_authority import authority_objects
from services.hyperpager.config import load_hyperpager_config
from services.hyperpager.decide import PageDecision
from services.hyperpager.models.escalation_runs import EscalationRun, Page, RunState
from services.hyperpager.models.incidents import Incident, IncidentState, Urgency
from services.hyperpager.models.paging import (
    MAX_QUIET_SPANS,
    MAX_RULES_PER_URGENCY,
    RULE_DELAY_MAX_MINUTES,
    PageRule,
    QuietHours,
    QuietSpan,
)
from services.hyperpager.oncall import restriction_window
from services.hyperpager.rules.model import QuietMode

_THIS = sys.modules[__name__]

PAGE_KIND = "pager.page"
"""The notification kind of a page's in-app leg (the inbox)."""

register_kind(NotificationKind(PAGE_KIND, "Pages", frozenset({Delivery.IN_APP})))

LINK_PURPOSE = "pager.incident"
"""The one-time links a page's message carries: acknowledge, resolve."""

register_link_purpose(
    LinkPurpose(LINK_PURPOSE, frozenset({"ack", "resolve"}), ttl=timedelta(hours=24))
)

PUBLIC_URL = load_hyperpager_config().public_url.rstrip("/")

_messages_total = _tel_metrics.CounterVec(
    "hyperdjango_pager_page_messages_total",
    "A page's messages: queued for delivery, no_route (no rule or verified "
    "contact, or a rule's contact gone or unverified), or withheld (inside "
    "the person's quiet hours, by a skip or escalate_through rule).",
    label_names=("outcome",),
)

SEND_KIND = "pager.page_send"
"""The deadline kind of a page's delayed message."""
PAGE_SUBJECT = "page"
_SEQ_STRIDE = RULE_DELAY_MAX_MINUTES * 60 + 1


class PagingRefused(ValueError):
    """A rule or quiet hours that cannot be as stated (400)."""


register_exception_status(PagingRefused, 400, safe_detail=True)


@dataclass(frozen=True, slots=True)
class RuleSpec:
    """Message ``contact_method_id`` ``delay_minutes`` after a page."""

    contact_method_id: int
    delay_minutes: int


@dataclass(frozen=True, slots=True)
class Message:
    """One message of a page: to ``contact_method_id``, ``delay_seconds``
    after it."""

    contact_method_id: int
    delay_seconds: int


@dataclass(frozen=True, slots=True)
class PagePlan:
    """What the page-stage rules decided for one person (``decide_page``),
    their quiet hours, and whether the page's instant is inside them."""

    decision: PageDecision
    quiet_hours: WeeklyWindow | None
    quiet_now: bool

    @property
    def escalates_through(self) -> bool:
        """Quiet now, and their messages withheld for whoever the escalation
        reaches next."""
        return self.quiet_now and self.decision.quiet is QuietMode.ESCALATE_THROUGH


def _count_on_commit(
    db: Database, counter: _tel_metrics.CounterVec, labels: tuple[str, ...]
) -> None:
    """Bump ``counter`` when the caller's transaction commits (now, outside
    one): a step or a page that rolls back counted nothing (row C46)."""

    def count() -> None:
        counter.inc_tuple(labels)

    db.on_commit(count)


async def set_rules(
    user_id: int, urgency: Urgency, rules: tuple[RuleSpec, ...], *, db: Database
) -> list[PageRule]:
    """Replace ``user_id``'s rules for ``urgency`` in the acting organization."""
    require_org_id()
    if len(rules) > MAX_RULES_PER_URGENCY:
        raise PagingRefused(f"at most {MAX_RULES_PER_URGENCY} rules per urgency")
    if len(set(rules)) != len(rules):
        raise PagingRefused("a rule is stated twice")
    for rule in rules:
        if not 0 <= rule.delay_minutes <= RULE_DELAY_MAX_MINUTES:
            raise PagingRefused(f"a delay is 0 to {RULE_DELAY_MAX_MINUTES} minutes")
    wanted = sorted({r.contact_method_id for r in rules})
    owned = (
        {
            c.id: c
            for c in await ContactMethod.objects.using(db)
            .filter(id__in=wanted, user_id=user_id)
            .all()
        }
        if wanted
        else {}
    )
    for contact_id in wanted:
        contact = owned.get(contact_id)
        if contact is None:
            raise PagingRefused(f"no contact method {contact_id} of yours")
        if not contact.verified:
            raise PagingRefused(f"contact method {contact_id} is not verified")
    async with db.transaction():
        stored = authority_objects(PageRule, _THIS).using(db)
        await stored.filter(user_id=user_id, urgency=urgency).delete()
        made = (
            await stored.bulk_create(
                [
                    PageRule(
                        user_id=user_id,
                        urgency=urgency,
                        contact_method_id=r.contact_method_id,
                        delay_minutes=r.delay_minutes,
                    )
                    for r in rules
                ]
            )
            if rules
            else []
        )
    return made


def quiet_window(zone: str, spans: tuple[tuple[int, int], ...]) -> WeeklyWindow:
    """The weekly window quiet hours describe (refused as a layer's
    restriction would be)."""
    try:
        zone_info(zone)
        return restriction_window(zone, spans, name="quiet hours")
    except (KeyError, ValueError, TypeError) as exc:
        raise PagingRefused(f"quiet hours: {exc}") from None


async def set_quiet_hours(
    user_id: int, zone: str, spans: tuple[tuple[int, int], ...], *, db: Database
) -> None:
    """Replace ``user_id``'s quiet hours (no spans: none)."""
    require_org_id()
    if len(spans) > MAX_QUIET_SPANS:
        raise PagingRefused(f"at most {MAX_QUIET_SPANS} quiet spans")
    if spans:
        quiet_window(zone, spans)
    async with db.transaction():
        hours = authority_objects(QuietHours, _THIS).using(db)
        await hours.filter(user_id=user_id).delete()
        if not spans:
            return
        row = QuietHours(user_id=user_id, zone=zone)
        await row.save(db=db)
        await (
            authority_objects(QuietSpan, _THIS)
            .using(db)
            .bulk_create(
                [
                    QuietSpan(quiet_hours_id=row.id, start_minute=a, end_minute=b)
                    for a, b in spans
                ]
            )
        )


async def quiet_hours_of(
    user_id: int, db: Database
) -> tuple[str, tuple[tuple[int, int], ...]] | None:
    """``user_id``'s quiet hours: their zone and spans, or None."""
    row = await QuietHours.objects.using(db).filter(user_id=user_id).first()
    if row is None:
        return None
    spans = (
        await QuietSpan.objects.using(db)
        .filter(quiet_hours_id=row.id)
        .order_by("start_minute")
        .all()
    )
    return row.zone, tuple((s.start_minute, s.end_minute) for s in spans)


async def rules_for(user_id: int, urgency: Urgency, db: Database) -> list[RuleSpec]:
    """The rules a page of ``urgency`` follows for ``user_id``: theirs, or
    — when they set none — each verified contact method at once."""
    rows = (
        await PageRule.objects.using(db)
        .filter(user_id=user_id, urgency=urgency)
        .order_by("delay_minutes", "contact_method_id")
        .all()
    )
    if rows:
        return [RuleSpec(r.contact_method_id, r.delay_minutes) for r in rows]
    contacts = (
        await ContactMethod.objects.using(db)
        .filter(user_id=user_id, verified_at__isnull=False)
        .order_by("id")
        .all()
    )
    return [RuleSpec(c.id, 0) for c in contacts]


def _seq(message: Message) -> int:
    return message.contact_method_id * _SEQ_STRIDE + message.delay_seconds


def _message_of(seq: int) -> Message:
    return Message(seq // _SEQ_STRIDE, seq % _SEQ_STRIDE)


def _key(page_id: int, message: Message) -> str:
    return f"page:{page_id}:{message.contact_method_id}:{message.delay_seconds}s"


async def _send(page: Page, incident: Incident, rule: Message, db: Database) -> bool:
    contact = (
        await ContactMethod.objects.using(db)
        .filter(id=rule.contact_method_id, user_id=page.user_id)
        .first()
    )
    if contact is None or not contact.verified:
        # The rule names a contact that was deleted or is unverified now.
        _count_on_commit(db, _messages_total, ("no_route",))
        logger.warning(
            "incident {incident}: user {user}'s rule names contact {contact}, "
            "which is gone or unverified — that message is not sent",
            incident=incident.id,
            user=page.user_id,
            contact=rule.contact_method_id,
        )
        return False
    await send_message(
        contact,
        purpose="pager.page",
        subject=f"[{incident.urgency.value}] {incident.title}"[:255],
        body=await _body(page, incident, db),
        idempotency_key=_key(page.id, rule),
        db=db,
    )
    _count_on_commit(db, _messages_total, ("queued",))
    return True


async def _body(page: Page, incident: Incident, db: Database) -> str:
    """The message: what triggered, and — when the deployment has a public
    address — a one-time acknowledge and resolve link for the person paged."""
    text = f"Incident #{incident.id} is triggered: {incident.title}"
    if not PUBLIC_URL:
        return text
    links = []
    for action, label in (("ack", "Acknowledge"), ("resolve", "Resolve")):
        token = await mint(
            LINK_PURPOSE,
            EntityRef("incident", incident.id),
            user_id=page.user_id,
            action=action,
            at=page.at,
            db=db,
        )
        links.append(f"{label}: {PUBLIC_URL}/l/{token}")
    return "\n".join([text, *links])


async def delete_all(*, db: Database) -> int:
    """Every page rule and quiet hours of the acting organization (the
    purge; quiet spans go with their hours). How many rows."""
    require_org_id()
    rules = await authority_objects(PageRule, _THIS).using(db).delete()
    hours = await authority_objects(QuietHours, _THIS).using(db).delete()
    return rules + hours


async def quiet_of(user_id: int, db: Database) -> WeeklyWindow | None:
    """``user_id``'s quiet hours as a weekly window, or None."""
    found = await quiet_hours_of(user_id, db)
    return None if found is None else quiet_window(*found)


async def _messages(
    user_id: int, urgency: Urgency, decision: PageDecision, db: Database
) -> list[Message]:
    """The messages a page sends: the rules' delivery — each step to the
    person's verified contact methods on its channel — or, when no rule
    decided one, the person's own page rules."""
    if decision.delivery is None:
        rules = await rules_for(user_id, urgency, db)
        return [Message(r.contact_method_id, r.delay_minutes * 60) for r in rules]
    verified = (
        await ContactMethod.objects.using(db)
        .filter(user_id=user_id, verified_at__isnull=False)
        .order_by("id")
        .all()
    )
    out: list[Message] = []
    for step in decision.delivery:
        reached = [c for c in verified if c.channel == step.channel]
        if not reached:
            _count_on_commit(db, _messages_total, ("no_route",))
            logger.warning(
                "user {user} is paged via {channel} and has no verified contact "
                "method on it — that step sends nothing",
                user=user_id,
                channel=step.channel,
            )
        out.extend(Message(c.id, step.after_seconds) for c in reached)
    return list(dict.fromkeys(out))


async def on_pages(
    paged: list[tuple[Page, PagePlan]], incident: Incident, db: Database
) -> None:
    """Send, or schedule, every message the pages call for, as each person's
    plan says (in the caller's transaction)."""
    for page, plan in paged:
        # The inbox leg: one row per page, in this transaction (the page is
        # written once, so this is told once; notify has no key of its own).
        await notify(
            page.user_id,
            PAGE_KIND,
            target=EntityRef("incident", incident.id),
            message=f"Incident #{incident.id}: {incident.title}"[:2000],
            data={"incident_id": incident.id, "step": page.step, "level": page.level},
        )
        messages = await _messages(page.user_id, incident.urgency, plan.decision, db)
        if not messages:
            # Paged, with no way to reach them but the inbox: no rule and no
            # verified contact method.
            _count_on_commit(db, _messages_total, ("no_route",))
            logger.warning(
                "incident {incident}: user {user} was paged and has no verified "
                "contact method — only their inbox was told",
                incident=incident.id,
                user=page.user_id,
            )
        quiet = plan.quiet_hours
        mode = plan.decision.quiet
        for message in messages:
            due = page.at + timedelta(seconds=message.delay_seconds)
            if quiet is not None and quiet.contains(due):
                if mode is QuietMode.HOLD:
                    due = quiet.next_change(due) or due
                elif mode is not QuietMode.DELIVER:
                    # skip / escalate_through: nothing reaches them while quiet.
                    _count_on_commit(db, _messages_total, ("withheld",))
                    continue
            if due <= page.at:
                await _send(page, incident, message, db)
            else:
                await schedule(
                    SEND_KIND,
                    EntityRef(PAGE_SUBJECT, page.id),
                    due,
                    seq=_seq(message),
                    db=db,
                )


async def _on_send(due: Due, db: Database) -> None:
    """A delayed message of a page is due: send it while the incident is
    still triggered AND the page is still its escalation's current one — a
    run that moved on (a later step, a reassignment, a re-trigger) pages the
    people it pages now, not those an earlier step paged."""
    page = await Page.objects.using(db).filter(id=due.subject.id).first()
    if page is None:
        return
    incident = await Incident.objects.using(db).filter(id=page.incident_id).first()
    if incident is None or incident.state is not IncidentState.TRIGGERED:
        return
    run = await EscalationRun.objects.using(db).filter(id=page.run_id).first()
    if run is None or run.state is not RunState.RUNNING or run.step != page.step:
        return
    await _send(page, incident, _message_of(due.seq), db)


register_deadline_kind(DeadlineKind(SEND_KIND, _on_send))

for _cls in (RuleSpec, Message, PagePlan):
    pin_class(_cls)
del _cls

__all__ = [
    "SEND_KIND",
    "Message",
    "PagePlan",
    "PagingRefused",
    "RuleSpec",
    "on_pages",
    "quiet_hours_of",
    "quiet_of",
    "quiet_window",
    "rules_for",
    "set_quiet_hours",
    "set_rules",
]
