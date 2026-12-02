"""A job to see the service work.

``services.pyjobby.demo_jobs.EchoJob`` resolves from the repo root, where the
service's processes run, so a producer (or the e2e) can enqueue it and watch a
worker finish it (the service's ``jobs.toml`` names this module in
``[worker] jobs``, the packages its worker may import job classes from):

    client = await JobClient.create()
    job_id = await client.enqueue("services.pyjobby.demo_jobs.EchoJob", message="hi")
    result = await client.wait_for_result(job_id)   # {"echo": {"message": "hi"}}

It logs what it echoes, so its attempt log has a line to read
(``hyper jobs jobs logs ID``, ``GET /api/jobs/{id}/logs``, its page at
``/jobs/{id}``).
"""

from typing import Any

from hyperdjango.jobs.pj import Job


class EchoJob(Job):
    """Finishes at once with the arguments it was given."""

    async def task(self, **kwargs: Any) -> dict[str, Any]:
        self.log.info("echoing {} argument(s)", len(kwargs))
        return {"echo": kwargs}
