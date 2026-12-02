"""A message delivery's send, as a job on the application's message queue.

Its own module so importing :mod:`hyperdjango.messaging` does not load the
job engine's worker runtime; :func:`~hyperdjango.messaging.install_messaging`
resolves the class (registering it) so a pending send is never refused by a
process that has not sent a message yet.
"""

from hyperdjango.jobs.pj import Job
from hyperdjango.messaging import deliver_message


class DeliverMessage(Job):
    """One attempt of one message delivery
    (:func:`~hyperdjango.messaging.deliver_message`), its outcome recorded.
    Every failure is retried -- a provider's RETRY, and equally a database
    error around the call -- because only the delivery row decides that a
    message will not go. Idempotent (the default): the row fences a second
    run."""

    async def task(self, delivery_id: int) -> str:
        return await deliver_message(delivery_id)
