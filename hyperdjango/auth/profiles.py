"""An application's own data about a platform account: the profile row.

An account is the platform's :class:`~hyperdjango.auth.user.User` — identity,
credentials, RBAC roles. What an application knows about a person beyond that
(the name a post is signed with, a biography, an avatar, how many tickets an
agent may hold) is a PROFILE: a row of the application's own table keyed by the
account, removed with it. Every service that moved onto platform accounts grew
one, each with its own foreign-key spelling, its own get-or-create, and its own
admin wiring; this module is the one shape.

:class:`ProfileMixin`
    One profile per account: ``user_id`` is a unique, cascading foreign key to
    ``hyper_users``. The mixin brings ``TimestampMixin``.
:class:`AccountProfileMixin`
    One profile per account keyed BY the account: the primary key is the
    account's id, for a model whose other links must be in the account's id
    space (a status timeline the platform guards read by account id). Brings
    ``TimestampMixin``.
:class:`OrgProfileMixin`
    One profile per account PER ORGANIZATION, for a model that is also a
    ``TenantMixin``: ``user_id`` is an indexed cascading foreign key, and the
    model declares its own ``Index(fields=("tenant_id", "user_id"),
    unique=True)``.
:func:`register_profile`
    Names a profile model to the platform: :func:`profile_for` finds it, and
    :func:`profile_inlines` hands it to
    ``HyperAdmin.register_auth_models(user_inlines=profile_inlines())`` so it
    shows inline on the platform's user page.
:func:`profile_for`
    The profile of a request's signed-in account, a ``User``/``SessionUser``,
    or an account id — one query, and created on first use for a
    :class:`ProfileMixin` model (a race between two first uses is settled by
    the unique key). Given a ``Request`` the answer is remembered on it, so a
    handler and the helpers it calls read the row once per request.
"""

from __future__ import annotations

from dataclasses import dataclass

from hyperdjango.admin.fields import InlineConfig
from hyperdjango.auth.user import AnonymousUser, SessionUser, User
from hyperdjango.extensions import Registry
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model
from hyperdjango.request import Request


class ProfileMixin(TimestampMixin):
    """A model that holds one application profile per platform account.

    Usage::

        class AuthorProfile(ProfileMixin, Model):
            class Meta:
                table = "blog_author_profiles"

            id: int = Field(primary_key=True, auto=True)
            display_name: str = Field(default="")

        register_profile(AuthorProfile)
    """

    class Meta:
        abstract = True

    user_id: int = Field(foreign_key=User, on_delete="CASCADE", unique=True)


class AccountProfileMixin(TimestampMixin):
    """A model that holds one profile per platform account, keyed by it.

    The primary key IS the account's id — a one-to-one extension of the
    account rather than a row of its own with a ``user_id`` pointing back. Use
    it when something else keys on the profile's id and must read the
    account's: a :class:`~hyperdjango.timeline.StatusTimelineMixin` records
    events under the model's primary key, and ``Require.not_banned()`` reads
    them by account id, so the two have to be one id::

        class Member(StatusTimelineMixin, AccountProfileMixin, Model):
            class Meta:
                table = "hn_members"

            karma: int = Field(default=0)

        register_profile(Member)
    """

    class Meta:
        abstract = True

    id: int = Field(primary_key=True, foreign_key=User, on_delete="CASCADE")


class OrgProfileMixin(TimestampMixin):
    """A model that holds one profile per platform account per organization.

    Combine with ``TenantMixin`` and declare the per-organization key::

        class MemberProfile(TenantMixin, OrgProfileMixin, Model):
            class Meta:
                table = "ht_member_profiles"
                indexes = [Index(fields=("tenant_id", "user_id"), unique=True)]
    """

    class Meta:
        abstract = True

    user_id: int = Field(foreign_key=User, on_delete="CASCADE", index=True)


@dataclass(frozen=True, slots=True)
class ProfileRegistration:
    """A registered profile model and how the admin shows it."""

    model: type[Model]
    #: Show it inline on the platform user's admin page.
    admin_inline: bool = True
    #: The fields the inline shows; None shows every editable field.
    admin_fields: tuple[str, ...] | None = None

    @property
    def per_organization(self) -> bool:
        return issubclass(self.model, OrgProfileMixin)

    @property
    def account_key(self) -> str:
        """The column holding the account's id."""
        return _account_key(self.model)


def _account_key(model: type[Model]) -> str:
    return "id" if issubclass(model, AccountProfileMixin) else "user_id"


_profiles: Registry[str, ProfileRegistration] = Registry(
    subject="profile model", call="register_profile"
)


def register_profile(
    model: type[Model],
    *,
    admin_inline: bool = True,
    admin_fields: tuple[str, ...] | None = None,
) -> type[Model]:
    """Name ``model`` as a profile of the platform account.

    Duplicate policy: a :class:`~hyperdjango.extensions.Registry` keyed by the
    model's table — the same registration again is a no-op, a different one
    for the same table raises.

    Returns the model, so this also reads as a class decorator.
    """
    if not issubclass(model, (ProfileMixin, AccountProfileMixin, OrgProfileMixin)):
        raise TypeError(
            f"register_profile({model.__name__}): a profile model subclasses "
            f"ProfileMixin (one per account), AccountProfileMixin (one per "
            f"account, keyed by it) or OrgProfileMixin (one per account per "
            f"organization)"
        )
    _profiles.register(
        model._meta.table,
        ProfileRegistration(
            model=model, admin_inline=admin_inline, admin_fields=admin_fields
        ),
    )
    return model


def registered_profiles() -> tuple[ProfileRegistration, ...]:
    """Every registered profile, in registration order."""
    return tuple(_profiles.snapshot().values())


def profile_inlines() -> list[InlineConfig]:
    """The admin inlines of every registered profile shown on the user page.

    For ``HyperAdmin.register_auth_models(user_inlines=...)``, which caps a
    unique-keyed (``ProfileMixin``) inline at its one row. A ``ProfileMixin``
    row is not deleted on its own — it goes with the account — while an
    ``OrgProfileMixin`` row per organization is.
    """
    return [
        InlineConfig(
            model_class=registration.model,
            fields=(
                None
                if registration.admin_fields is None
                else list(registration.admin_fields)
            ),
            fk_field=registration.account_key,
            can_delete=registration.per_organization,
        )
        for registration in registered_profiles()
        if registration.admin_inline
    ]


def _the_profile_model() -> type[Model]:
    registrations = [r for r in registered_profiles() if not r.per_organization]
    if len(registrations) != 1:
        raise LookupError(
            f"profile_for() without a model needs exactly one registered "
            f"ProfileMixin model; {len(registrations)} are registered — pass "
            f"model="
        )
    return registrations[0].model


type ProfileSubject = Request | User | SessionUser | AnonymousUser | int


def _account_id(subject: ProfileSubject) -> int | None:
    if isinstance(subject, int):
        return subject
    if isinstance(subject, Request):
        user = subject.user
        return None if user is None else user.id
    return subject.id


async def profile_for[P: "Model"](
    subject: ProfileSubject, model: type[P] | None = None
) -> P | None:
    """The profile of ``subject``'s account, or None when there is no account.

    ``subject`` is a request (its signed-in account; the answer is remembered
    on the request, so a second call in the same request costs nothing), a
    user object, or an account id. ``model`` defaults to the one registered
    :class:`ProfileMixin` model.

    A :class:`ProfileMixin` or :class:`AccountProfileMixin` profile is created
    (with the model's defaults) the first time it is asked for, so every
    account has one. An
    :class:`OrgProfileMixin` profile is looked up in the active organization's
    scope and is None when the account has no profile there: joining an
    organization is where one is created.
    """
    target = model if model is not None else _the_profile_model()
    user_id = _account_id(subject)
    if user_id is None:
        return None
    cache: dict[type[Model], Model] | None = None
    if isinstance(subject, Request):
        cache = subject._profiles
        if cache is not None:
            held = cache.get(target)
            if held is not None:
                return held
    key = {_account_key(target): user_id}
    if issubclass(target, (ProfileMixin, AccountProfileMixin)):
        profile, _created = await target.objects.get_or_create(**key)
    else:
        profile = await target.objects.filter(**key).first()
    if isinstance(subject, Request) and profile is not None:
        if cache is None:
            cache = {}
            subject._profiles = cache
        cache[target] = profile
    return profile
