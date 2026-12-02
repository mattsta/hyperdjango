"""A one-model app whose DDL PostgreSQL refuses — the fixture `hyper setup` runs.

Fixture for ``scripts/test_ddl_truthfulness.py``. The model declares an index
over a column it does not have, so the ``CREATE INDEX`` is refused with an
undefined-column error while the ``CREATE TABLE`` before it succeeds. That is
the exact shape a schema bug takes in practice: the table appears, the
constraint that was supposed to protect it does not.

Kept as a module rather than generated at run time because ``hyper setup``
imports its ``--app`` target in a subprocess of its own, and the thing under
test is what that command reports.
"""

from hyperdjango import HyperApp
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Index, Model

app = HyperApp()


class RefusedIndex(TimestampMixin, Model):
    class Meta:
        table = "wp11_refused_index"
        indexes = [Index(fields=["column_that_does_not_exist"], name="wp11_bad_idx")]

    id: int = Field(primary_key=True, auto=True)
    label: str = Field(max_length=16, default="v")
