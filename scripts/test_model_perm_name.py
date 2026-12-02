# hyper-test: unit
"""A model's default permissions have one name, whoever asks.

What was wrong. HyperAdmin checked ``<action>_<registration slug>`` and the
REST ``ModelPermission`` ``<action>_<table>``: a group granted the
permissions a seed creates (``change_book``) could edit a book in the admin
and was refused the same edit over REST (``change_bk_books``), and a model a
panel registered under another slug was checked under that slug.

What the fix is. ``auth.permissions.model_perm_name(model)`` — the model's
``Meta.permission_name`` when it declares one, else its class name
lowercased — is read by both. The platform models whose permissions were
seeded under their admin slug declare it (``User`` → ``users``,
``ObjectPermission`` → ``object-permissions`` …), so that data keeps its
meaning.

What this proves: the default is the class name; a declared name wins; a
proxy or single-table child carries its table owner's name (decided once, by
the class that owns the table); the
auth models declare the names their seeded data uses; a panel that registers
a model under a custom slug asks for the model's name, not the slug.

Peak RSS: about 90 MB.
"""

from hyperdjango import HyperApp
from hyperdjango.admin import HyperAdmin
from hyperdjango.auth.permissions import model_perm_codename, model_perm_name
from hyperdjango.auth.user import Group, ObjectPermission, User
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model
from hyperdjango.testkit import check, finish, run_main

_KEY = "model-perm-name-test-key-0123456789abcdefghij"


class PermBook(TimestampMixin, Model):
    class Meta:
        table = "perm_name_books"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field()


class PermNamed(TimestampMixin, Model):
    class Meta:
        table = "perm_name_named"
        permission_name = "catalogue"

    id: int = Field(primary_key=True, auto=True)


class PermBookProxy(PermBook):
    class Meta:
        proxy = True


class PermShelf(TimestampMixin, Model):
    class Meta:
        table = "perm_name_shelves"

    id: int = Field(primary_key=True, auto=True)
    type: str = Field(default="shelf")


class PermWallShelf(PermShelf):
    class Meta:
        sti = True
        sti_type = "wall"

    width: int = Field(default=0)


class PermNamedProxy(PermNamed):
    class Meta:
        proxy = True


class _Request:
    """What the admin's permission lookup reads off a request."""

    def __init__(self, permissions: frozenset[str]) -> None:
        self._admin_user = {
            "user_id": 2,
            "username": "editor",
            "is_staff": True,
            "is_superuser": False,
            "_permissions": permissions,
        }


def test_the_rule() -> None:
    print("\n── model_perm_name ──")
    check("the default is the class name", model_perm_name(PermBook) == "permbook")
    check(
        "a declared name wins",
        model_perm_codename(PermNamed, "change") == "change_catalogue",
    )
    check(
        "the auth models keep the names their seeded data uses",
        (
            model_perm_name(User),
            model_perm_name(Group),
            model_perm_name(ObjectPermission),
        )
        == ("users", "groups", "object-permissions"),
    )
    # The rows of one table answer to one name, whichever class reads them.
    check(
        "a proxy carries its owner's name",
        model_perm_name(PermBookProxy) == "permbook",
        model_perm_name(PermBookProxy),
    )
    check(
        "a proxy carries its owner's declared name",
        model_perm_name(PermNamedProxy) == "catalogue",
        model_perm_name(PermNamedProxy),
    )
    check(
        "a single-table child carries its owner's name",
        model_perm_name(PermWallShelf) == "permshelf",
        model_perm_name(PermWallShelf),
    )


def test_a_custom_slug_asks_for_the_models_name() -> None:
    print("\n── a panel under a custom slug ──")
    admin = HyperAdmin(HyperApp(title="perm-name"), secret_key=_KEY)
    admin.register(PermBook, slug="books-shelf")
    config = admin.model_configs[0]
    perms = admin._get_model_perms(
        config, _Request(frozenset({"view_permbook", "change_permbook"}))
    )
    check(
        "the slug is not the permission name: view/change by the model's name",
        perms["can_view"] and perms["can_change"] and not perms["can_delete"],
        str(perms),
    )


def main() -> int:
    test_the_rule()
    test_a_custom_slug_asks_for_the_models_name()
    return finish()


if __name__ == "__main__":
    run_main(main)
