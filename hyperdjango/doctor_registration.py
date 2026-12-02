"""What a doctor check registration is, in a module the doctor's checks do not import.

The doctor's check modules import the application (``hyperdjango.app``) to ask
it questions, so the application cannot import ``hyperdjango.doctor`` — the
package imports every check module when it loads. What the application needs
to HOLD a check it registers on itself (``@app.doctor_check``) is only the
record, the category names it must stay out of and the duplicate policy, and
those live here. ``hyperdjango.doctor._registry`` takes them from this module,
so the platform's registry and an application's hold the same record and read
the same category table.

An application's checks
-----------------------
A bundled service is not a distribution: nothing installs it, so it cannot
declare a ``hyperdjango.doctor`` entry point. It registers its checks on the
application object instead::

    app = HyperApp(title="Marketplace")

    @app.doctor_check("marketplace", "finalize_backlog")
    def finalize_backlog(ctx: DoctorContext) -> list[CheckResult]:
        ...

and ``hyper doctor --app services.marketplace.app:app`` runs them beside the
platform's. Without ``--app`` they do not exist: they are the application's,
and only the command that names the application asks it for them.

Categories stay bounded. An application's checks go in categories of its own
naming — a lowercase identifier of at most :data:`APP_CATEGORY_MAX_LEN`
characters, never one of the platform's (:data:`CATEGORY_NAMES`), and at most
:data:`APP_CATEGORIES_MAX` of them per application — so a report's platform
sections always say only what the platform found, and ``--ci``'s security gate
is decided by the platform's security checks alone.
"""

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from hyperdjango.extensions import Registry, require_sync_callable
from hyperdjango.immortal_compat import immortal

if TYPE_CHECKING:
    from hyperdjango.doctor._registry import CheckResult, DoctorContext


type CheckFunc = Callable[[DoctorContext], list[CheckResult]]


@dataclass(frozen=True, slots=True)
class RegisteredCheck:
    """A check function registered via ``@doctor_check`` or ``@app.doctor_check``.

    Carries its own category, because a registry is keyed by the qualified
    check name rather than nested under the category: one flat map is what the
    shared registration primitive is, and the category is a property of the
    check, not the shape of the table.
    """

    func: CheckFunc
    name: str
    category: str
    order: int = 100


# Category display names
CATEGORY_NAMES: frozendict[str, str] = frozendict(
    {
        "extensions": "Extensions",
        "build": "Build Health",
        "python": "Python Environment",
        "database": "Database Connectivity",
        "perf": "Performance Readiness",
        "config": "Configuration",
        "filesystem": "File System",
        "security": "Security",
        "observability": "Observability",
        "orgs": "Organizations",
        "billing": "Billing",
        "messaging": "Messaging",
        "deadlines": "Deadlines",
    }
)

# Category execution order. "extensions" leads: when a plugin failed to load,
# that is the first thing an operator needs, because every finding below it is
# then incomplete by an unknown amount.
CATEGORY_ORDER: list[str] = [
    "extensions",
    "build",
    "python",
    "database",
    "perf",
    "config",
    "filesystem",
    "security",
    "observability",
    "orgs",
    "billing",
    "messaging",
    "deadlines",
]

#: The most categories one application's checks may name.
APP_CATEGORIES_MAX = 4
#: The longest category name an application may give.
APP_CATEGORY_MAX_LEN = 32
_APP_CATEGORY_RE = immortal(re.compile(r"\A[a-z][a-z0-9_]*\Z"))


def check_key(category: str, name: str) -> str:
    """How a check is named in a registry and in a conflict message."""
    return f"{category}.{name}"


def validate_app_category(category: str) -> str:
    """``category`` if an application may register checks under it, else a
    ``ValueError`` saying which rule it breaks."""
    if not isinstance(category, str) or not _APP_CATEGORY_RE.match(category):
        raise ValueError(
            f"HyperApp.doctor_check: category {category!r} is not a lowercase "
            f"identifier (letters, digits, underscores, starting with a letter)"
        )
    if len(category) > APP_CATEGORY_MAX_LEN:
        raise ValueError(
            f"HyperApp.doctor_check: category {category!r} is longer than "
            f"{APP_CATEGORY_MAX_LEN} characters"
        )
    if category in CATEGORY_NAMES:
        raise ValueError(
            f"HyperApp.doctor_check: category {category!r} is the platform's; an "
            f"application reports under a category of its own naming, so the "
            f"platform's sections say only what the platform found"
        )
    return category


@dataclass(slots=True)
class AppDoctorChecks:
    """The doctor checks one application registered on itself.

    Same duplicate policy as the platform's registry, applied to the qualified
    name ``"<category>.<name>"``: the same function under the same name is a
    no-op, a different one raises naming both, ``replace=True`` takes the name
    over. Registered while the application is built, before anything serves.
    """

    _registry: Registry[str, RegisteredCheck] = field(
        default_factory=lambda: Registry(
            subject="application doctor check", call="HyperApp.doctor_check"
        )
    )

    def register(
        self,
        category: str,
        name: str,
        func: CheckFunc,
        *,
        order: int = 100,
        replace: bool = False,
    ) -> CheckFunc:
        """Bind ``func`` as the check ``category.name``; returns ``func``."""
        validate_app_category(category)
        if not isinstance(name, str) or not name:
            raise ValueError(
                f"HyperApp.doctor_check: a check name is a non-empty string, got "
                f"{name!r}"
            )
        require_sync_callable(func, owner="HyperApp.doctor_check", param="func")
        present = self.categories()
        if category not in present and len(present) >= APP_CATEGORIES_MAX:
            raise ValueError(
                f"HyperApp.doctor_check: category {category!r} would be this "
                f"application's {len(present) + 1}th; at most {APP_CATEGORIES_MAX} "
                f"({', '.join(present)}) — group its checks under fewer"
            )
        self._registry.register(
            check_key(category, name),
            RegisteredCheck(func=func, name=name, category=category, order=order),
            replace=replace,
        )
        return func

    def snapshot(self) -> Mapping[str, RegisteredCheck]:
        """Every check, keyed by ``"<category>.<name>"`` (read-only)."""
        return self._registry.snapshot()

    def categories(self) -> list[str]:
        """The categories this application's checks name, in registration order."""
        return list(dict.fromkeys(c.category for c in self.snapshot().values()))
