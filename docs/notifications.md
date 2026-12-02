# Notifications

`hyperdjango.notifications` is what a user is told and how each kind of
notification reaches them: a persistent inbox, per-user per-kind delivery
preferences, one `notify()` verb that fans out by those preferences, and
mounted JSON routes.

```python
from hyperdjango.audit import EntityRef
from hyperdjango.notifications import (
    Delivery,
    NotificationKind,
    install_notifications,
    notify,
    register_kind,
)

register_kind(NotificationKind("forum.reply", "Replies to your comments"))
register_kind(
    NotificationKind(
        "desk.ticket_assigned",
        "Tickets assigned to you",
        defaults=frozenset({Delivery.IN_APP, Delivery.REALTIME, Delivery.EMAIL}),
    )
)

mail = JobQueue(app.db, name="myapp.messages")  # hyperdjango.jobs.queue
install_messaging(mail)  # hyperdjango.messaging: sends run here
install_notifications(app, layer=channel_layer, email=True)
mail.install(app)  # its workers start with the app; readiness check by its name

await notify(
    parent.author_id,
    "forum.reply",
    actor_id=request.user.id,
    target=EntityRef("comment", comment.id),
    message=f"{request.user.username} replied to your comment",
    data={"post_id": post.id},
)
```

## Deliveries

| Delivery   | What happens                                                                 | Offered when                             |
| ---------- | ---------------------------------------------------------------------------- | ---------------------------------------- |
| `in_app`   | A `Notification` row in the recipient's inbox                                | always                                   |
| `realtime` | `{"type": "notification", "notification": {...}}` on the recipient's channel | `install_notifications(layer=...)`       |
| `email`    | A message (`hyperdjango.messaging`) to the person's verified email address   | `install_notifications(email=True)`      |

Each recipient's deliveries are their `NotificationPreference` for the kind in
the active tenant, else the kind's `defaults`, narrowed to the deliveries the
application offers. The actor is never notified of their own action.

All three ride the caller's transaction. The inbox row is part of it. The
realtime publish goes out when it COMMITS and is dropped if it rolls back (a
channel publish inside a transaction is deferred — see
[channels](channels.md)). The email is a message: `notify` calls
`hyperdjango.messaging.send_message` for the recipient's VERIFIED email
contact method (`ContactMethod`, channel `email`; the first by id), purpose
the notification's kind, so its `MessageDelivery` row and send job are
written in the same transaction — visible to messaging's workers at COMMIT,
gone on ROLLBACK; nothing is sent inline on the request. From there it is
messaging's: sent at least once per delivery, its attempts recorded, a
refusal retried by `install_messaging`'s policy and dead-lettered after it
(`hyper messaging dead-letters list`). A recipient with no verified email
address — an account's `User.email` alone is never mailed — or an inactive
account is skipped and counted
(`hyperdjango_notifications_emails_total{outcome="no_address"}`).
`install_notifications(email=True)` before `install_messaging(queue)` is
refused (`MessagingNotInstalled`).

The realtime channel is `notification_channel(user_id, tenant)` (`tenant` a
`TenantRef`): `notifications:{user}` outside a tenant,
`notifications:{kind}:{tenant}:{user}` inside one, so a socket subscribed
inside one organization never hears another's — nor a plain tenant's that
shares its id. Subscribe to it with a `ChannelBridge`:

```python
async with ChannelBridge(max_queue=1000) as bridge:
    org = TenantRef(org_id, kind=TenantKind.ORGANIZATION)
    bridge.subscribe(layer.channel(notification_channel(user.id, org)))
    await ws_pump(ws, bridge)
```

## Models

`Notification` (`hyper_notifications`): `recipient_id` (FK `hyper_users`,
CASCADE), `tenant_kind` + `tenant_id`, `kind`, `actor_id` (FK, SET NULL), `target_type` +
`target_id` (an `EntityRef`, the same target type the activity trail uses),
`message`, `data` (JSONB), `read_at`. Its writers are `notify()`, the read verbs
and the retention sweeper (`Meta.write_authority`); rows expire after
`NOTIFICATION_RETENTION_DAYS` (180) through `Meta.retention` — put the one
[retention sweep](retention.md) on the application's job queue with `add_retention_sweep(queue)`
(docs/jobs.md).

`NotificationPreference` (`hyper_notification_preferences`): `user_id`,
`tenant_kind` + `tenant_id`, `kind`, `in_app`, `email`, `realtime` — one row
per user, tenant and kind.

Inside a tenant, rows and preferences belong to the active tenant and every
read is scoped to it; outside one they carry no tenant. A tenant is stored as
its kind beside its id (`tenant_kind`, a `TenantKind` value, NULL exactly
when `tenant_id` is — a CHECK on both tables), and every read matches kind
AND id: an organization's id and a plain tenant's are different id spaces,
so organization 7 and plain tenant 7 never see each other's inbox,
preferences or channel. Outside every tenant, `notify(..., tenant=)` names
one by its `TenantRef`; inside one, naming any other is refused.

## Verbs

| Verb                                                           | Returns                | Notes                                                      |
| -------------------------------------------------------------- | ---------------------- | ---------------------------------------------------------- |
| `register_kind(NotificationKind(name, label, defaults))`       | the kind               | at import; the same kind twice is a no-op                  |
| `await notify(recipients, kind, *, actor_id, target, message, data, subject, body)` | `Fanout` | rows written, recipients pushed, recipients mailed         |
| `await unread_count(user_id)`                                  | `int`                  | one count over the partial index `WHERE read_at IS NULL`   |
| `await mark_read(user_id, notification_id)`                    | `bool`                 | False when it is not theirs or already read                |
| `await mark_all_read(user_id)`                                 | `int`                  | how many were marked                                       |
| `await inbox_page(user_id, cursor=, limit=)`                   | `InboxPage`            | keyset page, newest first                                  |
| `await preferences_for(user_id)`                               | `list[KindPreference]` | every declared kind, chosen or default                     |
| `await set_preference(user_id, kind, *, in_app, email, realtime)` | `KindPreference`    | refuses a delivery the application does not offer          |

## Routes

`install_notifications(app, prefix="/notifications")` mounts, for the signed-in
user (401 otherwise):

| Route                               | Answer                                                    |
| ----------------------------------- | --------------------------------------------------------- |
| `GET {prefix}?cursor=`              | `{"results": [...], "next_cursor", "unread"}`             |
| `GET {prefix}/unread`               | `{"unread": n}`                                           |
| `POST {prefix}/{id}/read`           | `{"id", "read": true}`; 404 when not theirs or read       |
| `POST {prefix}/read`                | `{"marked": n}`                                           |
| `GET {prefix}/preferences`          | `{"preferences": [{kind, label, in_app, email, realtime, chosen, offered}]}` |
| `POST {prefix}/preferences`         | body `PreferenceBody {kind, in_app, email, realtime}`; 400 for an unknown kind or a delivery not offered |

`routes=False` installs the deliveries without mounting routes (an application
that renders its own inbox pages over the verbs).
