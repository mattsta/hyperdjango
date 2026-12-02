"""
Example Jobs Demonstrating Pyjobby Improvements

These examples show how to use the new features:
- Custom timeouts
- Retry logic
- Error handling
- Job recovery
"""

import asyncio
import json

from hyperdjango.clock import unix_time
from hyperdjango.jobs.client import JobClient
from hyperdjango.jobs.pj import Job
from hyperdjango.outbound import OutboundFailed, request
from hyperdjango.webhooks import TargetPolicy


class BasicJob(Job):
    """Simple job that always succeeds"""

    def task(self, message: str = "Hello World"):
        print(f"Processing: {message}")
        return {"status": "success", "message": message}


class FailingJob(Job):
    """Job that fails to demonstrate retry mechanism"""

    def task(self, fail_count: int = 1):
        current_attempt = self.job.get("error_count", 0) + 1

        if current_attempt <= fail_count:
            raise Exception(
                f"Intentional failure (attempt {current_attempt}/{fail_count})"
            )

        return {"status": "success", "attempts": current_attempt}


class TimeoutJob(Job):
    """Job with custom timeout (5 seconds)"""

    timeout_seconds = 5  # Override default timeout

    async def task(self, sleep_duration: int = 10):
        print(f"Starting long operation ({sleep_duration}s)...")
        await asyncio.sleep(sleep_duration)
        return {"status": "completed"}


class LongRunningJob(Job):
    """Job with extended timeout for legitimate long operations"""

    timeout_seconds = 7200  # 2 hours

    async def task(self, data_size: int):
        print(f"Processing large dataset ({data_size} items)...")
        # Simulate long operation
        for i in range(data_size):
            await asyncio.sleep(0.1)
            if i % 100 == 0:
                print(f"Progress: {i}/{data_size}")

        return {"status": "completed", "items_processed": data_size}


class RetryableAPICall(Job):
    """Job that demonstrates smart retry logic"""

    timeout_seconds = 30

    async def task(self, url: str, retry_on_failure: bool = True):
        """Make API call with automatic retry on transient failures"""

        # The platform's outbound HTTP: the target judged against a policy
        # (https, public addresses -- the production default), the whole
        # exchange under one deadline, the body bounded.
        try:
            response = await request(
                "GET", url, policy=TargetPolicy(), max_bytes=1 << 20, timeout_seconds=25
            )
        except OutboundFailed as e:
            # Refused, unresolved, connect, TLS, timeout: retryable
            raise Exception(f"Network error: {e}")

        if response.status >= 500:
            # Server error - retryable
            raise Exception(f"Server error {response.status} - will retry")
        if response.status == 429:
            # Rate limited - retryable
            raise Exception("Rate limited - will retry with backoff")
        if response.status >= 400:
            # Client error - not retryable
            return {
                "status": "error",
                "code": response.status,
                "message": "Client error (not retried)",
            }
        return {"status": "success", "data": json.loads(response.body)}


class ConditionalRetryJob(Job):
    """Job that decides whether to retry based on error type"""

    async def task(self, operation: str):
        if operation == "transient_failure":
            # This will retry
            raise Exception("Temporary issue - safe to retry")

        elif operation == "permanent_failure":
            # This should not retry - override rescheduleBackoff
            raise ValueError("Permanent issue - do not retry")

        elif operation == "success":
            return {"status": "success"}

    async def rescheduleBackoff(self, attempt=None):
        """Custom retry logic"""
        # Check if error is permanent
        if attempt is not None and attempt > 0:
            # For demo: don't retry ValueError
            # In real code, you'd inspect the exception type
            pass

        return await super().rescheduleBackoff(attempt)


class StreamingJob(Job):
    """Async generator job that streams results"""

    timeout_seconds = 300  # 5 minutes

    async def task(self, num_items: int = 10):
        """Process items and yield results as they complete"""
        for i in range(num_items):
            await asyncio.sleep(0.5)  # Simulate processing
            yield {"item": i, "status": "processed", "timestamp": unix_time()}


class DatabaseTransactionJob(Job):
    """Job whose database writes and checkpoint are one commit.

    ``self.transaction(name, fn, ...)`` hands ``fn`` the worker's platform
    ``Database`` with a transaction open; the step's checkpoint is written in
    the same transaction, so a crash anywhere rolls back both and a retry
    writes again exactly once (docs/writing-jobs.md, ``transaction()``).
    """

    async def task(self, user_id: int, amount: float):
        """Transfer funds with atomic transaction"""
        return await self.transaction("transfer", self.transfer, user_id, amount)

    async def transfer(self, conn, user_id: int, amount: float):
        # Debit source
        await conn.execute(
            "UPDATE accounts SET balance = balance - $1 WHERE user_id = $2",
            amount,
            user_id,
        )
        # Credit destination
        await conn.execute(
            "UPDATE accounts SET balance = balance + $1 WHERE user_id = $2",
            amount,
            user_id + 1,
        )
        # Log transaction
        tx_id = await conn.query_val(
            "INSERT INTO transactions (from_user, to_user, amount) "
            "VALUES ($1, $2, $3) RETURNING id",
            user_id,
            user_id + 1,
            amount,
        )
        return {"status": "success", "transaction_id": tx_id}


class CachedResourceJob(Job):
    """Job that uses worker-local cache for expensive resources"""

    async def task(self, api_key: str, endpoint: str):
        """Make an API call with per-worker state built once and reused"""

        # self.s.cache is the WORKER's dict: build what is expensive or
        # repeated once per worker, not once per job (here, the target policy
        # and the request headers).
        if "api" not in self.s.cache:
            self.s.cache["api"] = (
                TargetPolicy(),
                (("Authorization", f"Bearer {api_key}"),),
            )
            print("Built the API settings (cached for this worker)")

        policy, headers = self.s.cache["api"]
        response = await request(
            "GET",
            endpoint,
            policy=policy,
            headers=headers,
            max_bytes=1 << 20,
            timeout_seconds=25,
        )
        return {"status": "success", "data": json.loads(response.body)}


# Example job submission functions -- through the platform client
# (``async with await JobClient.create() as client:``), which validates what
# it writes and answers the job id.


async def submit_basic_job(client: JobClient) -> int:
    """Submit a simple job"""
    job_id = await client.enqueue(
        "examples.jobs.example_jobs.BasicJob", message="Hello from pyjobby!"
    )
    print(f"Submitted job {job_id}")
    return job_id


async def submit_failing_job(client: JobClient, fail_count: int = 3) -> int:
    """Submit a job that will fail and retry"""
    job_id = await client.enqueue(
        "examples.jobs.example_jobs.FailingJob", fail_count=fail_count
    )
    print(f"Submitted failing job {job_id} (will fail {fail_count} times then succeed)")
    return job_id


async def submit_timeout_job(client: JobClient) -> int:
    """Submit a job that will timeout"""
    # sleep_duration 10 against the class's 5 s timeout: it times out, retries
    job_id = await client.enqueue(
        "examples.jobs.example_jobs.TimeoutJob", sleep_duration=10
    )
    print(f"Submitted timeout job {job_id} (will timeout and retry)")
    return job_id


if __name__ == "__main__":
    print("""
Example Jobs for Pyjobby

To use these jobs:

1. Start workers (from the repository root, so `examples.jobs.example_jobs`
   is importable):
   hyper jobs worker --workers 2 --sys-path .

2. Submit jobs with the submit_* functions above, each given a JobClient:
   async with await JobClient.create() as client:
       await submit_basic_job(client)

3. Monitor job execution:
   hyper jobs jobs list

Features demonstrated:
- BasicJob: Simple synchronous job
- FailingJob: Demonstrates retry mechanism
- TimeoutJob: Custom timeout handling
- LongRunningJob: Extended timeout for legitimate long operations
- RetryableAPICall: Smart retry logic for API calls
- StreamingJob: Async generator with streaming results
- DatabaseTransactionJob: Atomic database operations
- CachedResourceJob: Worker-local resource caching
    """)


# ============================================================================
# DXE: Durable Execution Engine examples
# ============================================================================


class DurablePipelineJob(Job):
    """A multi-step workflow with checkpointed steps.

    If this job crashes at any point (worker death, host loss, exception),
    the retry resumes from the failed step — completed steps return their
    recorded outputs without re-executing. Step outputs must be
    JSON-serializable and the step SEQUENCE must be deterministic (vary
    behavior inside a step, not which steps run).
    """

    async def task(self, order_id: int):
        order = await self.step("load-order", self._load_order, order_id)
        charge = await self.step("charge-card", self._charge, order)
        await self.step("send-receipt", self._send_receipt, order, charge)
        return {"order": order_id, "charge_id": charge["id"]}

    async def _load_order(self, order_id: int):
        return {"id": order_id, "amount_cents": 4200}

    async def _charge(self, order):
        # this side effect happens EXACTLY once across all retries,
        # because a completed step never re-executes
        return {"id": f"ch_{order['id']}", "amount": order["amount_cents"]}

    async def _send_receipt(self, order, charge):
        print(f"receipt for order {order['id']}: charge {charge['id']}")
        return True


class DripCampaignJob(Job):
    """Durable sleep: waits hold NO worker and survive restarts."""

    async def task(self, user_id: int):
        await self.step("send-welcome", lambda: f"welcome -> {user_id}")
        await self.sleep(3 * 24 * 3600)  # three days, in the database
        await self.step("send-tips", lambda: f"tips -> {user_id}")
        await self.sleep(4 * 24 * 3600)
        await self.step("send-follow-up", lambda: f"follow-up -> {user_id}")
        return "campaign-complete"


class ProgressReportingJob(Job):
    """Publish progress events that clients can read/await:

    value = await client.get_event(job_id, "progress")
    """

    async def task(self, items: int = 1000):
        for done in range(0, items, 100):
            if self.cancelled:  # cooperative cancellation check
                return {"stopped_at": done}
            await self.set_event("progress", {"done": done, "total": items})
            await asyncio.sleep(0.01)  # ... real work here ...
        await self.set_event("progress", {"done": items, "total": items})
        return {"processed": items}


class CoordinatorJob(Job):
    """Durable messaging: coordinate with another running job."""

    async def task(self, worker_job_id: int):
        # exactly-once send (it is a checkpointed step under the hood)
        await self.send(worker_job_id, {"cmd": "start-phase-2"}, topic="control")
        reply = await self.recv(topic="control-replies", timeout_seconds=300)
        return {"reply": reply}
