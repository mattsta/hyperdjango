"""Gate: a notification's email is a message (``hyperdjango.messaging``).

There were two outbound email paths to a person. A notification's email was a
bare job (``SendNotificationEmail``) that mailed the account's unverified
``User.email`` through ``EmailMessage`` with its own retry constants, no
delivery row and no idempotency key, and its failures surfaced in ``hyper jobs
dead-letters``. ``messaging.send_message`` has the delivery row, the
idempotency key, the verified contact method and ``hyper messaging
dead-letters``. A notification is a per-address delivery to a person, so it
is messaging's: ``notify`` calls ``send_message``, and
``scripts/test_notifications.py`` proves the delivery row.

Held here: the notifications module neither builds mail itself nor carries a
job of its own, and the old module is gone.
"""

import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
NOTIFICATIONS = REPO_ROOT / "hyperdjango" / "notifications.py"


def test_notifications_send_email_only_through_messaging() -> None:
    tree = ast.parse(NOTIFICATIONS.read_text(), filename=str(NOTIFICATIONS))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module is not None:
            imported.update(f"{node.module}.{alias.name}" for alias in node.names)
    assert "hyperdjango.messaging.send_message" in imported
    assert not {name for name in imported if name.startswith("hyperdjango.mail.")}, (
        "notifications builds no mail itself: its email is a message"
    )
    assert not {name for name in imported if name.startswith("hyperdjango.jobs.")}, (
        "notifications enqueues no job of its own: messaging's queue sends"
    )
    assert not (REPO_ROOT / "hyperdjango" / "notifications_email.py").exists()
