"""
Saved view model — per-member or shared filtered ticket views.
"""

from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model
from hyperdjango.tenancy import TenantMixin
from hyperdjango.types import JSONValue


class SavedView(TenantMixin, TimestampMixin, Model):
    """Saved filter/sort preset for the ticket list.

    owner_user_id=0 means a shared view, visible to every agent in the org.
    """

    class Meta:
        table = "ht_saved_views"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field()
    owner_user_id: int = Field(default=0)  # member user id (0 = shared)
    # The filter the view applies: {"state": "open", ...}.
    filter_criteria: dict[str, JSONValue] = Field(default_factory=dict)
    sort_order: str = Field(default="-created_at")
    is_default: bool = Field(default=False)
    columns: list[str] = Field(default_factory=list)  # visible column names
