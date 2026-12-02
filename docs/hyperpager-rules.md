# HyperPager routing rules

Every decision HyperPager makes about an event, an incident or a page —
suppress it, its urgency and priority, how it groups, which policy pages,
which channel reaches a person after how long, what quiet hours do — is
configuration in one small language. This page is its reference; the
[HyperPager reference](hyperpager/reference.md#routing-rules) shows it in use.
The tables below are generated from the code that checks and evaluates the
rules (`services/hyperpager/rules/catalog.py`, `rules/rules.lark`), so they
are the language as it runs.

## A rule set

```
on event:
  staging: when event.source matches "staging-*" then suppress stop
  when event.severity in [critical, error] then set urgency high
on incident:
  when labels.team == "db" then route policy "Database on-call" locked
on page:
  when incident.urgency == low and recipient.quiet == true then quiet hold
  when always then page via push after 0s, page via sms after 2m
```

- A document is sections, `on <stage>:`, each a list of rules. A rule is an
  optional label (`staging:`), `when <condition> then <action>, <action>…`,
  and optional modifiers.
- **Stages.** `event` decides at ingest, per event; `incident` when an
  incident opens and every time it triggers again (what it decides is
  recorded on the incident); `page` per person paged; `level` when everyone
  a level reached is quiet and escalating through.
- **First match per decision.** Within one scope, each decision (a `set`
  field, a route, a label, the delivery, quiet, level) is made by the FIRST
  rule, in document order, that matches and decides it. A matching rule with
  `stop` ends that scope's evaluation.
- **Scopes.** Rule sets live at the built-in scope, a service's own settings,
  the organization, a team, a service and a person (`user`, page stage only).
  A narrower scope's decision overrides a wider one's, unless the wider rule
  that made it is `locked`.
- **Conditions.** `and`, `or`, `not`, parentheses; `always`; `<field> <op>
  <value>`; `<field> in [a, b]` / `not in`; `<field> matches "glob*"` (a
  case-sensitive glob: `*`, `?`, `[seq]`); `<field> exists`; `during
  mon-fri 09:00-17:00 in "Europe/Berlin"` and `outside …` (`every day` for
  all seven).
- **Values.** A JSON string, a number, a duration (`30s`, `5m`, `2h`, `1d`),
  a word (an enum value, `true`, `false`, `null`), or a list of them.
- **Absent fields.** An input carries only the facts it has: a field that is
  absent makes every comparison on it false — `!=` and `not in` included —
  and only `exists` asks whether it is there. `==` compares facts of the same
  kind: `1` is not `true`, `"1"` is not `1`. `< <= > >=` compare numbers.
- **Field types.** text: `== != in matches`; enum: `== != in`; number:
  `== != < <= > >= in`; bool: `== !=`; json (`event.details.<path>`):
  whatever the source sent, compared as what it turns out to be.

Whitespace, newlines and `# comments` separate tokens and mean nothing else.

## Built-in rules

Under every organization's rules, and none locked
(`services/hyperpager/rules/builtin.rules`):

```
on page:
  quiet_low: when incident.urgency == low then quiet hold
  quiet_default: when always then quiet deliver
on level:
  quiet_level: when always then level proceed
```

A service's own settings (`urgency_rule`, `ack_timeout_minutes`,
`auto_resolve_minutes`, `resolution_rule`) are the `service_settings` scope,
just above these.

## Writing, checking, publishing

| Route | What |
| ----- | ---- |
| `GET /api/rules/{scope}/{id}` | The scope's current version and draft (`scope`: `organization` with id `0`, `team`, `service`) |
| `PUT /api/rules/{scope}/{id}/draft` | Save a draft (`{"text"}`; it need not check yet) |
| `POST /api/rules/{scope}/{id}/check` | Every finding with its line and column |
| `POST /api/rules/{scope}/{id}/publish` | `{"draft": <digest>, "base_version", "note"}` — the draft as a new version (409 when the draft changed since you read it) |
| `POST /api/rules/{scope}/{id}/simulate` | Decide a stated input (`stage`, `facts`, `service_id`, `user_id`, `at`) with a candidate text, else the draft — every rule, every condition atom, what overrode what |
| `POST /api/rules/{scope}/{id}/backtest` | Replay the event stage of the last `limit` stored events; each one whose decision would change, field by field |
| `GET /api/rules/{scope}/{id}/versions[/{version}]` | The frozen ledger of versions |
| `/api/me/rules/…` | The same for a person's own (page-stage) rules |
| `GET /api/incidents/{id}/explain` | An incident's event, incident and page decisions, with the rules in force then |

Writing needs an organization owner or admin (a person's own rules are
theirs); an organization key needs `pager.rules.read` / `pager.rules.write`.
A publish reaches the process that made it at once and every other process
within a second. From a shell: `hyper pager-rules-check`,
`hyper pager-rules-simulate`, `hyper pager-rules-backtest`
(`HYPER_COMMANDS=services.hyperpager.commands`).

A stored version that no longer checks against the running code (a field it
names was removed) is skipped — the wider scopes decide — and counted; a rule
that routes to a service or policy the organization no longer has leaves the
default standing, counted too (both series are in the reference's
[metrics](hyperpager/reference.md#watching-hyperpager)). The doctor's
`pager/rule_channels` fails on page rules naming a channel nobody installed.

## Reference

<!-- BEGIN generated pager rules -->
<!-- regenerate: uv run python scripts/gen_hyperpager_reference.py --write -->

### `on event:`

| Field | Type | Meaning |
| ----- | ---- | ------- |
| `event.action` | enum: `acknowledge`, `resolve`, `trigger` | trigger, acknowledge or resolve |
| `event.class` | text | the kind of problem (Alertmanager: `alertname`) |
| `event.component` | text | the part of the source that failed (Alertmanager: `job`) |
| `event.dedup_key` | text | the alert key: one open alert per (service, dedup_key) |
| `event.group` | text | a grouping the source states (Alertmanager: the notification's groupKey) |
| `event.hops` | number | automated moves that led to it (its Hyper-Origin chain); 0 from a monitor |
| `event.severity` | enum: `critical`, `error`, `info`, `warning` | what the source says (absent on ack/resolve) |
| `event.source` | text | the affected system (host, region …) |
| `event.summary` | text | the source's one-line summary |
| `service.in_maintenance` | bool | a maintenance window of the service covers the decision's instant |
| `service.name` | text | the service the event or incident is on |
| `team.name` | text | the service's team (absent: no team) |
| `event.details.<path>` (1 to 6 parts) | json | the event's custom_details, by path |

Actions: `label <key> = <value>`, `route <kind> "<name>"`, `set <name> <value>`, `suppress`.

| `set` | Value | Meaning |
| ----- | ----- | ------- |
| `grouping` | `content`, `per_alert`, `similar`, `window` | how an alert it opens joins an incident (default: the service's) |
| `grouping_window` | a duration (`30s`, `5m`, `2h`, `1d`), at most 86400 s | how long an incident takes the alerts grouping joins to it |
| `priority` | an integer, 1 to 5 | 1 to 5 |
| `severity` | `critical`, `error`, `info`, `warning` | the event's severity |
| `urgency` | `high`, `low` | high or low |

Routes: `route service "…"`.

### `on incident:`

| Field | Type | Meaning |
| ----- | ---- | ------- |
| `event.action` | enum: `acknowledge`, `resolve`, `trigger` | trigger, acknowledge or resolve |
| `event.class` | text | the kind of problem (Alertmanager: `alertname`) |
| `event.component` | text | the part of the source that failed (Alertmanager: `job`) |
| `event.dedup_key` | text | the alert key: one open alert per (service, dedup_key) |
| `event.group` | text | a grouping the source states (Alertmanager: the notification's groupKey) |
| `event.hops` | number | automated moves that led to it (its Hyper-Origin chain); 0 from a monitor |
| `event.severity` | enum: `critical`, `error`, `info`, `warning` | what the source says (absent on ack/resolve) |
| `event.source` | text | the affected system (host, region …) |
| `event.summary` | text | the source's one-line summary |
| `incident.alert_count` | number | alerts grouped into it so far |
| `incident.priority` | number | 1 (most urgent) to 5; absent: none |
| `incident.title` | text | the summary of the alert that opened it |
| `incident.triggers` | number | times it triggered, the first included |
| `incident.urgency` | enum: `high`, `low` | high or low |
| `service.in_maintenance` | bool | a maintenance window of the service covers the decision's instant |
| `service.name` | text | the service the event or incident is on |
| `team.name` | text | the service's team (absent: no team) |
| `event.details.<path>` (1 to 6 parts) | json | the event's custom_details, by path |
| `labels.<key>` | text | a label an event rule set |

Actions: `route <kind> "<name>"`, `set <name> <value>`.

| `set` | Value | Meaning |
| ----- | ----- | ------- |
| `ack_timeout` | a duration (`30s`, `5m`, `2h`, `1d`), at most 86400 s | acknowledged this long and still open: it triggers again (0s: never) |
| `auto_resolve` | a duration (`30s`, `5m`, `2h`, `1d`), at most 2592000 s | open this long since it last triggered: it resolves (0s: never) |
| `priority` | an integer, 1 to 5 | 1 to 5 |
| `resolution` | `all_alerts`, `any_alert`, `human_only` | when its alerts resolve it |
| `urgency` | `high`, `low` | high or low |

Routes: `route policy "…"`.

### `on page:`

| Field | Type | Meaning |
| ----- | ---- | ------- |
| `incident.alert_count` | number | alerts grouped into it so far |
| `incident.priority` | number | 1 (most urgent) to 5; absent: none |
| `incident.title` | text | the summary of the alert that opened it |
| `incident.triggers` | number | times it triggered, the first included |
| `incident.urgency` | enum: `high`, `low` | high or low |
| `level.number` | number | the escalation level paging, from 1 |
| `recipient.quiet` | bool | inside the person's quiet hours now |
| `recipient.username` | text | the person being paged |
| `service.in_maintenance` | bool | a maintenance window of the service covers the decision's instant |
| `service.name` | text | the service the event or incident is on |
| `team.name` | text | the service's team (absent: no team) |
| `labels.<key>` | text | a label an event rule set |

Actions: `page via <channel> [after <duration>]`, `quiet hold|deliver|skip|escalate_through`.

### `on level:`

| Field | Type | Meaning |
| ----- | ---- | ------- |
| `incident.alert_count` | number | alerts grouped into it so far |
| `incident.priority` | number | 1 (most urgent) to 5; absent: none |
| `incident.title` | text | the summary of the alert that opened it |
| `incident.triggers` | number | times it triggered, the first included |
| `incident.urgency` | enum: `high`, `low` | high or low |
| `level.number` | number | the escalation level paging, from 1 |
| `service.in_maintenance` | bool | a maintenance window of the service covers the decision's instant |
| `service.name` | text | the service the event or incident is on |
| `team.name` | text | the service's team (absent: no team) |
| `labels.<key>` | text | a label an event rule set |

Actions: `level wait|proceed`.

### Scopes

Widest first; a narrower scope's decision overrides a wider one's unless the wider rule is `locked`.

| Scope | Stages it may hold rules for |
| ----- | ---------------------------- |
| `builtin` | `event`, `incident`, `page`, `level` |
| `service_settings` | `event`, `incident` |
| `organization` | `event`, `incident`, `page`, `level` |
| `team` | `event`, `incident`, `page`, `level` |
| `service` | `event`, `incident`, `page`, `level` |
| `user` | `page` |

### Grammar

`services/hyperpager/rules/rules.lark`, parsed LALR(1) by Lark with its contextual lexer:

```
start: section*

section: "on" STAGE ":" rule+

rule: [NAME ":"] "when" expr "then" action ("," action)* modifier*

modifier: "stop"   -> stop
        | "locked" -> locked


?expr: or_expr
?or_expr: and_expr
        | or_expr "or" and_expr        -> or_
?and_expr: not_expr
         | and_expr "and" not_expr     -> and_
?not_expr: "not" not_expr              -> not_
         | atom
?atom: "(" expr ")"
     | "always"                        -> always
     | "during" days TIME "-" TIME "in" STRING  -> during
     | "outside" days TIME "-" TIME "in" STRING -> outside
     | field "exists"                  -> exists
     | field OP value                  -> compare
     | field "in" value                -> in_
     | field "not" "in" value          -> not_in
     | field "matches" value           -> matches

field: NAME ("." NAME)*

days: "every" "day"                    -> every_day
    | day_range ("," day_range)*       -> day_ranges
day_range: DAY ["-" DAY]


?value: scalar
      | "[" "]"                        -> empty_list
      | "[" scalar ("," scalar)* "]"   -> list
?scalar: STRING                        -> string
       | NUMBER                        -> number
       | DURATION                      -> duration
       | NAME                          -> word


?action: "suppress"                    -> suppress
       | "set" NAME value              -> set_
       | "route" ROUTE_KIND STRING     -> route
       | "label" NAME "=" value        -> label
       | "page" "via" NAME ["after" DURATION] -> page_via
       | "quiet" QUIET_MODE            -> quiet
       | "level" LEVEL_MODE            -> level


STAGE: "event" | "incident" | "page" | "level"
DAY: "mon" | "tue" | "wed" | "thu" | "fri" | "sat" | "sun"
ROUTE_KIND: "service" | "policy"
QUIET_MODE: "hold" | "deliver" | "skip" | "escalate_through"
LEVEL_MODE: "wait" | "proceed"
OP: "==" | "!=" | "<=" | ">=" | "<" | ">"

NAME: /[a-z_][a-z0-9_]*/
TIME.3: /[0-9]{1,2}:[0-9]{2}/
DURATION.2: /[0-9]+[smhd]/
NUMBER: /-?[0-9]+(\.[0-9]+)?/
STRING: /"(?:[^"\\\x00-\x1f\x7f]|\\["\\\/bfnrt]|\\u[0-9a-fA-F]{4})*"/

COMMENT: /#[^\n]*/
WS: /[\t\n\f\r ]+/

%ignore WS
%ignore COMMENT
```

<!-- END generated pager rules -->
