"""A webhook delivery attempt, as a job on the application's webhook queue.

Its own module so importing :mod:`hyperdjango.webhooks` does not load the job
engine's worker runtime; :func:`~hyperdjango.webhooks.install_webhooks`
resolves the class (registering it) so a pending attempt is never refused by
a process that has not emitted yet.
"""

from hyperdjango.jobs.pj import Job
from hyperdjango.types import JSONValue
from hyperdjango.webhooks import attempt_delivery

#: Attempts of the delivery JOB (not of the HTTP delivery, which records its
#: own outcomes and schedules its own retries): a job raises only on a
#: database or programming failure, retried three times after the first.
ATTEMPT_JOB_ATTEMPTS = 4
#: Seconds before such a job's first retry.
ATTEMPT_JOB_RETRY_DELAY_SECONDS = 5


class AttemptDelivery(Job):
    """Make attempt ``attempt`` of ``delivery_id``'s redelivery ``generation``
    (:func:`~hyperdjango.webhooks.attempt_delivery`). Safe to run again: the
    lease and the attempt number fence it, so it is idempotent (the
    default)."""

    async def task(
        self, delivery_id: int, attempt: int, generation: int
    ) -> dict[str, JSONValue]:
        return await attempt_delivery(delivery_id, attempt, generation)
