"""Chat channels — a Slack or Teams channel a service's incidents post to
(row C13).

An operator registers, per service, a channel's incoming-webhook URL: Slack
(an app's incoming webhook, or a Slack-compatible receiver such as
Mattermost) or Microsoft Teams (a Workflows "post to a channel when a
webhook request is received" URL). Every incident move it names posts a
message there through the platform's outbound calls, with links to
acknowledge or resolve that open HyperPager signed in. The URL is the
channel's credential: it is stored encrypted, never answered, and a call
row keeps only its host.
"""

from typing import ClassVar

from hyperdjango.enums import Enum
from hyperdjango.fields import EncryptedField, create_field
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model
from hyperdjango.tenancy import TenantKind, TenantMixin
from services.hyperpager.models.catalog import PagerService

CHAT_WRITER = "services.hyperpager.chat"
CHAT_NAME_MAX = 64


class ChatKind(Enum):
    """The message shape a channel's webhook takes."""

    SLACK = "slack"
    """Slack incoming webhooks: ``text`` and Block Kit ``blocks``."""
    TEAMS = "teams"
    """Microsoft Teams Workflows webhooks: an Adaptive Card attachment."""


class ChatChannel(TenantMixin, TimestampMixin, Model):
    """One channel a service's incidents post to on some of their moves."""

    class Meta:
        table = "hp_chat_channels"
        write_authority = CHAT_WRITER
        unique_together = [("service_id", "name")]

    tenant_kind: ClassVar[TenantKind | None] = TenantKind.ORGANIZATION

    id: int = Field(primary_key=True, auto=True)
    service_id: int = Field(foreign_key=PagerService, on_delete="CASCADE", index=True)
    name: str = Field(min_length=1, max_length=CHAT_NAME_MAX)
    kind: ChatKind = Field()
    url: str = create_field(EncryptedField(), exclude=True)
    """The incoming-webhook URL — the channel's credential."""
    host: str = Field(default="", max_length=255)
    """The URL's host, the one part of it shown and recorded."""
    event_types: list[str] = Field(default_factory=list)
    """The incident moves it posts on (``pager.incident.triggered`` …)."""
    enabled: bool = Field(default=True)


__all__ = ["CHAT_NAME_MAX", "CHAT_WRITER", "ChatChannel", "ChatKind"]
