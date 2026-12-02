# The operator surface

An integration — a platform subsystem like the job engine, or a service like
HyperPager — is not finished when it works. It is finished when the person
running it can see it, act on it, be told when it is unwell, and find out
afterwards who did what. That is its **operator surface**, and every
integration builds it the same way, out of the platform's parts:

| Part                                         | The platform's piece                                                                 |
| -------------------------------------------- | ------------------------------------------------------------------------------------ |
| [Read the rows](#read-the-rows-hyperadmin)   | `HyperAdmin.register` (`hyperdjango.admin.HyperAdmin`)                               |
| [Act from a shell](#act-from-a-shell-hyper-verbs) | `@command` verbs (`hyperdjango.commands.command`), `hyperdjango.cliflags`       |
| [Watch it live](#watch-it-live-a-dashboard)  | `Response.sse`, `hyperdjango.channels.ChannelBridge`, `hyperdjango.shutdown`          |
| [Measure it](#measure-it-metrics)            | module-level series (`hyperdjango.telemetry.metrics`), `HyperApp.mount_metrics`      |
| [Be told](#be-told-doctor-checks)            | `hyperdjango.doctor.doctor_check`, `HyperApp.doctor_check`                            |
| [Follow one piece of work](#follow-one-piece-of-work-traces) | `hyperdjango.telemetry.carry`                                       |
| [Decide who may](#decide-who-may-authentication-and-rbac) | `hyperdjango.guard.guard`, `Require.permission`                        |
| [Know who did](#know-who-did-one-audit-trail) | `hyperdjango.audit.record_activity`, `hyperdjango.audit.Actor`                      |

None of these is the integration's own mechanism. The job engine does not
ship a CLI framework, a metrics server, a health-check runner or a login page:
it declares verbs, series, checks and permissions, and the platform runs them.
That is what makes two integrations look alike to an operator, and what this
page asks of the next one.

The two reference integrations, each a page of its own:

- **The job engine** (`hyperdjango.jobs`, served by the PyJobby service) —
  [Jobs](jobs.md), [Admin tools](jobs/ADMIN_TOOLS.md),
  [Operations](jobs/OPERATIONS.md).
- **HyperPager** (`services/hyperpager/`) — [Guide](hyperpager.md),
  [Reference](hyperpager/reference.md), [Operations](hyperpager/operations.md).

## One meaning under every surface

Before the parts, the rule that holds them together: **a surface owns its
presentation, never its semantics.** The page, the JSON API, the shell verb and
the dashboard's button that cancel a job call one function, so they cannot
disagree about what cancelling means, which states it accepts, or what it
records.

- The job engine's verbs are a thin shell over `hyperdjango.jobs.admin_api.AdminAPI`:
  every `hyper jobs ...` verb that reads or changes jobs, queues, workers,
  schedules and DAGs opens it through `hyperdjango.jobs.cli.get_api`, the only
  place the command line constructs one, and the web admin calls the same
  methods. The operator acts on runs and jobs live in
  `hyperdjango.jobs.operating` and are shared by the API, the CLI and the live
  feed.
- HyperPager's verbs (`services/hyperpager/commands.py`) run the functions its
  HTTP surface runs: `hyper pager-ack` and `hyper pager-resolve` call
  `services.hyperpager.incidents.acknowledge` / `resolve`, the dashboard's bulk
  action calls them one incident at a time, and `hyper pager-team-create` goes
  through the catalog writer `POST /api/teams` uses.

A surface that needs a semantic the others lack adds it to the shared function,
and every surface gets it.

## Read the rows: HyperAdmin

Every table an integration owns is registered with the platform's admin, so an
operator can search, filter and open any row without SQL.

HyperPager registers every one of its models
(`services/hyperpager/admin_models.py`, `register_hyperpager_models(admin)`
called from `services/hyperpager/app.py`). Each table has one writer
(`Meta.write_authority`), so the admin shows them **read-only**: an incident's
state or a schedule's version changes only through its verb, with its locks,
checks and audit — never through a generic form. Credential columns (a key's
hash, a webhook URL) are excluded from every view. A gate
(`tests/test_hyperpager_admin_covers_every_table.py`) holds that no table is
left out.

The job engine's rows are richer than a generic changelist can present (a DAG
run's graph, a job's attempt logs), so its admin pages are its own templates
over the same `AdminAPI` (`hyperdjango.jobs.web_admin.install_web_admin`,
mounted by `hyperdjango.jobs.front.install_front`) — behind the same sign-in
and RBAC as the rest of the platform, never a separate login.

The rule either way: an operator never needs a database shell to read what the
integration holds, and the read path never writes behind the writer's back.

## Act from a shell: `hyper` verbs

Operator verbs are `@command` functions (`hyperdjango.commands.command`), so
they parse, document, list and fail the same way as every other `hyper`
command. See [Custom commands](commands.md) for the framework itself.

- **One group per integration.** The job engine declares the `jobs` group
  (`hyperdjango.jobs.commandline`, with `command_group(GROUP,
  options=JobsOptions, ...)`) — `-c/--config` and `--database` once, for every
  verb under it — and the platform names its module in
  `hyperdjango.commands.PLATFORM_COMMAND_GROUPS`, so `hyper jobs` is there
  without a plugin and `hyper jobs --help` lists the verbs from the registry.
  A bundled service ships its verbs in its own `commands.py`, which a
  deployment names in `COMMANDS` (HyperPager's are `hyper pager-oncall`,
  `hyper pager-page`, `hyper pager-schedule-check`, ...).
- **`--json` on every verb that answers.** The parameter is
  `hyperdjango.commands.JsonFlag`, and the answer goes through
  `hyperdjango.commands.echo_json` — the HTTP API's JSON writer — so a script
  reads the same document the API would return (`hyper jobs queues list
  --json`). HyperPager's operator verbs answer JSON always.
- **Destructive verbs confirm, one way.** A verb that deletes or takes
  something out of service is declared `@command(..., destructive=True)`, takes
  `hyperdjango.commands.YesFlag` (`-y/--yes`), and asks through
  `hyperdjango.cliflags.confirm_destructive`: on a terminal it asks; with no
  terminal and no `--yes` it is refused by name (exit 2), never quietly
  skipped. `hyper jobs jobs delete` and `hyper jobs queues purge` are the
  examples; `--dry-run`, where a verb has one, shows what it would do.
- **Exit codes mean something.** A verb that checks something fails when the
  check fails: `hyper pager-schedule-check` exits 1 when the schedule has a gap
  in its horizon, so it can gate a CI change.
- **The actor is the command.** A verb that changes something records
  `hyperdjango.audit.CLI_ACTOR` (or a named member with `ActorVia.CLI`, as
  `hyper pager-ack --user` does), so the audit trail says it was a shell.

## Watch it live: a dashboard

An operator watching an incident or a backlog should not be pressing reload.
A dashboard is a page plus a stream, and the stream is the platform's:

- **Server-Sent Events through `Response.sse`.** HyperPager's incident
  dashboard (`services/hyperpager/dashboard.py`,
  `install_dashboard_routes`) serves `GET /incidents/events`: one hint per
  incident move, published on the organization's channel AFTER the
  transition commits (a page never refreshes to a move that rolled back),
  carried to every replica by the platform's channel layer, and read through a
  bounded `hyperdjango.channels.ChannelBridge`.
- **Re-authorize on the stream's own schedule.** An open stream outlives the
  request that opened it, so it asks again whether its session and membership
  still hold — `LiveFollow` in `services/hyperpager/dashboard.py` re-checks
  every `dashboard_reauthorize_seconds` whether or not hints arrived — and ends
  with an `ended` event naming why (`session`, `membership`).
- **Every ending is named.** A channel that closes under the stream ends it
  with `{"reason": "channel"}` and a short `retry`; a replica shutting down ends
  every `Response.sse` stream with `{"reason": "shutdown"}` and a `retry`
  before it drains (`hyperdjango.shutdown`: no code in the integration); a
  stream refused for capacity gets one `refused` event. The page reads the
  reason and reconnects only where that can succeed.
- **Admission is bounded and counted.** An open stream holds a worker, so
  HyperPager admits at most a configured share of the replica's workers and a
  number per person, and counts what it refused (by reason) and what is open
  — the dashboard series in the
  [HyperPager reference](hyperpager/reference.md#watching-hyperpager).

The job engine's live dashboard (`hyperdjango.jobs.live_feed`,
`install_live_feed`) is the WebSocket form of the same shape: the upgrade is
admitted BEFORE the 101 by `hyperdjango.guard.websocket.websocket_upgrade_guard`
(anonymous 401, no `jobs.view` 403, at capacity 503), the feed pushes
aggregates from one shared poll rather than every transition, each socket
re-authorizes as it runs (`LiveFeed.reauthorize`), and its writes are the same
operator verbs as the API's. See [WebSocket dashboard](jobs/WEBSOCKET_DASHBOARD.md).

## Measure it: metrics

- **Series are declared at module level**, named
  `hyperdjango_<subsystem>_<noun>_<unit>`, with labels from small enums only
  (`hyperdjango.telemetry.metrics`, see [Metrics](metrics.md)): the job
  engine's in `hyperdjango.jobs.metrics` (`hyperdjango_jobs_operator_actions_total`),
  HyperPager's in `services/hyperpager/observability.py` (its ingest-to-page
  latency against its budget, escalation lag, open work).
- **A number the database owns is a scrape-time collector**, not a counter a
  process keeps: the job engine's backlog, in-flight and fleet series are
  queries registered by `hyperdjango.jobs.metrics.register_jobs_collectors`,
  each cached, bounded by its timeout and isolated, so every replica reports
  the same backlog. HyperPager refreshes its open-work gauges from the database
  at most every `GAUGE_REFRESH` on a scrape.
- **One `/metrics`, gated.** Both mount the platform's exposition with
  `HyperApp.mount_metrics` — never a route of their own — behind the scrape
  token (`TELEMETRY_SCRAPE_TOKEN`, presented as `Authorization: Scrape
  <token>`); without a token it is served only with `DEBUG` on.
- **Alert rules ship with the series** — HyperPager's are
  `services/hyperpager/alerts/hyperpager.rules.yml`.

## Be told: doctor checks

Whatever an operator would otherwise have to notice — a stuck escalation, a
dead-lettered page, a queue no worker is claiming — is a `hyper doctor` check
that says what is wrong and what to do.

- **Platform subsystems** register with `@doctor_check(category, name)`
  (`hyperdjango.doctor.doctor_check`) in a category of their own, reached
  through `hyperdjango.doctor.PLATFORM_CHECK_MODULES`: the job engine's are the
  `jobs` category (`hyperdjango/jobs/doctor.py`), run by `hyper doctor
  --category jobs`, and `hyper jobs doctor` is that same run with the
  deployment's `--config` and thresholds (`hyperdjango.jobs.doctor.run_scoped`)
  — one implementation of each check, the platform's report and exit code.
- **A service** registers its checks on its application,
  `app.doctor_check(category, name)` (`HyperApp.doctor_check`), because it is not
  an installed distribution: HyperPager's `pager` category
  (`services/hyperpager/checks.py`) runs with `hyper doctor --app
  services.hyperpager.app:app`.
- **Each result carries a hint.** A WARN or FAIL names how many, the newest,
  and the next step (`hint=`); FAIL is reserved for "it cannot function". The
  check's docstring is its one description: `hyper doctor --list` prints it,
  and [Doctor checks](doctor.md) is generated from it.

## Follow one piece of work: traces

A page sent because an event arrived, a job run because a request enqueued it:
an operator following one of them should see one trace, not a request trace
that stops at the queue.

- **Spans name the integration's own steps** with a `Tracer` of its own:
  HyperPager's `pager.ingest` and `pager.escalation.step`
  (`services/hyperpager/observability.py`), the job engine's `job <Class>` span
  around each attempt.
- **The trace crosses the queue.** The enqueuing span's W3C `traceparent` is
  stored with the row (`hyperdjango.telemetry.carry.carried`, the job's
  `trace` column), and the worker continues it
  (`hyperdjango.telemetry.carry.continue_in`), so the job's span is a child of
  the request that enqueued it and the sampling decision travels with it.
  Outbound requests add it to their headers
  (`hyperdjango.telemetry.carry.with_traceparent`).
- **Logs join the trace** without code: inside a span every log record carries
  `trace_id`/`span_id` (see [Telemetry](telemetry.md)).

## Decide who may: authentication and RBAC

Every operator surface is behind the platform's sign-in, and what a signed-in
account may do is the platform's RBAC — never a flag on the account, never a
login of the integration's own.

- **Permissions, granted through roles.** The job engine declares `jobs.view`
  (every page, every read, the live feed) and `jobs.operate` (every action)
  in `hyperdjango.jobs.access`, granted through the `jobs_viewer` and
  `jobs_operator` roles that `hyperdjango.jobs.access.ensure_roles` makes
  exist. Its routes are guarded with `Require.permission`:
  `@guard(Require.authenticated(), Require.permission(VIEW))` for reads,
  `Require.permission(OPERATE)` for acts (`hyperdjango.jobs.web_admin`).
- **Organization roles where the work belongs to an organization.**
  HyperPager's pages require `Require.org_member()`, and its writes
  `Require.org_role` for the organization's writer or admin roles.
- **One guard for every surface.** The same requirements admit a WebSocket
  upgrade (`websocket_upgrade_guard`), a platform API key acting as its owner,
  and a page; an anonymous page is sent to sign in, an anonymous API call is
  answered 401.
- **Machines are gated separately.** `/metrics` is a scraper's route, gated by
  the scrape token, not by a session a scraper cannot hold.

See [HyperGuard](guard.md) and [Auth & RBAC](auth.md).

## Know who did: one audit trail

Every act that changes something is recorded once, with who did it and how
they reached it — a page, the API, a key, a shell (`hyperdjango.audit.ActorVia`).

- `hyperdjango.audit.record_activity(verb, target, actor=..., detail=...)` is
  the platform's trail: HyperPager records every incident transition there
  (`incident.<state>`, with the actor the verb was given) inside the
  transition's own transaction, so the trail and the change commit together.
- The job engine keeps each job's history beside the job (its history rows),
  recording the same `hyperdjango.audit.Actor`: every operator verb runs
  inside `hyperdjango.jobs.operating.acting`, which stamps the actor and the
  reason on the history it writes, and counts the act in
  `hyperdjango_jobs_operator_actions_total`.

Either way, the actor comes from the surface (`actor_of(request)`, the
socket's account, `CLI_ACTOR`) and the record is written by the shared
function — never by each surface separately.

## A new integration's checklist

- [ ] Every table registered with HyperAdmin (read-only where it has one
      writer), or admin pages over the same API the CLI uses.
- [ ] A `hyper` command group or a service `commands.py`; `--json` on every
      verb that answers; destructive verbs `destructive=True` with
      `confirm_destructive`.
- [ ] A live view on `Response.sse` (or a guarded WebSocket), with bounded
      admission, periodic re-authorization and named endings.
- [ ] Module-level series named `hyperdjango_<subsystem>_*`, database-owned
      numbers as collectors, exposed only through `mount_metrics`.
- [ ] Doctor checks in a category of the integration's own, each with a hint.
- [ ] Spans for its steps; the trace carried across every queue it writes.
- [ ] Permissions or organization roles, guarded on every surface.
- [ ] One audit record per act, written by the shared function, with the
      surface's actor.
