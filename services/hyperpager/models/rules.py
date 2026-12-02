"""Routing rule sets: published versions and drafts (plan D23, row F4).

A rule set belongs to one SCOPE of an organization — the organization itself
(``scope_id`` 0), a team, a service, or a person — and is its author's TEXT
(``services.hyperpager.rules``: Lark grammar, typed model, validation).

* :class:`RuleVersion` is an interval ledger (``hyperdjango.intervals``),
  frozen: each published version is a row ``[valid_from, valid_until)`` that
  never changes once written but for its close (and goes only with its
  organization's purge — ``deletable``), so the rules in force at any
  past instant are the row containing it — a past decision explains with the
  rules it was made with (row F7). Its ``digest`` is the canonical content's
  (``rules.codec.digest``).
* :class:`RuleDraft` is the one draft a scope has: text that may not yet
  parse or validate, the version it was edited from (``base_version``, 0 for
  none) so a publish over a newer version is refused, and who saved it.

Both are written only by ``services.hyperpager.rules.store``.
"""

from typing import ClassVar

from hyperdjango.auth.user import User
from hyperdjango.enums import Enum
from hyperdjango.intervals import IntervalLedgerMixin
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model
from hyperdjango.pgtypes import INTEGER_COLUMN_RANGES
from hyperdjango.tenancy import TenantKind, TenantMixin
from services.hyperpager.rules.model import DOCUMENT_MAX_BYTES

RULES_WRITER = "services.hyperpager.rules.store"

DIGEST_LENGTH = 64
NOTE_MAX = 200
VERSION_MAX = INTEGER_COLUMN_RANGES["INTEGER"][1]
"""The version column's ceiling."""


class RuleScope(Enum):
    """Whose rules: the organization's (``scope_id`` 0), a team's, a
    service's, or a person's (``scope_id`` the account)."""

    ORGANIZATION = "organization"
    TEAM = "team"
    SERVICE = "service"
    USER = "user"


class RuleVersion(TenantMixin, IntervalLedgerMixin, TimestampMixin, Model):
    """One published version of a scope's rules."""

    class Meta:
        table = "hp_rule_versions"
        unique_together = [("tenant_id", "scope", "scope_id", "version")]
        write_authority = RULES_WRITER

    class LedgerConfig:
        key = ("tenant_id", "scope", "scope_id")
        frozen = True
        deletable = True  # the organization's purge removes its rule sets

    tenant_kind: ClassVar[TenantKind | None] = TenantKind.ORGANIZATION

    id: int = Field(primary_key=True, auto=True)
    scope: RuleScope = Field()
    scope_id: int = Field(ge=0)
    version: int = Field(ge=1, le=VERSION_MAX)
    text: str = Field(max_length=DOCUMENT_MAX_BYTES)
    digest: str = Field(min_length=DIGEST_LENGTH, max_length=DIGEST_LENGTH)
    published_by: int | None = Field(default=None)
    """The account that published it (a record, not a reference: the row is
    frozen, so it outlives the account)."""
    note: str = Field(default="", max_length=NOTE_MAX)


class RuleDraft(TenantMixin, TimestampMixin, Model):
    """A scope's draft: what its author is working on."""

    class Meta:
        table = "hp_rule_drafts"
        unique_together = [("tenant_id", "scope", "scope_id")]
        write_authority = RULES_WRITER

    tenant_kind: ClassVar[TenantKind | None] = TenantKind.ORGANIZATION

    id: int = Field(primary_key=True, auto=True)
    scope: RuleScope = Field()
    scope_id: int = Field(ge=0)
    text: str = Field(max_length=DOCUMENT_MAX_BYTES)
    base_version: int = Field(default=0, ge=0)
    updated_by: int | None = Field(default=None, foreign_key=User, on_delete="SET NULL")
