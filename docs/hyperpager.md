# HyperPager

HyperPager is the bundled on-call and incident-response service
(`services/hyperpager/`): schedules that say who is on call at any instant,
events from monitoring systems turned into alerts and incidents, escalation
that pages people level by level until someone acknowledges, notification on
every channel a person verified, and the integrations around it — in and out.

This page is the guide: the concepts, the life of an incident, where each
part lives, and how to run and watch it. The service's
[reference](hyperpager/reference.md) covers its routes, ingest contracts,
scopes, metrics and configuration; [routing rules](hyperpager-rules.md) is the
rule language's reference; and [operations](hyperpager/operations.md) is the
operator's side — deploying, replicas, guarantees, alerting, drills and a
runbook per health check. `/docs` on a running server is the OpenAPI document.

## Run it

```bash
uv run hyper service run hyperpager
```

That sets up a database, seeds the Acme Operations organization with three
responders (`maya` owns it, `tom` and `ines`; their passwords are printed),
and serves on the registry's port with its companion HyperManager hub. Sign in
at the URL it prints.

It is a development run: its first run drops and recreates the tables, and
the seed is demo data. A production deployment — one database provisioned
once, shared secrets, replicas started without setup or seed — is
[Operations → Deploying](hyperpager/operations.md#deploying).

## Concepts

- **Organization.** Every row belongs to one ([organizations](organizations.md)).
  Members carry per-organization roles: owners and admins change
  configuration, any member acknowledges and resolves. People are platform
  accounts; nothing here keeps a user table of its own.
- **Service.** What is monitored. A service owns integration keys (how a
  monitoring system authenticates), an escalation policy (who it pages), a
  grouping rule (which alerts share an incident), an urgency rule and a
  resolution rule.
- **Schedule.** A stack of layers — rotations in a zone with handoff times
  and optional spans of the week — with overrides on top. Who is on call is a
  pure function of the definition and an instant (`oncall.resolve`); a
  published schedule refuses any edit that leaves an instant of its window
  uncovered, judged by an exact checker (`oncall.coverage`).
- **Escalation policy.** Levels, each paging schedules, teams or people and
  waiting a timeout for an acknowledgement, then a required fallback. A
  policy that would reach nobody at some instant of the next 14 days is
  refused.
- **Routing rules.** Every decision — suppress, set urgency, group, page via
  which channel after how long, hold for quiet hours — is configuration in
  one small language, with defaults and overrides per organization, team,
  service and person, versioned on a ledger.

## The life of an incident

1. **An event arrives** at `/v2/enqueue` (PagerDuty Events v2), or
   Alertmanager, a declared JSON mapping, SNS/CloudWatch, or a heartbeat
   miss — authenticated by the service's integration key. It is recorded
   before the 202.
2. **It folds into an alert** — one lifetime per open `(service,
   dedup_key)`; acknowledge and resolve events move it.
3. **The alert joins or opens an incident** by the service's grouping, and
   the event-stage rules decide its urgency.
4. **An escalation run starts**: level 1's targets are resolved to the
   people on call now and paged; each level's timeout is a deadline on the
   platform ledger ([deadlines](deadlines.md)), so the next level fires once
   across every process.
5. **Each page becomes messages** on the person's verified contact methods,
   as their page rules and quiet hours say ([messaging](messaging.md)),
   each with one-time acknowledge and resolve links.
6. **Someone acknowledges** (the dashboard, the API, a link, a chat button):
   the run stops, nothing more is paged. **Resolving** closes it — by a
   person, or by its sources as the resolution rule says.
7. **Every move goes out** in its own transaction: signed webhooks, the
   change feed to HyperManager, runbook calls, chat posts, a HyperTicket
   ticket, status-page changes.
8. **Afterwards**, the postmortem is drafted from the record.

## The pages

| Page | What |
| --- | --- |
| `/incidents` | The dashboard: filters, bulk acknowledge/resolve, keyboard keys, live updates |
| `/incidents/{id}` | One incident: actions, timeline (moves, pages, messages, notes), responders, alerts |
| `/incidents/{id}/postmortem` | Its postmortem, drafted from the timeline, edited, exported as Markdown |
| `/oncall`, `/oncall/me` | Who is on call now and next; my own shifts with their calendar links |
| `/schedules`, `/schedules/{id}` | Schedules and their editor, with a preview of the coming weeks |
| `/policies`, `/policies/{id}` | Escalation policies and their editor, with each level's reach |
| `/services`, `/services/{id}` | Services and their integration setup: URLs, keys, a test event |
| `/l/{token}` | The one-tap acknowledge or resolve page a message links to |
| `/status/{slug}` | A public status page |
| `/admin/` | Every table, read-only |

## Integrations

- **In:** Events v2, Prometheus Alertmanager, any JSON through a declared
  mapping (Grafana, Datadog), Amazon SNS / CloudWatch, heartbeats.
- **Out:** signed webhooks per transition ([webhooks](webhooks.md)), the
  HyperManager change feed, runbook actions (an operator's URL called on
  incident moves, which may resolve), Slack and Teams posts with action
  buttons, a HyperTicket ticket per incident, status pages with RSS/Atom.
  Setting up webhooks, runbook actions and chat channels — and the incident
  analytics — are the `team` plan's (`automation`, `analytics`); an
  organization on `free` gets the 403 naming its plan.
- **Calendars:** `/api/schedules/{id}/calendar` is an iCalendar
  ([RFC 5545](https://www.rfc-editor.org/rfc/rfc5545)) of a schedule's
  shifts, one person's with `user_id`.

## Watching it

HyperPager's operator surface — the read-only admin, the `pager-*` verbs, the
live incident dashboard, its series, its `pager` doctor category, organization
roles and the activity trail — is the platform's pattern for every
integration: [The operator surface](operator-surface.md).

- What HyperPager promises — no incident silently stuck, each escalation step
  once, ingest to page within budget, no event lost after its 202, any arrival
  order the same alerts — and how each is held:
  [Operations → Guarantees](hyperpager/operations.md#guarantees).
- `hyper doctor --app services.hyperpager.app:app`: every check and what to
  do about it is
  [Operations → Health checks](hyperpager/operations.md#health-checks-what-each-means-what-to-do).
- `/metrics` (with telemetry on, behind `TELEMETRY_SCRAPE_TOKEN`) and `/ready`:
  every series and readiness check is in the
  [reference](hyperpager/reference.md#watching-hyperpager); the alert rules to
  load are `services/hyperpager/alerts/hyperpager.rules.yml`
  ([Operations → Alerting](hyperpager/operations.md#alerting-on-hyperpager-itself)).

## Further reading

- [HyperPager reference](hyperpager/reference.md) — routes, ingest, scopes, metrics, configuration
- [Routing rules](hyperpager-rules.md) — the rule language
- [Operating HyperPager](hyperpager/operations.md) — deploying, replicas, guarantees, alerting, runbooks
- [Running services](running-services.md) — the bundled services and how to run them
- [Organizations](organizations.md), [Deadlines](deadlines.md), [Messaging](messaging.md), [Webhooks](webhooks.md), [Outbound Calls](outcalls.md), [Change Feed](changefeed.md), [Amazon SNS](sns.md)
