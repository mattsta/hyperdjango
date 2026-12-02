"""An outbound call's send, as a job on the application's outbound queue.

Its own module so importing :mod:`hyperdjango.outcalls` does not load the job
engine's worker runtime; :func:`~hyperdjango.outcalls.install_outcalls`
resolves the class (registering it) so a pending send is never refused by a
process that has not placed a call yet.
"""

from hyperdjango.jobs.pj import Job
from hyperdjango.outcalls import send_call


class SendOutcall(Job):
    """One attempt of one outbound call (:func:`~hyperdjango.outcalls.send_call`),
    its outcome recorded on the call row. Raises to be retried after the
    queue's backoff; the call row decides when to stop. Idempotent (the
    default): the row's state fences a second run."""

    async def task(self, call_id: int) -> str:
        return await send_call(call_id)
