"""Gate: an instant is computed on the clock of whatever compares it.

The platform has two clocks, and PostgreSQL's ``now()`` is not the one
``hyperdjango.clock.utc_now`` reads: a host's clock may be skewed from the
database's, and a test moves the platform's (``shifted_wall_clock``) and never
the database's. A column whose writer and judge read different clocks is off
by the difference -- the job client wrote ``run_at = utc_now()`` while every
claim judges ``run_at <= now()``, so under a moved clock the HyperPager
failover drill's message deliveries were parked 77 minutes in the database's
future and never claimed. So:

* an instant the DATABASE compares against its own ``now()`` -- a job's
  ``run_at``, a schedule's ``next_run_at`` -- is computed by the database (an
  omitted ``run_at`` is ``now()``, ``run_in_seconds`` is ``now()`` plus the
  interval; an explicit ``run_at`` is an absolute instant the caller chose,
  written as given);
* an instant the PLATFORM writes from ``utc_now()`` -- a deadline's ``due_at``,
  a webhook's ``next_attempt_at``, a plan period's or an alias's
  ``valid_from``/``valid_until`` -- is judged against a bound ``utc_now()``,
  never SQL ``now()``.

Refused, by syntax tree, in every Python file shipped under ``hyperdjango/``
and ``services/``:

* a wall-clock reading (``utc_now()``, ``unix_time()``, ``local_now()``,
  ``datetime.now()``/``utcnow()``, ``time.time()``) flowing into
  ``run_at=``/``next_run_at=`` or assigned to a name ``run_at``/
  ``next_run_at`` -- directly, or through a local name assigned from one in
  the same function. Defer with ``run_in_seconds=``;
* SQL text comparing a platform-clock column (``due_at``,
  ``next_attempt_at``, ``valid_from``, ``valid_until``) with ``now()`` --
  bind ``utc_now()`` instead;
* SQL text comparing a row's own stamp (``created_at``, ``updated_at``,
  ``settled_at`` -- ``save()`` and every ORM write stamp them from
  ``utc_now()``) with ``now()``, or measuring its age as ``now() - created_at``
  -- in every module but those whose rows the database stamps
  (:data:`_DB_STAMPED`: the job engine's SQL writers, the benchmark's
  set-based seed). HyperNews's vote and hot-score windows and the outcall and
  change-feed doctor checks judged ORM-stamped rows on ``now()``;
* ``locked_key``'s return -- the DATABASE's clock at the instant the lock was
  granted -- handed to an interval ledger as an instant (``now=``, ``at=``,
  ``valid_from=``, ``valid_until=`` of ``open``/``close``/``replace``/
  ``replace_held``, or the instant ``current()`` judges at) -- directly, through
  a local name, or through a module function that returns it. A ledger is
  judged by ``current()`` on ``utc_now()``: take the lock, then read the
  ledger's ``held_now()`` once it is held (``IntervalLedgerMixin.replace``
  does) -- ``max(utc_now(), the key's latest recorded write)``. The
  marketplace's routing policies, spend ceilings, deployment policies and
  HyperPager's rule versions were stamped on the database's clock and judged
  on the platform's. A subsystem whose every reader judges on the database's
  clock (it reads ``clock_timestamp()`` to judge) is exempt by name, below;
* the same instant read another way -- the result of a query of the
  database's clock and nothing else (``db.query_val("SELECT
  clock_timestamp()")``, ``now()``, or a module function that returns one) --
  handed to the same verbs: the federation's export policies were opened and
  closed at one and judged by readers on the platform's clock. The
  database-clock subsystems' readers (credit's, the probes', the book's
  operator listings) are exempt by name with their writers;
* a bare wall-clock reading handed to ``replace_held(now=)``: the hand-off
  instant is the ledger's ``held_now()``, so a host whose clock is behind
  records after the key's latest write instead of overlapping it.

An exemption names the module and the enclosing function and says why; an
exemption whose finding has gone fails the shrink test.
"""

from __future__ import annotations

import ast
import re
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, repo_files  # noqa: E402
from _under_conversion import exempt  # noqa: E402

GATE = "test_instants_on_their_judges_clock"
SCANNED_ROOTS: tuple[str, ...] = ("hyperdjango", "services")

_BOOK_CLOCK = (
    "the book is a database-clock subsystem: every step, bid, watch and "
    "operator read judges halts and suspensions at the instrument lock's "
    "clock_timestamp() (book_controls.halt_in_force/suspension_in_force, "
    "book_terms, the operator listings read SELECT clock_timestamp())"
)
_CREDIT_CLOCK = (
    "credit is a database-clock subsystem: every reader judges its lines and "
    "holds at the credit lock's clock or db_now() (SELECT clock_timestamp()) "
    "-- authorize, require_within_limit, open_holds, the credit routes, the "
    "book's market standing"
)
_PROBE_CLOCK = (
    "synthetic probes are a database-clock subsystem: the probe runner, the "
    "operator's probe list and the probes doctor check read the plans in "
    "force at SELECT clock_timestamp()"
)

#: ``(module, enclosing function)`` -> why that finding is not the drift.
_ALLOWED: dict[tuple[str, str], str] = {
    ("services/marketplace/book_operator.py", "halt"): _BOOK_CLOCK,
    ("services/marketplace/book_operator.py", "resume"): _BOOK_CLOCK,
    ("services/marketplace/book_operator.py", "suspend_org"): _BOOK_CLOCK,
    ("services/marketplace/book_operator.py", "lift_org_suspension"): _BOOK_CLOCK,
    ("services/marketplace/book_operator.py", "instruments"): _BOOK_CLOCK,
    ("services/marketplace/credit.py", "set_credit_limit"): _CREDIT_CLOCK,
    ("services/marketplace/credit.py", "authorize"): _CREDIT_CLOCK,
    ("services/marketplace/credit.py", "open_holds"): _CREDIT_CLOCK,
    ("services/marketplace/credit.py", "hold_findings"): _CREDIT_CLOCK,
    ("services/marketplace/credit.py", "over_limit"): _CREDIT_CLOCK,
    ("services/marketplace/probes.py", "set_probe_plan"): _PROBE_CLOCK,
    ("services/marketplace/probes.py", "end_probe_plan"): _PROBE_CLOCK,
    ("services/marketplace/probes.py", "run_probes"): _PROBE_CLOCK,
    ("services/marketplace/probes_api.py", "api_probes"): _PROBE_CLOCK,
    ("services/marketplace/analytics_checks.py", "read_probes"): _PROBE_CLOCK,
}

#: Where an instant the DATABASE judges against its own now() is handed over:
#: a keyword argument, or a local name of the same spelling.
_DB_CLOCK_SINKS: frozenset[str] = frozenset({"run_at", "next_run_at"})

#: The platform's wall-clock readers, by bare name.
_CLOCK_FUNCTIONS: frozenset[str] = frozenset(
    {"utc_now", "unix_time", "local_now", "_time_utc_datetime", "_time_realtime_ns"}
)

#: Platform-clock columns compared with the database's now(), either way round.
_PLATFORM_COLUMN = r"(?:\w+\.)?(?:due_at|next_attempt_at|valid_from|valid_until)"
_NOW = r"(?:now|NOW)\(\)"
_SQL_DRIFT = re.compile(
    rf"\b{_PLATFORM_COLUMN}\s*(?:<=|>=|<|>)\s*{_NOW}"
    rf"|{_NOW}\s*(?:<=|>=|<|>)\s*{_PLATFORM_COLUMN}\b"
)

#: A row's own stamps: ``TimestampMixin``'s ``created_at``/``updated_at``
#: (written by ``save()`` and every ORM write path from ``utc_now()``) and a
#: settle stamp. Compared with now(), or subtracted from it as an age.
_STAMP_COLUMN = r"(?:\w+\.)?(?:created_at|updated_at|settled_at)"
_STAMP_DRIFT = re.compile(
    rf"\b{_STAMP_COLUMN}\s*(?:<=|>=|<|>)\s*{_NOW}"
    rf"|{_NOW}\s*(?:<=|>=|<|>|-)\s*{_STAMP_COLUMN}\b"
)

#: Module prefixes whose rows are stamped by the DATABASE -- written in SQL
#: that leaves ``created_at``/``updated_at`` to their ``now()`` default or sets
#: them to ``now()`` -- so there those columns are the database's clock and
#: ``now()`` is their judge. -> why.
_DB_STAMPED: dict[str, str] = {
    "hyperdjango/jobs/": (
        "the job engine writes its rows in SQL statements that stamp "
        "created_at and updated_at with now() (and its claims, sweeps and "
        "retention judge them on the same clock)"
    ),
    "hyperdjango/benchmark.py": (
        "the EXPLAIN benchmark seeds its tables set-based in SQL, so every "
        "created_at is the column's now() default, the clock its queries read"
    ),
}


@dataclass(frozen=True, slots=True)
class Drift:
    """One refused form: where it is and what it is."""

    line: int
    scope: str
    what: str


def _reads_the_wall_clock(node: ast.AST, tainted: frozenset[str]) -> bool:
    """``node`` reads a wall clock, or a local name assigned from one."""
    for inner in ast.walk(node):
        if isinstance(inner, ast.Name) and inner.id in tainted:
            return True
        if not isinstance(inner, ast.Call):
            continue
        func = inner.func
        if isinstance(func, ast.Name) and func.id in _CLOCK_FUNCTIONS:
            return True
        if isinstance(func, ast.Attribute):
            if func.attr in _CLOCK_FUNCTIONS:
                return True
            if func.attr in ("now", "utcnow") and (
                (
                    isinstance(func.value, ast.Name)
                    and func.value.id.endswith("datetime")
                )
                or (
                    isinstance(func.value, ast.Attribute)
                    and func.value.attr == "datetime"
                )
            ):
                return True
            if (
                func.attr in ("time", "time_ns")
                and isinstance(func.value, ast.Name)
                and func.value.id in ("time", "_time")
            ):
                return True
    return False


def _assigned_names(
    function: ast.FunctionDef | ast.AsyncFunctionDef,
) -> list[tuple[str, ast.expr]]:
    """Every ``name = value`` (plain or annotated) in ``function``'s own body."""
    found: list[tuple[str, ast.expr]] = []
    for node in _own_nodes(function):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    found.append((target.id, node.value))
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.value is not None
        ):
            found.append((node.target.id, node.value))
    return found


def _own_nodes(function: ast.AST) -> list[ast.AST]:
    """``function``'s nodes, not descending into nested functions/classes."""
    nodes: list[ast.AST] = []
    pending = list(ast.iter_child_nodes(function))
    while pending:
        node = pending.pop()
        nodes.append(node)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        pending.extend(ast.iter_child_nodes(node))
    return nodes


def _tainted(function: ast.AST) -> frozenset[str]:
    """The local names a wall-clock reading reaches in ``function``."""
    if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return frozenset()
    assigned = _assigned_names(function)
    tainted: frozenset[str] = frozenset()
    while True:
        grown = tainted | {
            name for name, value in assigned if _reads_the_wall_clock(value, tainted)
        }
        if grown == tainted:
            return tainted
        tainted = grown


def _lock_clocks(tree: ast.Module) -> frozenset[str]:
    """``locked_key`` and every function of the module whose body hands its
    return straight back (``return await locked_key(...)``)."""
    names = {"locked_key"}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for inner in _own_nodes(node):
            if (
                isinstance(inner, ast.Return)
                and inner.value is not None
                and _calls(inner.value, frozenset({"locked_key"}))
            ):
                names.add(node.name)
    return frozenset(names)


def _calls(node: ast.AST, functions: frozenset[str]) -> bool:
    """``node`` calls one of ``functions`` (by bare name or attribute)."""
    for inner in ast.walk(node):
        if isinstance(inner, ast.Call):
            func = inner.func
            name = (
                func.id
                if isinstance(func, ast.Name)
                else func.attr
                if isinstance(func, ast.Attribute)
                else ""
            )
            if name in functions:
                return True
    return False


def _lock_tainted(function: ast.AST, clocks: frozenset[str]) -> frozenset[str]:
    """The local names the lock's database clock reaches in ``function``."""
    if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return frozenset()
    assigned = _assigned_names(function)
    tainted: frozenset[str] = frozenset()
    while True:
        grown = tainted | {
            name
            for name, value in assigned
            if _calls(value, clocks)
            or any(isinstance(n, ast.Name) and n.id in tainted for n in ast.walk(value))
        }
        if grown == tainted:
            return tainted
        tainted = grown


#: The interval ledger's verbs, and the keywords that name an instant on them.
_LEDGER_VERBS: frozenset[str] = frozenset({"open", "close", "replace", "replace_held"})
_LEDGER_INSTANTS: frozenset[str] = frozenset({"now", "at", "valid_from", "valid_until"})


def _from_the_lock(
    node: ast.AST, tainted: frozenset[str], clocks: frozenset[str]
) -> bool:
    return _calls(node, clocks) or any(
        isinstance(n, ast.Name) and n.id in tainted for n in ast.walk(node)
    )


#: SQL that reads the database's clock and nothing else: its result is the
#: database's now, exactly what ``locked_key`` hands back.
_DB_CLOCK_SQL = re.compile(
    r"\s*SELECT\s+(?:clock_timestamp|now|statement_timestamp|transaction_timestamp)"
    r"\(\)\s*",
    re.IGNORECASE,
)

#: The database helpers whose result is one value.
_QUERY_ONE_VALUE: frozenset[str] = frozenset({"query_val"})


def _queries_the_database_clock(node: ast.AST, readers: frozenset[str]) -> bool:
    """``node`` reads the database's clock: ``db.query_val("SELECT
    clock_timestamp()")`` (or ``now()``), or a call of a module function in
    ``readers`` that returns one."""
    for inner in ast.walk(node):
        if not isinstance(inner, ast.Call):
            continue
        func = inner.func
        name = (
            func.id
            if isinstance(func, ast.Name)
            else func.attr
            if isinstance(func, ast.Attribute)
            else ""
        )
        if name in readers:
            return True
        if (
            name in _QUERY_ONE_VALUE
            and inner.args
            and isinstance(inner.args[0], ast.Constant)
            and isinstance(inner.args[0].value, str)
            and _DB_CLOCK_SQL.fullmatch(inner.args[0].value) is not None
        ):
            return True
    return False


def _query_clocks(tree: ast.Module) -> frozenset[str]:
    """Every function of the module whose body hands a database-clock query's
    result straight back (``return await db.query_val("SELECT
    clock_timestamp()")``)."""
    names: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for inner in _own_nodes(node):
            if (
                isinstance(inner, ast.Return)
                and inner.value is not None
                and _queries_the_database_clock(inner.value, frozenset())
            ):
                names.add(node.name)
    return frozenset(names)


def _query_tainted(function: ast.AST, readers: frozenset[str]) -> frozenset[str]:
    """The local names a database-clock query's result reaches in ``function``."""
    if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return frozenset()
    assigned = _assigned_names(function)
    tainted: frozenset[str] = frozenset()
    while True:
        grown = tainted | {
            name
            for name, value in assigned
            if _queries_the_database_clock(value, readers)
            or any(isinstance(n, ast.Name) and n.id in tainted for n in ast.walk(value))
        }
        if grown == tainted:
            return tainted
        tainted = grown


def _from_a_clock_query(
    node: ast.AST, tainted: frozenset[str], readers: frozenset[str]
) -> bool:
    return _queries_the_database_clock(node, readers) or any(
        isinstance(n, ast.Name) and n.id in tainted for n in ast.walk(node)
    )


def drifts(source: str, *, platform_stamps: bool = True) -> list[Drift]:
    """Every instant in ``source`` computed on a clock its judge does not read.

    ``platform_stamps``: the module's rows carry ``created_at``/``updated_at``
    from the platform clock (every module but :data:`_DB_STAMPED`'s), so SQL
    judging them on ``now()`` drifts too."""
    tree = ast.parse(source)
    clocks = _lock_clocks(tree)
    readers = _query_clocks(tree)
    found: list[Drift] = []

    def visit(scope_node: ast.AST, scope: str) -> None:
        tainted = _tainted(scope_node)
        locked = _lock_tainted(scope_node, clocks)
        queried = _query_tainted(scope_node, readers)
        for node in _own_nodes(scope_node):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                visit(node, node.name)
                continue
            if isinstance(node, ast.ClassDef):
                visit(node, scope)
                continue
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                verb = node.func.attr
                if verb in _LEDGER_VERBS:
                    for keyword in node.keywords:
                        if keyword.arg in _LEDGER_INSTANTS and _from_the_lock(
                            keyword.value, locked, clocks
                        ):
                            found.append(
                                Drift(
                                    node.lineno,
                                    scope,
                                    f"{verb}({keyword.arg}=) from locked_key's "
                                    "database clock",
                                )
                            )
                        elif keyword.arg in _LEDGER_INSTANTS and _from_a_clock_query(
                            keyword.value, queried, readers
                        ):
                            found.append(
                                Drift(
                                    node.lineno,
                                    scope,
                                    f"{verb}({keyword.arg}=) from a query of the "
                                    "database's clock",
                                )
                            )
                        elif (
                            verb == "replace_held"
                            and keyword.arg == "now"
                            and _reads_the_wall_clock(keyword.value, tainted)
                        ):
                            found.append(
                                Drift(
                                    node.lineno,
                                    scope,
                                    "replace_held(now=) from the bare platform "
                                    "clock, not the ledger's held_now()",
                                )
                            )
                elif verb == "current" and any(
                    _from_the_lock(arg, locked, clocks) for arg in node.args
                ):
                    found.append(
                        Drift(
                            node.lineno,
                            scope,
                            "current() judged at locked_key's database clock",
                        )
                    )
                elif verb == "current" and any(
                    _from_a_clock_query(arg, queried, readers) for arg in node.args
                ):
                    found.append(
                        Drift(
                            node.lineno,
                            scope,
                            "current() judged at a query of the database's clock",
                        )
                    )
            if isinstance(node, ast.Call):
                for keyword in node.keywords:
                    if keyword.arg in _DB_CLOCK_SINKS and _reads_the_wall_clock(
                        keyword.value, tainted
                    ):
                        found.append(
                            Drift(
                                node.lineno,
                                scope,
                                f"{keyword.arg}= from the wall clock",
                            )
                        )
            targets: list[ast.expr] = []
            value: ast.expr | None = None
            if isinstance(node, ast.Assign):
                targets, value = node.targets, node.value
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                targets, value = [node.target], node.value
            if value is not None and _reads_the_wall_clock(value, tainted):
                for target in targets:
                    if isinstance(target, ast.Name) and target.id in _DB_CLOCK_SINKS:
                        found.append(
                            Drift(node.lineno, scope, f"{target.id} = the wall clock")
                        )
            # A string constant, an f-string's literal parts included (each
            # is a Constant child of its JoinedStr).
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                match = _SQL_DRIFT.search(node.value)
                if match is not None:
                    found.append(
                        Drift(
                            node.lineno,
                            scope,
                            f"SQL judges a platform-clock column on now(): "
                            f"{match.group(0)!r}",
                        )
                    )
                stamp = _STAMP_DRIFT.search(node.value) if platform_stamps else None
                if stamp is not None:
                    found.append(
                        Drift(
                            node.lineno,
                            scope,
                            f"SQL judges a platform-clock stamp on now(): "
                            f"{stamp.group(0)!r}",
                        )
                    )

    visit(tree, "<module>")
    return sorted(found, key=lambda d: (d.line, d.what))


def _scanned() -> list[str]:
    shipped = repo_files(REPO_ROOT)
    return sorted(
        path.relative_to(REPO_ROOT).as_posix()
        for path in shipped
        if path.suffix == ".py"
        and path.relative_to(REPO_ROOT).parts[0] in SCANNED_ROOTS
        and not exempt(path, GATE)
    )


def _module_drifts(rel: str) -> list[Drift]:
    text = read_source(REPO_ROOT / rel)
    if text is None:
        return []  # a file another test removed mid-scan
    return drifts(text, platform_stamps=not any(rel.startswith(p) for p in _DB_STAMPED))


def test_no_instant_is_computed_on_a_clock_its_judge_does_not_read():
    offenders = [
        f"{rel}:{drift.line} in {drift.scope}: {drift.what}"
        for rel in _scanned()
        for drift in _module_drifts(rel)
        if (rel, drift.scope) not in _ALLOWED
    ]
    assert not offenders, (
        "an instant the database judges against now() is computed by the "
        "database (defer with run_in_seconds=); a platform-clock column is "
        "judged against a bound utc_now(), never SQL now():\n\n" + "\n".join(offenders)
    )


def test_the_allowlist_only_shrinks():
    stale = [
        f"{rel} {scope}"
        for rel, scope in _ALLOWED
        if not any(d.scope == scope for d in _module_drifts(rel))
    ]
    assert not stale, f"no longer drift -- drop them from _ALLOWED: {stale}"


def test_every_allowlist_entry_carries_a_reason():
    thin = [key for key, why in _ALLOWED.items() if len(why.split()) < 12]
    assert not thin, f"an exemption needs a reason: {thin}"


def test_the_detector_refuses_every_drifting_form():
    source = (
        "import time\n"
        "from datetime import UTC, datetime, timedelta\n"
        "from hyperdjango.clock import utc_now, unix_time\n"
        "async def a(client, manager):\n"
        "    await client.enqueue('J', run_at=utc_now() + timedelta(hours=1))\n"
        "    later = utc_now() + timedelta(minutes=5)\n"
        "    when = later\n"
        "    await client.enqueue('J', run_at=when)\n"
        "    run_at = utc_now()\n"
        "    await client.enqueue('J', run_at=datetime.now(UTC))\n"
        "    await manager.update(next_run_at=unix_time())\n"
        '    sql = "SELECT 1 FROM d WHERE d.due_at <= now()"\n'
        '    sql = f"SELECT 1 FROM w WHERE now() > w.next_attempt_at AND {x}"\n'
        '    sql = "WHERE s.valid_until > NOW()"\n'
    )
    whats = [(d.line, d.what.split(":")[0]) for d in drifts(source)]
    assert whats == [
        (5, "run_at= from the wall clock"),
        (8, "run_at= from the wall clock"),
        (9, "run_at = the wall clock"),
        (10, "run_at= from the wall clock"),
        (11, "next_run_at= from the wall clock"),
        (12, "SQL judges a platform-clock column on now()"),
        (13, "SQL judges a platform-clock column on now()"),
        (14, "SQL judges a platform-clock column on now()"),
    ], whats


def test_the_detector_refuses_the_lock_clock_as_an_interval_instant():
    source = (
        "from hyperdjango.clock import utc_now\n"
        "from hyperdjango.locks import locked_key\n"
        "async def _lock(db, key):\n"
        "    return await locked_key(db, 'ns', key)\n"
        "async def a(db, Ledger, key):\n"
        "    now = await locked_key(db, 'ns', key)\n"
        "    later = now\n"
        "    await Ledger.replace_held({'k': key}, now=later, valid_until=None, db=db)\n"
        "    await Ledger.close({'k': key}, at=now, db=db)\n"
        "    await Ledger.open({'k': key}, valid_from=now, valid_until=None, db=db)\n"
        "    await Ledger.objects.using(db).filter(k=key).current(now).first()\n"
        "async def b(db, Ledger, key):\n"
        "    at = await _lock(db, key)\n"
        "    await Ledger.close({'k': key}, at=at, db=db)\n"
    )
    whats = [(d.line, d.what) for d in drifts(source)]
    assert whats == [
        (8, "replace_held(now=) from locked_key's database clock"),
        (9, "close(at=) from locked_key's database clock"),
        (10, "open(valid_from=) from locked_key's database clock"),
        (11, "current() judged at locked_key's database clock"),
        (14, "close(at=) from locked_key's database clock"),
    ], whats


def test_the_detector_refuses_a_database_clock_query_as_an_interval_instant():
    source = (
        "from hyperdjango.clock import utc_now\n"
        "async def db_now(db):\n"
        "    return await db.query_val('SELECT clock_timestamp()')\n"
        "async def a(db, Ledger, key):\n"
        "    at = await db.query_val('SELECT clock_timestamp()')\n"
        "    later = at\n"
        "    await Ledger.close({'k': key}, at=later, db=db)\n"
        "    await Ledger.open({'k': key}, valid_from=at, valid_until=None, db=db)\n"
        '    now = await db.query_val("select now()")\n'
        "    await Ledger.objects.using(db).current(now).all()\n"
        "    await Ledger.objects.using(db).current(await db_now(db)).all()\n"
        "async def b(db, Ledger, key):\n"
        "    at = await db_now(db)\n"
        "    await Ledger.replace_held({'k': key}, now=at, valid_until=None, db=db)\n"
    )
    whats = [(d.line, d.what) for d in drifts(source)]
    assert whats == [
        (7, "close(at=) from a query of the database's clock"),
        (8, "open(valid_from=) from a query of the database's clock"),
        (10, "current() judged at a query of the database's clock"),
        (11, "current() judged at a query of the database's clock"),
        (14, "replace_held(now=) from a query of the database's clock"),
    ], whats


def test_the_detector_passes_other_queries_and_the_platform_clock():
    source = (
        "from hyperdjango.clock import utc_now\n"
        "async def a(db, Ledger, key):\n"
        "    at = await db.query_val('SELECT max(valid_from) FROM t')\n"
        "    await Ledger.objects.using(db).current(at).all()\n"
        "    when = await db.query_val('SELECT clock_timestamp() - interval \\'1 h\\'')\n"
        "    await Ledger.objects.using(db).current(utc_now()).all()\n"
        "    await Ledger.close({'k': key}, by=1, db=db)\n"
        "    await Ledger.replace({'k': key}, valid_until=None, db=db)\n"
    )
    assert drifts(source) == []


def test_the_detector_passes_the_held_instant_read_under_the_lock():
    source = (
        "from hyperdjango.clock import utc_now\n"
        "from hyperdjango.locks import locked_key\n"
        "async def _lock(db, Ledger, key):\n"
        "    await locked_key(db, 'ns', key)\n"
        "    return await Ledger.held_now({'k': key}, db=db)\n"
        "async def a(db, Ledger, key):\n"
        "    await locked_key(db, 'ns', key)\n"
        "    now = await Ledger.held_now({'k': key}, db=db)\n"
        "    await Ledger.replace_held({'k': key}, now=now, valid_until=None, db=db)\n"
        "    await Ledger.objects.using(db).filter(k=key).current(now).first()\n"
        "    at = await _lock(db, Ledger, key)\n"
        "    await Ledger.close({'k': key}, at=at, db=db)\n"
    )
    assert drifts(source) == []


def test_the_detector_refuses_the_bare_clock_as_a_hand_off():
    source = (
        "from hyperdjango.clock import utc_now\n"
        "from hyperdjango.locks import locked_key\n"
        "async def a(db, Ledger, key):\n"
        "    await locked_key(db, 'ns', key)\n"
        "    now = utc_now()\n"
        "    await Ledger.replace_held({'k': key}, now=now, valid_until=None, db=db)\n"
        "    await Ledger.replace_held({'k': key}, now=utc_now(), valid_until=None, db=db)\n"
    )
    whats = [(d.line, d.what) for d in drifts(source)]
    assert whats == [
        (
            6,
            "replace_held(now=) from the bare platform clock, not the ledger's held_now()",
        ),
        (
            7,
            "replace_held(now=) from the bare platform clock, not the ledger's held_now()",
        ),
    ], whats


def test_the_detector_refuses_a_stamp_judged_on_now():
    source = (
        "async def c(db):\n"
        "    await db.query(\"SELECT 1 FROM p WHERE created_at > NOW() - INTERVAL '7 days'\")\n"
        '    await db.query("SELECT extract(epoch FROM now() - p.created_at) FROM p")\n'
        '    await db.query("SELECT 1 FROM c WHERE updated_at < now() - $1::interval")\n'
        '    await db.query("SELECT 1 FROM c WHERE settled_at >= now() - $1::interval")\n'
        "    await db.query(\"SELECT 1 FROM p WHERE created_at > $1::timestamptz - INTERVAL '7 days'\", 1)\n"
    )
    whats = [(d.line, d.what.split(":")[0]) for d in drifts(source)]
    assert whats == [
        (2, "SQL judges a platform-clock stamp on now()"),
        (3, "SQL judges a platform-clock stamp on now()"),
        (4, "SQL judges a platform-clock stamp on now()"),
        (5, "SQL judges a platform-clock stamp on now()"),
    ], whats
    assert drifts(source, platform_stamps=False) == []


def test_every_database_stamped_module_exists_and_carries_a_reason():
    missing = [p for p in _DB_STAMPED if not (REPO_ROOT / p).exists()]
    thin = [p for p, why in _DB_STAMPED.items() if len(why.split()) < 12]
    assert not missing and not thin, (missing, thin)


def test_the_detector_passes_the_database_and_bound_forms():
    source = (
        "from datetime import UTC, datetime\n"
        "from hyperdjango.clock import utc_now\n"
        "async def b(client, db, tick):\n"
        "    await client.enqueue('J', run_in_seconds=3600)\n"
        "    await client.enqueue('J', run_at=datetime(2031, 1, 1, tzinfo=UTC))\n"
        "    await client.enqueue('J', run_at=tick)\n"
        "    db_now = await db.query_val('SELECT now()')\n"
        "    await client.enqueue('J', run_at=db_now)\n"
        "    await db.query('SELECT 1 FROM d WHERE due_at <= $1', utc_now())\n"
        "    await db.query('SELECT 1 FROM j WHERE run_at <= now()')\n"
        "    await db.query('SELECT 1 FROM l WHERE lease_until < now()')\n"
    )
    assert drifts(source) == []
