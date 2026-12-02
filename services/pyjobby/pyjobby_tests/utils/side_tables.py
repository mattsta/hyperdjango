"""The application tables the tests write to beside PyJobby's own, as models.

A test that proves a job's side effect happened exactly once needs a table
the job writes to: the effect ledger (``jorb_test_effect``), the step-effect
counter, and the little application tables the guide's examples use. They
are declared here and built through the platform
(:func:`hyperdjango.schema_setup.setup_schema`, what ``hyper setup`` runs)
like every other table, never from a CREATE TABLE string. ``pyjobby_tests/conftest.py`` drops them
before each test, so a fixture creates its own afresh.
"""

from __future__ import annotations

from datetime import datetime

from hyperdjango.database import Database
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field
from hyperdjango.schema_setup import setup_schema


class EffectRow(TimestampMixin):
    """One real execution, labelled by the test that counts it."""

    id: int = Field(primary_key=True, auto=True, big=True)
    tag: str
    job_id: int | None = Field(default=None, db_type="BIGINT")
    label: str
    at: datetime = Field(default="now()")

    class Meta:
        table = "jorb_test_effect"


class StepEffect(TimestampMixin):
    """One execution of a step body (test_invariants)."""

    id: int = Field(primary_key=True, auto=True, big=True)
    job_id: int = Field(db_type="BIGINT")
    at: datetime = Field(default="now()")

    class Meta:
        table = "jorb_step_effects"


class GuidePayment(TimestampMixin):
    """The application table the guide's ``transaction()`` example writes."""

    id: int = Field(primary_key=True, auto=True, big=True)
    order_id: int = Field(db_type="BIGINT")
    cents: int
    at: datetime = Field(default="now()")

    class Meta:
        table = "guide_payment"


class ExampleOrder(TimestampMixin):
    """An order the examples' exactly-once write lands in."""

    id: int = Field(primary_key=True, auto=True, big=True)
    ref: str
    cents: int
    at: datetime = Field(default="now()")

    class Meta:
        table = "example_order"


class ExampleRow(TimestampMixin):
    """One row of a batch the examples import."""

    id: int = Field(primary_key=True, auto=True, big=True)
    batch: str
    sku: str
    units: int
    at: datetime = Field(default="now()")

    class Meta:
        table = "example_row"


async def create_side_tables(database: Database, *models: type[TimestampMixin]) -> None:
    """Build each table as ``hyper setup`` would (created if missing)."""
    await setup_schema(models, db=database)
