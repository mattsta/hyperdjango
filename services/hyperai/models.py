"""The HyperAI domain: conversations and messages.

Two models, and not one of them carries an owner column the application has
to remember to filter on. Conversations and messages are ``TenantMixin`` rows,
so the organization the request resolved to is injected into every query and
forced onto every save; a conversation from another organization is not
"checked and refused", it is not in the result set at all. ``created_by_user_id``
records which member wrote a row, which is what the personal chat views filter
on — a product rule about whose conversations you see, layered on top of the
isolation rather than standing in for it.

The organization's API key is the platform's ``hyperdjango.orgs.keys.OrgAPIKey``:
this service declares no key model of its own. ``OrgAPIKeyAuth`` — installed by
``install_organizations`` — verifies a key and turns it into the request's
principal, and ``OrgService`` mints and revokes them.

There is no user table here and no usage table: accounts are the framework
``User``, and usage is metered events (``services.hyperai.metering``), priced
on demand by the price list beside the meter.

Usage:
    from services.hyperai.models import Conversation, Message

    # Inside a request, already scoped to the caller's organization:
    conv = await Conversation.objects.create(created_by_user_id=user.id)
    history = await Message.objects.filter(conversation_id=conv.id).all()
"""

from hyperdjango.auth.user import User
from hyperdjango.enums import Enum
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model
from hyperdjango.public_id import IDMixin, IDMode
from hyperdjango.tenancy import TenantMixin


class MessageRole(Enum):
    """Who said it."""

    USER = "user"
    ASSISTANT = "assistant"
    SYSTEM = "system"


class Conversation(TenantMixin, IDMixin, TimestampMixin, Model):
    """A chat thread owned by an organization and started by one of its members.

    The opaque external id keeps thread ids unguessable in URLs; it is not an
    authorization mechanism and is not asked to be one — the tenant scope is.
    """

    class Meta:
        table = "ai_conversations"

    class IDConfig:
        mode = IDMode.SIGNED
        alphabet = "gf783jV2vxJW6ChM95wcPqmrRXQpHFG4"
        offset = 5000

    id: int = Field(primary_key=True, auto=True)
    created_by_user_id: int = Field(foreign_key=User, on_delete="CASCADE", index=True)
    title: str = Field(default="New Chat")
    model_name: str = Field(default="hyper-4")
    system_prompt: str = Field(default="You are a helpful AI assistant.")


class Message(TenantMixin, TimestampMixin, Model):
    """One turn in a conversation, scoped to the same organization as its thread."""

    class Meta:
        table = "ai_messages"

    id: int = Field(primary_key=True, auto=True)
    conversation_id: int = Field(foreign_key=Conversation, index=True)
    role: MessageRole = Field()
    content: str = Field()
    token_count: int = Field(default=0)
