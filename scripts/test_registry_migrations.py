"""The registries that were still hand-rolled now answer the one policy.

`hyperdjango.extensions.Registry` is the platform's single answer to "what
happens when a name is registered twice" — the same value is a no-op, a
different value raises naming both sides, and `replace=True` is how a caller
says it meant to take the name over. A first round moved eight named
authorities onto it. The ones covered here were left behind because they sat
in directories that were being changed at the same time, so each kept its own
hand-written answer: a bare list guarded by a membership test, a category-keyed
dict of appended checks, a plan map that raised even when the SAME plan was
registered again and offered no way to override one deliberately.

Each of those answers was different from the others and none of them said so,
which is the whole cost the primitive exists to remove. This file asserts the
policy through the live objects — what a second registration actually does —
so a registry quietly reverted to a plain list or dict fails here rather than
at the incident.

Run: uv run hyper-test registry_migrations
"""

# hyper-test: unit

from hyperdjango.auth.sessions import (
    _SESSION_ENRICHERS,
    register_session_enricher,
    unregister_session_enricher,
)
from hyperdjango.doctor._registry import (
    CheckResult,
    CheckStatus,
    DoctorContext,
    doctor_check,
    get_all_categories,
    get_checks,
)
from hyperdjango.doctor._registry import _registry as _doctor_registry
from hyperdjango.extensions import Registry
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model
from hyperdjango.orgs.plans import Plan, PlanRegistry
from hyperdjango.query_cache import DependencyTracker, QueryCacheManager
from hyperdjango.tasks import TaskQueue, task
from hyperdjango.telemetry.metrics import _run_samplers, _samplers, register_sampler
from hyperdjango.testkit import check, finish, run_main


class K3rAuthor(TimestampMixin, Model):
    """A target table, so a dependency registration has something to point at."""

    class Meta:
        table = "k3r_registry_authors"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(max_length=100)


class K3rBook(TimestampMixin, Model):
    """A model with one foreign key, which is what `register_model` reads."""

    class Meta:
        table = "k3r_registry_books"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(max_length=200)
    author_id: int = Field(foreign_key=K3rAuthor)


def _refusal(call, *args, **kwargs) -> str:
    """The message a registration refusal carries, or "" if it was accepted."""
    try:
        call(*args, **kwargs)
    except ValueError as exc:
        return str(exc)
    return ""


def _type_refusal(call, *args, **kwargs) -> str:
    """The message a wrong-kind-of-callable refusal carries, or ""."""
    try:
        call(*args, **kwargs)
    except TypeError as exc:
        return str(exc)
    return ""


# ── telemetry samplers ──────────────────────────────────────────────────────
#
# Save/restore goes through `register_sampler` and `clear()`, which every shape
# this registry has ever had answers to, so a reverted implementation fails on
# the assertions below rather than crashing in a teardown.


def test_the_sampler_registry_is_the_shared_primitive() -> None:
    """`_samplers` holds the one policy and its lock, not a bare list.

    A sampler names nothing but itself, so the registry is keyed by the
    callable. What the primitive adds over the list this was is the lock and
    copy-on-write publication: the drain thread walks the samplers every tick
    while installers are still adding to them.
    """
    check("the sampler registry is a Registry", isinstance(_samplers, Registry))
    if not isinstance(_samplers, Registry):
        return

    def one() -> None: ...

    def two() -> None: ...

    saved = list(_samplers)
    try:
        _samplers.clear()
        _samplers.register(one, one)
        message = _refusal(_samplers.register, one, two)
        check("rebinding a bound sampler key is refused", message != "")
        check("the refusal names the subject", "sampler" in message)
        check("the refusal names the way out", "replace=True" in message)
        check(
            "the deliberate override is accepted",
            _samplers.register(one, two, replace=True) is two,
        )
        check("and it is what the registry then holds", _samplers.get(one) is two)
    finally:
        _samplers.clear()
        for fn in saved:
            register_sampler(fn)


def test_the_same_sampler_registered_twice_runs_once() -> None:
    """The dedup the drain worker depends on survived the migration.

    A sampler registered by an installer that runs per application in one
    process would otherwise publish its gauges twice per tick.
    """
    calls: list[str] = []

    def sampler() -> None:
        calls.append("ran")

    saved = list(_samplers)
    try:
        _samplers.clear()
        register_sampler(sampler)
        register_sampler(sampler)
        check("the same sampler twice is one registration", len(_samplers) == 1)
        _run_samplers()
        check("and it is invoked once per drain tick", calls == ["ran"])
    finally:
        _samplers.clear()
        for fn in saved:
            register_sampler(fn)


def test_samplers_run_in_registration_order() -> None:
    """Registration order is the walk order, which the migration preserves."""
    order: list[str] = []

    def first() -> None:
        order.append("first")

    def second() -> None:
        order.append("second")

    saved = list(_samplers)
    try:
        _samplers.clear()
        register_sampler(first)
        register_sampler(second)
        _run_samplers()
        check("both samplers ran, in registration order", order == ["first", "second"])
    finally:
        _samplers.clear()
        for fn in saved:
            register_sampler(fn)


# ── session enrichers ───────────────────────────────────────────────────────


def test_the_session_enricher_registry_is_the_shared_primitive() -> None:
    """`_SESSION_ENRICHERS` holds the one policy and its lock, not a list.

    An enricher writes the authorization state every request in that session
    is then trusted against without a database read, and `build_session_data`
    walks the registry on every login while an installer may still be adding
    to it.
    """
    check(
        "the session-enricher registry is a Registry",
        isinstance(_SESSION_ENRICHERS, Registry),
    )
    if not isinstance(_SESSION_ENRICHERS, Registry):
        return

    async def one(user_id, db, session) -> None: ...

    async def two(user_id, db, session) -> None: ...

    saved = list(_SESSION_ENRICHERS)
    try:
        _SESSION_ENRICHERS.clear()
        _SESSION_ENRICHERS.register(one, one)
        message = _refusal(_SESSION_ENRICHERS.register, one, two)
        check("rebinding a bound enricher key is refused", message != "")
        check("the refusal names the subject", "session enricher" in message)
        check("the refusal names the way out", "replace=True" in message)
        check(
            "the deliberate override is accepted",
            _SESSION_ENRICHERS.register(one, two, replace=True) is two,
        )
        check(
            "and it is what the registry then holds",
            _SESSION_ENRICHERS.get(one) is two,
        )
    finally:
        _SESSION_ENRICHERS.clear()
        for fn in saved:
            register_session_enricher(fn)


def test_the_same_enricher_registered_twice_enriches_once() -> None:
    """Two installs in one process must not run the enricher twice.

    The second pass would overwrite what the first materialized — harmless
    only for as long as an enricher stays idempotent, which nothing enforces.
    """

    async def enrich(user_id, db, session) -> None: ...

    saved = list(_SESSION_ENRICHERS)
    try:
        _SESSION_ENRICHERS.clear()
        register_session_enricher(enrich)
        register_session_enricher(enrich)
        check(
            "the same enricher twice is one registration", len(_SESSION_ENRICHERS) == 1
        )
        unregister_session_enricher(enrich)
        check("and one unregister takes it back out", len(_SESSION_ENRICHERS) == 0)
        unregister_session_enricher(enrich)
        check(
            "unregistering an unknown enricher is ignored", len(_SESSION_ENRICHERS) == 0
        )
    finally:
        _SESSION_ENRICHERS.clear()
        for fn in saved:
            register_session_enricher(fn)


def test_a_plain_function_is_refused_as_an_enricher() -> None:
    """The enricher is awaited, so the wrong kind is decidable here.

    Registered as a plain function it raises inside `build_session_data`, so
    every login in the process fails with a TypeError pointing at the await
    rather than at the registration that caused it.
    """

    def not_async(user_id, db, session) -> None: ...

    message = _type_refusal(register_session_enricher, not_async)
    check("a plain function is refused at registration", message != "")
    check(
        "the refusal names the registration point",
        "register_session_enricher" in message,
    )
    check("the registry is left untouched", not_async not in _SESSION_ENRICHERS)


# ── doctor checks ───────────────────────────────────────────────────────────


def _result(name: str) -> CheckResult:
    """The one result a probe check returns, so a run can be recognised."""
    return CheckResult(
        name=name, category="k3r_probe", status=CheckStatus.PASS, message=name
    )


def _doctor_registry_is_the_primitive(label: str) -> bool:
    """Asserted at the top of every doctor test, so a reverted registry fails
    each of them loudly rather than crashing in a teardown that assumes the
    primitive's API."""
    held = isinstance(_doctor_registry, Registry)
    check(f"the doctor check registry is a Registry ({label})", held)
    return held


def test_the_doctor_registry_is_the_shared_primitive() -> None:
    """A second check cannot quietly take a registered check's name.

    The registry was a category-keyed dict of appended checks, so two checks
    could answer to one name and both run — and a doctor report that says two
    contradictory things about one subject, with nothing saying which is
    which, is read by an operator deciding whether to ship.
    """
    if not _doctor_registry_is_the_primitive("policy"):
        return

    def first(ctx: DoctorContext) -> list[CheckResult]:
        return [_result("first")]

    def second(ctx: DoctorContext) -> list[CheckResult]:
        return [_result("second")]

    try:
        doctor_check("k3r_probe", "shared")(first)
        message = _refusal(doctor_check("k3r_probe", "shared"), second)
        check("a second check under a bound name is refused", message != "")
        check("the refusal names the subject", "doctor check" in message)
        check("the refusal names the qualified check", "k3r_probe.shared" in message)
        check("the refusal names the way out", "replace=True" in message)
        check(
            "the same function under the same name is a no-op",
            _refusal(doctor_check("k3r_probe", "shared"), first) == "",
        )
        doctor_check("k3r_probe", "shared", replace=True)(second)
        registered = get_checks("k3r_probe")
        check("the deliberate replacement is the only one left", len(registered) == 1)
        check("and it is the replacing function", registered[0].func is second)
    finally:
        _doctor_registry.unregister("k3r_probe.shared")


def test_a_category_keeps_its_order_and_its_registration_order() -> None:
    """`order=` sequences a category; equal orders keep import order."""
    if not _doctor_registry_is_the_primitive("ordering"):
        return

    def late(ctx: DoctorContext) -> list[CheckResult]:
        return [_result("late")]

    def early(ctx: DoctorContext) -> list[CheckResult]:
        return [_result("early")]

    def also_late(ctx: DoctorContext) -> list[CheckResult]:
        return [_result("also_late")]

    try:
        doctor_check("k3r_probe", "late", order=50)(late)
        doctor_check("k3r_probe", "early", order=10)(early)
        doctor_check("k3r_probe", "also_late", order=50)(also_late)
        names = [c.name for c in get_checks("k3r_probe")]
        check("order= sorts the category", names == ["early", "late", "also_late"])
        check(
            "and the category is reported as registered",
            "k3r_probe" in get_all_categories(),
        )
        check(
            "a category with no checks is not",
            "k3r_absent" not in get_all_categories(),
        )
    finally:
        for name in ("late", "early", "also_late"):
            _doctor_registry.unregister(f"k3r_probe.{name}")


def test_two_categories_may_each_have_a_check_of_the_same_name() -> None:
    """The key is the qualified name, so a short name is not process-unique.

    Keying by the bare name would make the second category's check collide
    with the first's — the registry would refuse a registration that is not a
    conflict at all, since the report scopes a check by its category.
    """
    if not _doctor_registry_is_the_primitive("qualified names"):
        return

    def one(ctx: DoctorContext) -> list[CheckResult]:
        return [_result("one")]

    def two(ctx: DoctorContext) -> list[CheckResult]:
        return [_result("two")]

    try:
        doctor_check("k3r_probe", "debug_mode")(one)
        check(
            "the same short name in another category is accepted",
            _refusal(doctor_check("k3r_other", "debug_mode"), two) == "",
        )
        check("each category holds its own", len(get_checks("k3r_probe")) == 1)
        check("and the other holds the other", get_checks("k3r_other")[0].func is two)
    finally:
        _doctor_registry.unregister("k3r_probe.debug_mode")
        _doctor_registry.unregister("k3r_other.debug_mode")


# ── plans ───────────────────────────────────────────────────────────────────


def _plan(name: str, seats: int, *entitlements: str) -> Plan:
    """A plan whose seats and entitlements are what an assertion can read."""
    return Plan(name=name, seats=seats, entitlements=frozenset(entitlements))


def test_the_same_plan_registered_twice_is_a_no_op() -> None:
    """An idempotent installer declaring its plans twice used to raise.

    The old table refused any second registration under a bound name, same
    plan or not, so a module imported twice — or an application that declares
    its plans in code and installs them from two entry points — died at import
    on a registration that changed nothing.
    """
    registry = PlanRegistry()
    registry.register(_plan("free", 3, "basic"), default=True)
    check(
        "the same plan again is accepted",
        _refusal(registry.register, _plan("free", 3, "basic")) == "",
    )
    check("and it is still one plan", len(registry) == 1)
    check("with the entitlements it was declared with", registry.get("free").seats == 3)
    check("and the default it claimed", registry.default == "free")


def test_a_different_plan_under_a_bound_name_is_refused() -> None:
    """A plan name is what a live Subscription row holds.

    Rebinding it changes what every organization on that plan is entitled to
    and capped at, without touching a single row — which is why the refusal
    has to name both sides and offer an explicit way to mean it.
    """
    registry = PlanRegistry()
    registry.register(_plan("pro", 10, "api"))
    message = _refusal(registry.register, _plan("pro", 500, "api", "sso"))
    check("a different plan under a bound name is refused", message != "")
    check("the refusal names the subject", "plan" in message)
    check("the refusal names the way out", "replace=True" in message)
    check("and the registry still holds the first", registry.get("pro").seats == 10)


def test_a_plan_can_be_redefined_deliberately() -> None:
    """`replace=True` is the platform's one way to take a name over."""
    registry = PlanRegistry()
    registry.register(_plan("pro", 10, "api"), default=True)
    refused = _refusal(registry.register, _plan("pro", 500, "api", "sso"), replace=True)
    check("replace=True is accepted", refused == "")
    if refused:
        return
    check(
        "the replacement is what the registry holds", registry.get("pro").seats == 500
    )
    check("with its new entitlements", registry.get("pro").has("sso"))
    check("and it is still one plan", len(registry) == 1)
    check("the default is unchanged", registry.default == "pro")


def test_the_registry_still_reads_like_the_collection_it_was() -> None:
    """Iteration, membership and the unknown-name error survived the change."""
    registry = PlanRegistry()
    registry.register(_plan("free", 1), default=True)
    registry.register(_plan("team", 5))
    check("iteration yields the plans", [p.name for p in registry] == ["free", "team"])
    check("membership is by name", "team" in registry and "gold" not in registry)
    check("the default plan resolves", registry.default_plan.name == "free")
    try:
        registry.get("gold")
        unknown = ""
    except LookupError as exc:
        unknown = str(exc)
    check("an unknown name names what is registered", "free, team" in unknown)


# ── the shapes that are not name → value maps ───────────────────────────────


def test_a_dependency_registration_accumulates_rather_than_binds() -> None:
    """The FK dependency relation is a set per target, not a binding.

    A second source registered against the same target is the normal case, so
    there is no name for a later call to take over — which is why this states
    its own policy instead of holding the shared primitive.
    """
    tracker = DependencyTracker()
    tracker.register_dependency("books", "authors")
    tracker.register_dependency("reviews", "authors")
    check(
        "a second source under the same target is added, not substituted",
        tracker.get_dependents("authors") == {"books", "reviews"},
    )
    tracker.register_dependency("books", "authors")
    check(
        "and the same pair twice changes nothing",
        tracker.get_dependents("authors") == {"books", "reviews"},
    )
    check(
        "a write to the target affects the target and its dependents",
        tracker.get_all_affected_tables("authors") == {"authors", "books", "reviews"},
    )


def test_registering_a_model_twice_changes_nothing() -> None:
    """`register_model` binds no name; it feeds the accumulating relation."""
    manager = QueryCacheManager()
    manager.register_model(K3rBook)
    first = manager.dependencies.get_dependents("k3r_registry_authors")
    manager.register_model(K3rBook)
    check(
        "the model's foreign key made its table a dependent",
        first == {"k3r_registry_books"},
    )
    check(
        "and registering the same model again leaves that alone",
        manager.dependencies.get_dependents("k3r_registry_authors") == first,
    )


def test_the_task_decorator_binds_no_name() -> None:
    """Two tasks may share a `__name__`; the queue addresses the callable.

    Nothing anywhere maps a task name to a function, so there is no name a
    second `@task` could take over — the reason `@task` states its own policy
    rather than holding the shared primitive.
    """
    queue = TaskQueue()

    def work() -> str:
        return "done"

    first = task(queue=queue)(work)
    second = task(queue=queue)(work)
    check("decorating twice yields two decorators", first is not second)
    check("both call through to the same function", first() == second() == "done")
    check("and neither registered anything by name", queue._queue.qsize() == 0)


def main() -> bool:
    print("\n── telemetry samplers ──")
    test_the_sampler_registry_is_the_shared_primitive()
    test_the_same_sampler_registered_twice_runs_once()
    test_samplers_run_in_registration_order()
    print("\n── session enrichers ──")
    test_the_session_enricher_registry_is_the_shared_primitive()
    test_the_same_enricher_registered_twice_enriches_once()
    test_a_plain_function_is_refused_as_an_enricher()
    print("\n── doctor checks ──")
    test_the_doctor_registry_is_the_shared_primitive()
    test_a_category_keeps_its_order_and_its_registration_order()
    test_two_categories_may_each_have_a_check_of_the_same_name()
    print("\n── plans ──")
    test_the_same_plan_registered_twice_is_a_no_op()
    test_a_different_plan_under_a_bound_name_is_refused()
    test_a_plan_can_be_redefined_deliberately()
    test_the_registry_still_reads_like_the_collection_it_was()
    print("\n── the shapes that are not name → value maps ──")
    test_a_dependency_registration_accumulates_rather_than_binds()
    test_registering_a_model_twice_changes_nothing()
    test_the_task_decorator_binds_no_name()
    return finish()


if __name__ == "__main__":
    run_main(main)
