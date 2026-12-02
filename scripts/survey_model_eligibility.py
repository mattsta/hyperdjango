#!/usr/bin/env python3
"""
How many of a real application's models reach the ultra-fast construction path?

The synthetic workloads in `profile_construction_cprofile.py` answer "does this
field shape qualify"; this answers "how much of a shipped application does",
which is the number that actually moves when an eligibility lever lands. It
imports a service's models module, walks every concrete Model subclass, and
reports the count plus, for each class that misses, exactly which fields hold
it off — so the next lever is chosen from evidence rather than from a guess.

Usage:
    uv run python scripts/survey_model_eligibility.py                # all apps
    uv run python scripts/survey_model_eligibility.py hypernews      # one app
    uv run python scripts/survey_model_eligibility.py --verbose      # per class
"""

import importlib.util
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from hyperdjango.models import Model

REPO = Path(__file__).resolve().parent.parent
SERVICES = REPO / "services"

# The modules worth surveying: apps with enough models that the count means
# something, plus the two the eligibility work is measured against.
DEFAULT_APPS: tuple[str, ...] = (
    "hypernews",
    "bookstore_api",
    "hyperticket",
    "content_hub",
    "multi_tenant",
    "task_queue",
    "blog_platform",
    "metering_api",
    # Declares a VectorField, whose annotation is `list[float]` — the one
    # parameterised-collection column in the bundled services, and the reason
    # this app is worth surveying despite having few models.
    "semantic_search",
)


@dataclass(frozen=True, slots=True)
class ClassVerdict:
    """One model class's construction-path standing."""

    name: str
    ultra_fast: bool
    full_native: bool
    demoting_fields: tuple[str, ...]
    has_custom_validators: bool
    needs_post_init: bool

    @property
    def why(self) -> str:
        if self.ultra_fast:
            return "all fields compile to native constraints"
        if self.demoting_fields:
            return "fields off the native path: " + ", ".join(self.demoting_fields)
        if self.has_custom_validators:
            return "custom validators"
        if self.needs_post_init:
            return "private attrs or model_post_init override"
        return "no native field specs"


@dataclass(slots=True)
class AppVerdict:
    """One application's models, counted."""

    app: str
    classes: list[ClassVerdict] = field(default_factory=list)

    @property
    def eligible(self) -> int:
        return sum(1 for c in self.classes if c.ultra_fast)

    @property
    def total(self) -> int:
        return len(self.classes)

    @property
    def demoting_field_types(self) -> Counter[str]:
        """Which field NAMES hold classes off the path, most common first."""
        counter: Counter[str] = Counter()
        for verdict in self.classes:
            if not verdict.ultra_fast:
                counter.update(verdict.demoting_fields)
        return counter


def _model_subclasses(module) -> list[type[Model]]:
    """Concrete Model subclasses reachable from this module.

    Abstract models and mixins are excluded: they are never constructed, so
    their eligibility is not a number anyone experiences. Re-exports are kept,
    because a service whose `models` package gathers its classes from submodules
    holds every one of them under a different `__module__` — filtering on that
    would report such a service as having no models at all. Duplicates are
    removed by identity instead.
    """
    found: list[type[Model]] = []
    seen: set[int] = set()
    for value in vars(module).values():
        if not isinstance(value, type) or not issubclass(value, Model):
            continue
        # `Model` itself is re-exported by most services and carries no _meta,
        # because the metaclass builds one only for a subclass that declares
        # fields. It is the base, not a model anyone constructs.
        if value is Model or id(value) in seen:
            continue
        if value._meta.abstract:
            continue
        seen.add(id(value))
        found.append(value)
    return found


def _load(app: str, app_dir: Path, stem: str):
    """Load one service's module under a name unique to that service.

    Every service names its module `models` or `app`, so plain
    `import_module("models")` hands back whichever service was surveyed first —
    and the survey then reports that one's numbers under every app's name. A
    file-location spec with an app-qualified module name keeps them apart. The
    app directory goes on `sys.path` because a service's modules import each
    other by bare name.
    """
    # A service names its models either as one module or as a package that
    # gathers them; both spellings are loaded the same way, with the package's
    # __init__ standing in for the module file.
    path = app_dir / f"{stem}.py"
    if not path.is_file():
        package_init = app_dir / stem / "__init__.py"
        if not package_init.is_file():
            return None
        path = package_init
    if str(app_dir) not in sys.path:
        sys.path.insert(0, str(app_dir))
    spec = importlib.util.spec_from_file_location(f"_survey_{app}_{stem}", path)
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def survey(app: str) -> AppVerdict | None:
    """Import an app's models and read the flags the metaclass stamped."""
    app_dir = SERVICES / app
    if not app_dir.is_dir():
        print(f"  (no such service: {app})")
        return None
    for candidate in ("models", "app"):
        try:
            module = _load(app, app_dir, candidate)
        except Exception as exc:  # noqa: BLE001 - report and move on
            print(f"  ({app}.{candidate} did not import: {type(exc).__name__}: {exc})")
            continue
        if module is None:
            continue
        classes = _model_subclasses(module)
        if not classes:
            continue
        verdict = AppVerdict(app=app)
        for cls in classes:
            nested = cls.__dhi_nested_field_specs__ or ()
            verdict.classes.append(
                ClassVerdict(
                    name=cls.__name__,
                    ultra_fast=cls.__dhi_use_ultra_fast__,
                    full_native=cls.__dhi_full_native__,
                    demoting_fields=tuple(spec[0] for spec in nested),
                    has_custom_validators=cls.__dhi_has_custom_validators__,
                    needs_post_init=cls.__dhi_needs_post_init__,
                )
            )
        return verdict
    print(f"  ({app}: found no module defining models)")
    return None


def main() -> int:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    verbose = "--verbose" in sys.argv[1:]
    apps = tuple(args) if args else DEFAULT_APPS

    print("\n=== Construction-path eligibility across shipped applications ===\n")
    total_eligible = 0
    total_classes = 0
    all_demoting: Counter[str] = Counter()

    for app in apps:
        verdict = survey(app)
        if verdict is None:
            continue
        total_eligible += verdict.eligible
        total_classes += verdict.total
        all_demoting.update(verdict.demoting_field_types)
        pct = 100.0 * verdict.eligible / verdict.total if verdict.total else 0.0
        print(
            f"  {app:<16} {verdict.eligible:>3}/{verdict.total:<3} ultra-fast  ({pct:5.1f}%)"
        )
        if verbose:
            for c in verdict.classes:
                mark = "ok " if c.ultra_fast else "-- "
                print(f"      {mark}{c.name:<28} {c.why}")
        elif verdict.eligible < verdict.total:
            for c in verdict.classes:
                if not c.ultra_fast:
                    print(f"      -- {c.name:<28} {c.why}")

    pct = 100.0 * total_eligible / total_classes if total_classes else 0.0
    print(
        f"\n  {'TOTAL':<16} {total_eligible:>3}/{total_classes:<3} ultra-fast  ({pct:5.1f}%)"
    )
    if all_demoting:
        print("\n  Fields holding classes off the path, most common first:")
        for name, count in all_demoting.most_common(20):
            print(f"      {count:>3}x  {name}")
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
