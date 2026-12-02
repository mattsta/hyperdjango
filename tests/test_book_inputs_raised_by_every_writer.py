"""Gate: every writer of a table an ask is read from raises the book's inputs.

The order book (:mod:`services.marketplace.book`) is recomputed per
instrument when a writer raises the ``mkt-book-inputs`` keyed generation
(:func:`services.marketplace.book_inputs.book_inputs_moved`). A writer that
forgets leaves the book showing an ask that is gone — an offer closed
early, a cancelled reservation's seats, a paused listing — until something
unrelated moves the instrument. So the obligation is structural, checked
here over the service's source:

* a WRITE is a call that writes one of :data:`ASK_TABLES` — ``M.open`` /
  ``M.close`` / ``M.replace`` (the interval ledger), ``authority_objects(M,
  …)`` (the one handle a declared writer writes through),
  ``M.objects….bulk_create / update / delete``, or ``M(...)`` constructed in
  a function that saves an instance — or a call of a function that writes;
* every function that writes either calls ``book_inputs_moved`` AFTER its
  last write (the raise is the last statement of the transaction: the
  watch's counter row is market-wide and locked to COMMIT), or is called
  only from functions that do (a helper run inside its caller's
  transaction, as ``rebuild_index`` is);
* a writer called with ``raise_inputs=False`` (the book fill's reserve,
  inside the step's transaction) leaves its write owed by the caller, which
  must raise after it;
* the verbs the design names (§5 of the order-book design: offer publish
  and close, listing and provider state, card publish, dated window
  exceptions, access rules, promotions, contracts, capacity, reservations,
  spot writes) raise themselves — pinned by name, so a refactor that moves
  a raise into a helper nobody calls fails here.

``seed.py`` is exempt: it runs in ``hyper setup`` before any book job, whose
cold start recomputes every instrument. ``models.py`` declares the tables.
"""

import ast
import sys
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source  # noqa: E402

PACKAGE_DIR = REPO_ROOT / "services" / "marketplace"

RAISE = "book_inputs_moved"

ASK_TABLES: frozenset[str] = frozenset(
    {
        "Offer",
        "OfferIndex",
        "Listing",
        "Provider",
        "RateCard",
        "RateCardPrice",
        "WindowDay",
        "AccessRule",
        "Modifier",
        "Contract",
        "CapacitySeat",
        "Reservation",
        "ReservedSeat",
        "SpotPolicy",
        "SpotTick",
        "SpotCurrent",
        "DeploymentPolicy",
    }
)
"""The tables an ask, its size or who may be shown it is read from."""

EXEMPT_MODULES: frozenset[str] = frozenset({"seed.py", "models.py"})

LEDGER_VERBS = frozenset({"open", "close", "replace"})
QUERY_WRITES = frozenset({"bulk_create", "update", "delete", "create", "transition"})

NAMED_VERBS: frozenset[str] = frozenset(
    {
        "publish_offer",
        "close_offer",
        "_move_listing",
        "set_provider_state",
        "set_window_days",
        "end_window_days",
        "grant_access",
        "close_access",
        "_declare",
        "attest",
        "declare_capacity",
        "reserve",
        "cancel_reservation",
        "sign_contract",
        "_publish",
        "end_promotion",
        "set_spot_policy",
        "end_spot_policy",
        "suspend_spot",
        "lift_spot_suspension",
        "post_tick_held",
    }
)
"""The writers of the design's list that raise the book's inputs themselves."""


EXEMPT_FUNCTIONS: dict[str, str] = {
    "api_listing_create": "a new listing is a draft: nothing of it is on sale "
    "until the operator's review moves it to active, and that move raises",
}
"""Writers that cannot move an ask, each with why."""


@dataclass(slots=True)
class Function:
    """One function of the service: where it is, its key (a module-level
    function by its bare name — how the service's modules import and call
    it — a nested one by ``module:outer.inner``), the lines it writes an ask
    table at, the functions it calls (by key, with the line), and the lines
    it raises the book's inputs at."""

    module: str
    name: str
    key: str
    line: int
    writes: list[int] = field(default_factory=list)
    calls: list[tuple[str, int]] = field(default_factory=list)
    raises: list[int] = field(default_factory=list)


def _root_name(node: ast.expr) -> str | None:
    """The name a chain of attribute reads and calls starts from."""
    while True:
        if isinstance(node, ast.Attribute):
            node = node.value
        elif isinstance(node, ast.Call):
            node = node.func
        elif isinstance(node, ast.Name):
            return node.id
        else:
            return None


def _chain_attrs(node: ast.expr) -> list[str]:
    """Every attribute named along a chain of reads and calls."""
    found: list[str] = []
    while True:
        if isinstance(node, ast.Attribute):
            found.append(node.attr)
            node = node.value
        elif isinstance(node, ast.Call):
            node = node.func
        else:
            return found


def _is_write(call: ast.Call, saves: bool) -> bool:
    func = call.func
    if isinstance(func, ast.Name):
        if func.id == "authority_objects" and call.args:
            first = call.args[0]
            return isinstance(first, ast.Name) and first.id in ASK_TABLES
        return saves and func.id in ASK_TABLES
    if isinstance(func, ast.Attribute):
        root = _root_name(func)
        if root not in ASK_TABLES:
            return False
        if isinstance(func.value, ast.Name) and func.attr in LEDGER_VERBS:
            return True
        attrs = _chain_attrs(func)
        return "objects" in attrs and func.attr in QUERY_WRITES
    return False


def _called_name(call: ast.Call) -> str | None:
    func = call.func
    if isinstance(func, ast.Name):
        return func.id
    return None


def functions_of(module: str, source: str) -> list[Function]:
    """Every function (nested ones apart from their enclosing one) of
    ``source`` with its writes, calls and raises — a call by a bare name
    resolved to the nested function of that name in the closest enclosing
    scope, else to the module-level function (by name, across modules)."""
    found: list[tuple[str, Function]] = []

    def visit(node: ast.AST, scope: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                qualname = f"{scope}.{child.name}" if scope else child.name
                key = child.name if not scope else f"{module}:{qualname}"
                found.append((qualname, _function(module, key, child)))
                visit(child, qualname)
            else:
                visit(child, scope)

    visit(ast.parse(source), "")
    nested = {qualname for qualname, _fn in found if "." in qualname}
    for qualname, fn in found:
        resolved: list[tuple[str, int]] = []
        for name, line in fn.calls:
            scope = qualname
            target = name
            while scope:
                if f"{scope}.{name}" in nested:
                    target = f"{module}:{scope}.{name}"
                    break
                scope = scope.rpartition(".")[0]
            resolved.append((target, line))
        fn.calls = resolved
    return [fn for _qualname, fn in found]


def _own_nodes(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> list[ast.AST]:
    """The nodes of ``fn``'s body, not descending into nested functions."""
    nodes: list[ast.AST] = []
    stack: list[ast.AST] = list(fn.body)
    while stack:
        node = stack.pop()
        nodes.append(node)
        for child in ast.iter_child_nodes(node):
            if not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                stack.append(child)
    return nodes


def _function(
    module: str, key: str, fn: ast.FunctionDef | ast.AsyncFunctionDef
) -> Function:
    nodes = _own_nodes(fn)
    calls = [node for node in nodes if isinstance(node, ast.Call)]
    saves = any(
        isinstance(c.func, ast.Attribute) and c.func.attr == "save" for c in calls
    )
    record = Function(module, fn.name, key, fn.lineno)
    if fn.name in EXEMPT_FUNCTIONS:
        return record
    for call in calls:
        name = _called_name(call)
        if name == RAISE:
            record.raises.append(call.lineno)
        elif _is_write(call, saves) or _defers_raise(call):
            record.writes.append(call.lineno)
        elif name is not None:
            record.calls.append((name, call.lineno))
    return record


def _defers_raise(call: ast.Call) -> bool:
    """A writer asked not to raise (``raise_inputs=False``, the book fill's
    reserve): its write is owed by the caller, which must raise after it."""
    return any(
        kw.arg == "raise_inputs"
        and isinstance(kw.value, ast.Constant)
        and kw.value.value is False
        for kw in call.keywords
    )


def service_functions() -> list[Function]:
    found: list[Function] = []
    for path in sorted(PACKAGE_DIR.glob("*.py")):
        if path.name in EXEMPT_MODULES:
            continue
        source = read_source(path)
        if source is None:
            continue
        found.extend(functions_of(path.name, source))
    return found


@dataclass(frozen=True, slots=True)
class Verdict:
    """Which functions write, which raise after their last write, and the
    writers left with neither."""

    writers: frozenset[str]
    covered: frozenset[str]
    offenders: tuple[str, ...]


def judge(functions: list[Function]) -> Verdict:
    """Decide the rule (module docstring) over ``functions``."""
    # A function OWES a raise when it writes directly, or calls a function
    # that owes one and does not pay it (a helper run in its transaction):
    # the obligation flows up to the first caller that raises after it. A
    # function PAYS when it raises after the last write it owes for. To a
    # fixed point: whether a caller owes depends on whether its callees pay.
    owing: set[str] = set()
    paying: set[str] = set()
    changed = True
    while changed:
        changed = False
        unpaid = owing - paying
        for fn in functions:
            owed = list(fn.writes) + [line for name, line in fn.calls if name in unpaid]
            if not owed:
                continue
            if fn.key not in owing:
                owing.add(fn.key)
                changed = True
            pays = bool(fn.raises) and max(fn.raises) > max(owed)
            if pays and fn.key not in paying:
                paying.add(fn.key)
                changed = True
            elif not pays and fn.key in paying:
                paying.discard(fn.key)
                changed = True
    unpaid = owing - paying
    called = {key for fn in functions for key, _line in fn.calls}
    # The obligation reached the top of a call chain unpaid: a function that
    # owes, pays nothing, and nobody in the service calls.
    offenders = sorted(
        f"{fn.module}:{fn.line} {fn.name}"
        for fn in functions
        if fn.key in unpaid and fn.key not in called
    )
    return Verdict(frozenset(owing), frozenset(paying), tuple(offenders))


def test_every_writer_raises_the_book_inputs() -> None:
    verdict = judge(service_functions())
    assert verdict.offenders == (), (
        "these functions write a table an ask is read from, and neither raise "
        f"the book's inputs ({RAISE}) after their last write nor are called "
        "only by functions that do — the book would keep showing what they "
        "changed:\n  " + "\n  ".join(verdict.offenders)
    )


def test_the_design_verbs_raise_themselves() -> None:
    verdict = judge(service_functions())
    missing = sorted(NAMED_VERBS - verdict.covered)
    assert missing == [], (
        f"these verbs of the design's list no longer raise {RAISE} after their "
        f"last write: {missing}"
    )


def test_the_gate_sees_each_shape() -> None:
    source = (
        "async def helper(db):\n"
        "    await authority_objects(OfferIndex, _THIS).using(db).delete()\n"
        "async def verb(db):\n"
        "    async with db.transaction():\n"
        "        await Offer.close(key, db=db)\n"
        "        await helper(db)\n"
        "        await book_inputs_moved(db, listings=(1,))\n"
        "async def early(db):\n"
        "    await book_inputs_moved(db, listings=(1,))\n"
        "    await Reservation.open(key, db=db)\n"
        "async def saved(db):\n"
        "    card = RateCard(offer_id=1)\n"
        "    await card.save(db=db)\n"
        "async def queried(db):\n"
        "    await Listing.objects.using(db).filter(id=1).update(status=1)\n"
        "async def reader(db):\n"
        "    return await Offer.objects.using(db).filter(id=1).all()\n"
        "async def orphan_helper(db):\n"
        "    await SpotCurrent.objects.using(db).bulk_create([])\n"
        "async def calls_orphan(db):\n"
        "    await orphan_helper(db)\n"
        "async def deferred(db):\n"
        "    await reserve(order, db=db, raise_inputs=False)\n"
    )
    functions = functions_of("x.py", source)
    verdict = judge(functions)
    assert {"helper", "verb", "early", "saved", "queried"} <= verdict.writers
    assert "reader" not in verdict.writers
    assert verdict.covered == frozenset({"verb"})
    offending = {line.split(" ")[1] for line in verdict.offenders}
    # helper is paid for by its only caller; a raise BEFORE the write does
    # not count; a helper whose callers never raise is named at the top of
    # its chain.
    # A writer asked not to raise leaves the raise owed by its caller.
    assert offending == {"early", "saved", "queried", "calls_orphan", "deferred"}
    assert "orphan_helper" in verdict.writers - verdict.covered
