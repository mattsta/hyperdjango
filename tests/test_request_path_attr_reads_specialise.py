"""Validation gate: every attribute a request reads specialises.

An attribute read in CPython is two different instructions wearing one
spelling. When the adaptive interpreter can specialise it, ``self.router``
becomes an offset load. When it cannot, it stays a bare ``LOAD_ATTR`` and runs
``PyObject_GetAttr``, which on the free-threaded build takes the OWNER's
per-object critical section — so a read off an object every server thread
shares serialises all of them. The application measured it at three per cent of
this machine's control across twenty-four threads, beside ninety-five to a
hundred for the reads immediately around it.

What decides it is not the source. ``instance_has_key`` (CPython 3.14
``Python/specialize.c:1124``) asks the TYPE's shared-key table whether
instances are likely to hold the name, and for a class whose instances use
inline values it answers from that table ALONE — the instance's own dictionary
is never consulted. The table holds at most ``SHARED_KEYS_MAX_SIZE`` names and
is seeded at class creation from the sorted ``__static_attributes__``
(``Objects/dictobject.c:6802``), so a class that assigns more names to ``self``
than the table can hold silently loses the ones that sort LAST, forever, on
every instance. Nothing in the source of such a read says which side of that
cut it fell on, and adding one attribute to a class can push another one over
it — which is precisely why this is a gate and not a review note.

So the gate asks the interpreter rather than the source, in three passes over
the same application:

1. Drive the mix of requests under ``sys.monitoring`` instruction events and
   count how often each instruction in each judged function runs. An
   instruction that runs once per process — a lazily built engine, a chain
   composed on first use — is not on a request path and is not judged; an
   instruction that runs at least once per round is.
2. Stop monitoring and drive the same mix hard enough for every adaptive
   counter to settle.
3. Disassemble, and require that every per-request read off ``self``, off the
   serve record, or off a middleware instance settled on a specialised form.

The forms are collected at IMPORT time, immediately after that warm-up, rather
than inside each test: adaptive state is global to a code object, and a test
that ran in between could otherwise be the reason a row changed.

Reverting the fix fails this: put ``self.router`` back in ``_dispatch`` and
``handle`` in place of ``self._serve.router`` and those rows fail naming
``router``; take ``_ServeState`` out of ``HyperApp``'s bases and every
``_serve`` row fails naming ``_serve``.
"""

import asyncio
import contextlib
import dis
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from types import CodeType

import pytest

from hyperdjango.app import HyperApp
from hyperdjango.auth.user import MembershipEntry, SessionUser
from hyperdjango.exceptions import HTTPException
from hyperdjango.guard.decorator import GuardedHandler, guard
from hyperdjango.guard.requirements import (
    Require,
    _APIKeyCheck,
    _AuthenticatedCheck,
    _GroupCheck,
    _StaffCheck,
    _SuperuserCheck,
)
from hyperdjango.guard.requirements import (
    _PermissionCheck as _BuiltinPermissionCheck,
)
from hyperdjango.guard.types import GuardContext
from hyperdjango.orgs.api_keys import (
    OrgAPIKeyAuth,
    OrgAPIKeyMixin,
    _CreatorAuthority,
    _VerifiedKey,
)
from hyperdjango.orgs.guard import (
    _EntitlementCheck,
    _MemberCheck,
    _PermissionCheck,
    _RoleCheck,
    _ScopeCheck,
    _SessionCheck,
    entitlement,
    org_member,
    org_permission,
    org_role,
    org_scope,
    session_caller,
)
from hyperdjango.orgs.models import SubscriptionState
from hyperdjango.orgs.plans import _PLAN_CACHE, Plan, PlanRegistry, _SubSnapshot
from hyperdjango.orgs.policy import OrgPolicy
from hyperdjango.orgs.resolver import OrgResolver
from hyperdjango.request import CaseInsensitiveDict, Request
from hyperdjango.response import Response
from hyperdjango.standalone_middleware import (
    CompressionMiddleware,
    CORSMiddleware,
    LoggingMiddleware,
    SecurityHeadersMiddleware,
    TimingMiddleware,
)
from hyperdjango.staticfiles import StaticFilesMiddleware
from hyperdjango.tenancy import ORG_TENANT_TYPE, tenant_context

#: Long enough for the settings validator. A test constant, not a secret.

#: Rounds of the request mix driven under instruction monitoring. An
#: instruction that ran at least this many times ran on every round and is a
#: per-request read; one that ran fewer is a one-shot and is not judged.
MONITOR_ROUNDS = 8

#: Requests driven through each judged function before its forms are read. The
#: specialising counter backs off in tens, so a few hundred is well past every
#: warm-up threshold and still costs milliseconds.
WARM_REQUESTS = 400

#: Every specialised form ``LOAD_ATTR`` can take. Anything outside this set —
#: in practice the bare ``LOAD_ATTR`` itself — is a read that stayed generic.
SPECIALISED_FORMS: frozenset[str] = frozenset(
    {
        "LOAD_ATTR_INSTANCE_VALUE",
        "LOAD_ATTR_WITH_HINT",
        "LOAD_ATTR_SLOT",
        "LOAD_ATTR_CLASS",
        "LOAD_ATTR_CLASS_WITH_METACLASS_CHECK",
        "LOAD_ATTR_PROPERTY",
        "LOAD_ATTR_GETATTRIBUTE_OVERRIDDEN",
        "LOAD_ATTR_METHOD_WITH_VALUES",
        "LOAD_ATTR_METHOD_NO_DICT",
        "LOAD_ATTR_METHOD_LAZY_DICT",
        "LOAD_ATTR_NONDESCRIPTOR_WITH_VALUES",
        "LOAD_ATTR_NONDESCRIPTOR_NO_DICT",
        "LOAD_ATTR_MODULE",
    }
)

#: The local names whose reads this gate judges: the receiver itself, and the
#: locals the application binds its serve record to.
JUDGED_LOCALS: frozenset[str] = frozenset({"self", "serve"})

#: An attribute whose VALUE is a judged owner, so a chained ``self._serve.x``
#: is judged on both halves.
JUDGED_CHAINS: frozenset[str] = frozenset({"_serve"})

#: Instructions that push a local onto the stack.
_LOAD_LOCAL_OPS: frozenset[str] = frozenset(
    {"LOAD_FAST", "LOAD_FAST_BORROW", "LOAD_FAST_CHECK", "LOAD_FAST_AND_CLEAR"}
)

#: Functions that legitimately read NOTHING off their receiver per request, so
#: producing no judged read is the correct outcome rather than a warm-up that
#: stopped reaching them. Each is here because it is stateless by design, and
#: a request still passes through it — which is why it stays listed.
STATELESS_PER_REQUEST: frozenset[str] = frozenset(
    {
        # Logs method, path and status off the request and the response; it
        # holds no configuration of its own.
        "LoggingMiddleware.__call__",
        # Times whatever it wraps. The class has no fields at all.
        "TimingMiddleware.__call__",
        # Compiled requirements that take no argument: what they decide is
        # read off the request, and every message they answer with is a
        # literal. Their records have no fields.
        "_StaffCheck.evaluate",
        "_SuperuserCheck.evaluate",
        "_APIKeyCheck.evaluate",
    }
)


@dataclass(frozen=True, slots=True)
class Read:
    """One judged attribute read, and the form its instruction settled on."""

    function: str
    attr: str
    opname: str
    offset: int
    runs: int

    @property
    def specialised(self) -> bool:
        return self.opname in SPECIALISED_FORMS


@dataclass(slots=True)
class ExecutionCounts:
    """How often each instruction of each watched code object ran."""

    counts: dict[tuple[str, int], int] = field(default_factory=dict)

    def record(self, code: CodeType, offset: int) -> None:
        key = (code.co_qualname, offset)
        self.counts[key] = self.counts.get(key, 0) + 1

    def runs(self, code: CodeType, offset: int) -> int:
        return self.counts.get((code.co_qualname, offset), 0)


def _code_of(func: object) -> CodeType:
    """The code object of a judged function, coroutine function or accessor."""
    # dynamic-attr: a code object is reached by the one name the language
    # gives it, and the whole subject of this gate is what the interpreter
    # made of that code — there is no static spelling of it.
    return func.__code__


def _judged_reads(
    label: str, func: object, executed: ExecutionCounts
) -> tuple[Read, ...]:
    """Every per-request read off a judged owner in ``func``, with its form.

    The owner of a read is decided from the instruction in front of it: a local
    this gate judges, or a chained read off one of them. That is the whole of
    what a stack-less scan can know, and it is exactly the set of reads whose
    owner is shared between threads.
    """
    code = _code_of(func)
    out: list[Read] = []
    previous: dis.Instruction | None = None
    for instruction in dis.Bytecode(func, adaptive=True, show_caches=False):
        if instruction.opname.startswith("LOAD_ATTR"):
            judged = previous is not None and (
                (
                    previous.opname in _LOAD_LOCAL_OPS
                    and previous.argval in JUDGED_LOCALS
                )
                or (
                    previous.opname.startswith("LOAD_ATTR")
                    and previous.argval in JUDGED_CHAINS
                )
            )
            runs = executed.runs(code, instruction.offset)
            if judged and runs >= MONITOR_ROUNDS:
                out.append(
                    Read(
                        function=label,
                        attr=str(instruction.argval),
                        opname=instruction.opname,
                        offset=instruction.offset,
                        runs=runs,
                    )
                )
        previous = instruction
    return tuple(out)


# ── The request mix ───────────────────────────────────────────────────────────


def _request(
    *,
    method: str = "GET",
    path: str = "/",
    body: bytes = b"",
    content_type: str = "application/json",
    accept: str = "application/json",
    extra: dict[str, str] | None = None,
) -> Request:
    headers = {
        "host": "example.test",
        "user-agent": "hyper-gate/1.0",
        "accept": accept,
        "origin": "https://example.test",
        "cookie": "session=abc; other=1",
        "content-type": content_type,
        "accept-encoding": "gzip",
    }
    if extra:
        headers.update(extra)
    return Request(
        method=method,
        path=path,
        headers=CaseInsensitiveDict._adopt_lowercased(headers),
        query_string="page=2&q=x",
        body=body,
        path_params={},
    )


async def _ok(request: Request, **kwargs: object) -> Response:
    return Response.text("ok")


async def _boom(request: Request, **kwargs: object) -> Response:
    raise ValueError("gate: a handler that raises, so the error path warms too")


async def _rendered(request: Request, **kwargs: object) -> Response:
    return request.app.render("gate.html", {"name": "gate"})


def _build_app(static_dir: Path, templates_dir: Path) -> HyperApp:
    """An application settled exactly the way a served one is."""
    app = HyperApp(
        title="attr-specialise-gate",
        static=str(static_dir),
        templates=str(templates_dir),
        debug=True,
    )
    app.get("/")(_ok)
    app.get("/items/{id:int}")(_ok)
    app.get("/boom")(_boom)
    app.get("/render")(_rendered)
    return app


def _mix() -> tuple[Request, ...]:
    """One of every request shape the judged functions have a branch for."""
    return (
        _request(path="/"),
        _request(path="/items/7"),
        _request(path="/missing"),
        _request(path="/boom", accept="text/html"),
        _request(path="/render"),
        _request(path="/static/gate.txt"),
        _request(
            method="OPTIONS",
            path="/",
            extra={"access-control-request-method": "POST"},
        ),
    )


_BIG_BODY = b"x" * 4096


async def _drive_app(app: HyperApp, rounds: int) -> None:
    for _ in range(rounds):
        for request in _mix():
            await app.handle(request)


async def _drive_middleware(rounds: int) -> None:
    async def small(request: Request) -> Response:
        return Response.text("ok")

    async def large(request: Request) -> Response:
        return Response.html(_BIG_BODY.decode())

    middlewares = (
        CORSMiddleware(),
        LoggingMiddleware(),
        TimingMiddleware(),
        SecurityHeadersMiddleware(),
        CompressionMiddleware(min_size=16),
    )
    preflight = _request(
        method="OPTIONS", extra={"access-control-request-method": "POST"}
    )
    for _ in range(rounds):
        for middleware in middlewares:
            await middleware(_request(), small)
            await middleware(_request(), large)
            await middleware(preflight, small)


async def _drive_request_methods(rounds: int) -> None:
    for _ in range(rounds):
        body = _request(body=b'{"a": 1}')
        await body.json()
        await body.text()
        await body.bytes()
        form = _request(
            method="POST",
            body=b"a=1&b=2",
            content_type="application/x-www-form-urlencoded",
        )
        await form.form()
        probe = _request()
        probe.cookies  # noqa: B018
        probe.client_ip  # noqa: B018
        probe.peer_ip  # noqa: B018
        probe.is_secure  # noqa: B018
        probe.query_params  # noqa: B018
        probe.content_type  # noqa: B018
        response = Response.text("ok")
        response.set_cookie("k", "v")


# The organization layer's request path: the key middleware answering a
# warm key, the resolver answering a session, and the compiled guard checks.
# One middleware and one resolver, as a served application has them.
_ORG_KEY = "hk_attr_gate_0123456789abcdefghijklmnopqrstuvwxyz"
_ORG_KEY_AUTH = OrgAPIKeyAuth(
    model=OrgAPIKeyMixin,
    cache_ttl_seconds=3600.0,
    roles_ttl_seconds=3600.0,
    touch=False,
)
_ORG_RESOLVER = OrgResolver(OrgPolicy())
#: The plans the entitlement check reads, warm for both organizations the mix
#: scopes to — 1 on a plan granting the feature, 2 on the default — so the
#: check takes both branches without a database.
_GATE_PLANS = PlanRegistry()
_GATE_PLANS.register(Plan(name="free", seats=0, entitlements=frozenset()), default=True)
_GATE_PLANS.register(Plan(name="pro", seats=0, entitlements=frozenset({"sso"})))

_ORG_CHECKS = (
    org_member(),
    org_role("admin"),
    org_permission("organization.view"),
    org_scope("orgs.read"),
    session_caller(),
    entitlement("sso", registry=_GATE_PLANS),
)

#: The compiled built-in requirements every guarded route declares. Driven
#: with a staff session (every allow branch but superuser's) and with a request
#: carrying no user (every denial before a database could be asked anything).
_BUILTIN_CHECKS = (
    Require.authenticated(),
    Require.authenticated(redirect_url="/login"),
    Require.staff(),
    Require.role("admin"),
    Require.permission("organization.view"),
    Require.superuser(),
    Require.api_key(),
)


async def _gate_handler(request: Request) -> Response:
    return Response.text("ok")


#: A route handler behind a guard chain, as @guard returns one.
_GATE_GUARDED = guard(Require.authenticated(), Require.role("admin"))(_gate_handler)


async def _warm_gate_plans() -> None:
    await _PLAN_CACHE.get(
        1,
        lambda: _SubSnapshot(
            plan="pro", state=SubscriptionState.ACTIVE, seats=0, exists=True
        ),
    )
    await _PLAN_CACHE.get(2, lambda: _SubSnapshot())


async def _warm_org_key() -> None:
    await _ORG_KEY_AUTH._raw_hashes.get(_ORG_KEY, lambda: "attr-gate-ref")
    await _ORG_KEY_AUTH._verified.get(
        "attr-gate-ref",
        lambda: _VerifiedKey(
            key_id=1,
            org_id=1,
            user_id=7,
            scopes=frozenset({"*"}),
            expires_at=None,
            org_is_active=True,
            org_slug="gate",
            org_name="Gate",
            last_touch=float("inf"),
        ),
    )
    await _ORG_KEY_AUTH._roles.get(
        (7, 1),
        lambda: _CreatorAuthority(
            roles=frozenset({"admin"}),
            permissions=frozenset({"organization.view"}),
            active=True,
        ),
    )


def _org_session_request() -> Request:
    request = _request(path="/projects")
    request.user = SessionUser(
        {
            "id": 7,
            "username": "gate",
            "orgs": [
                MembershipEntry(
                    id=1, slug="gate", name="Gate", roles=frozenset({"admin"})
                ).to_session()
            ],
            "active_org_id": 1,
            "org_roles": ["admin"],
            "org_permissions": ["organization.view"],
        }
    )
    return request


async def _drive_orgs(rounds: int) -> None:
    await _warm_org_key()
    await _warm_gate_plans()

    async def done(request: Request) -> Response:
        return Response.text("ok")

    for _ in range(rounds):
        keyed = _request(extra={"authorization": f"Bearer {_ORG_KEY}"})
        await _ORG_KEY_AUTH(keyed, done)
        session = _org_session_request()
        _ORG_RESOLVER(session)
        # Organization 1 allows; organization 2 is one neither caller belongs
        # to, so each check also takes its denial branch.
        for org_id in (1, 2):
            with tenant_context(org_id, kind=ORG_TENANT_TYPE):
                for requirement in _ORG_CHECKS:
                    await requirement.evaluate_fn(session, GuardContext())
                    await requirement.evaluate_fn(keyed, GuardContext())
        staff = _request(path="/staff")
        staff.user = SessionUser(
            {
                "id": 8,
                "username": "staffer",
                "groups": ["admin", "staff"],
                "permissions": ["organization.view"],
            }
        )
        staff.api_key_valid = True
        anonymous = _request(path="/staff")
        for requirement in _BUILTIN_CHECKS:
            await requirement.evaluate_fn(staff, GuardContext())
            await requirement.evaluate_fn(anonymous, GuardContext())
        # The handler @guard returns, allowed and refused.
        await _GATE_GUARDED(staff)
        with contextlib.suppress(HTTPException):
            await _GATE_GUARDED(anonymous)


async def _drive(app: HyperApp, rounds: int) -> None:
    await _drive_app(app, rounds)
    await _drive_middleware(rounds)
    await _drive_request_methods(rounds)
    await _drive_orgs(rounds)


def _count_executions(app: HyperApp) -> ExecutionCounts:
    """Which instruction of which judged function runs, and how often."""
    counts = ExecutionCounts()
    monitoring = sys.monitoring
    tool = monitoring.DEBUGGER_ID
    monitoring.use_tool_id(tool, "attr-specialise-gate")
    try:
        monitoring.register_callback(
            tool,
            monitoring.events.INSTRUCTION,
            lambda code, offset: counts.record(code, offset),
        )
        for _, func in REQUEST_PATH_FUNCTIONS:
            monitoring.set_local_events(
                tool, _code_of(func), monitoring.events.INSTRUCTION
            )
        asyncio.run(_drive(app, MONITOR_ROUNDS))
    finally:
        for _, func in REQUEST_PATH_FUNCTIONS:
            monitoring.set_local_events(tool, _code_of(func), 0)
        monitoring.register_callback(tool, monitoring.events.INSTRUCTION, None)
        monitoring.free_tool_id(tool)
    return counts


def _collect() -> dict[str, tuple[Read, ...]]:
    """Count, warm, then read every judged form off the warmed code."""
    root = Path(tempfile.mkdtemp(prefix="hyper-attr-gate-"))
    static_dir = root / "static"
    templates_dir = root / "templates"
    static_dir.mkdir()
    templates_dir.mkdir()
    (static_dir / "gate.txt").write_text("gate\n")
    (templates_dir / "gate.html").write_text("<p>{{ name }}</p>\n")

    app = _build_app(static_dir, templates_dir)
    executed = _count_executions(app)
    asyncio.run(_drive(app, WARM_REQUESTS))
    return {
        label: _judged_reads(label, func, executed)
        for label, func in REQUEST_PATH_FUNCTIONS
    }


# ── What is judged ────────────────────────────────────────────────────────────

#: Every function a request passes through, by the name it is reported under.
#: Adding one is one line; add one the moment a request starts running it.
REQUEST_PATH_FUNCTIONS: tuple[tuple[str, object], ...] = (
    # The application's dispatch path, entry to exit.
    ("HyperApp.handle", HyperApp.handle),
    ("HyperApp._guarded_dispatch", HyperApp._guarded_dispatch),
    ("HyperApp._dispatch", HyperApp._dispatch),
    ("HyperApp._inject_services", HyperApp._inject_services),
    # static= is served by the platform static server, asked on a route miss.
    ("StaticFilesMiddleware.respond", StaticFilesMiddleware.respond),
    ("StaticFilesMiddleware._serve_file", StaticFilesMiddleware._serve_file),
    ("StaticFilesMiddleware._build_response", StaticFilesMiddleware._build_response),
    ("HyperApp._resolve_exception", HyperApp._resolve_exception),
    ("HyperApp._find_exception_handler", HyperApp._find_exception_handler),
    ("HyperApp._resolve_sensitive_names", HyperApp._resolve_sensitive_names),
    ("HyperApp._debug_error_page", HyperApp._debug_error_page),
    ("HyperApp.render", HyperApp.render),
    # The request and the response, read by every middleware and every handler.
    ("Request.json", Request.json),
    ("Request.text", Request.text),
    ("Request.bytes", Request.bytes),
    ("Request.form", Request.form),
    ("Request.cookies", Request.cookies.fget),
    ("Request.client_ip", Request.client_ip.fget),
    ("Request.peer_ip", Request.peer_ip.fget),
    ("Request.is_secure", Request.is_secure.fget),
    ("Request.query_params", Request.query_params.fget),
    ("Request.content_type", Request.content_type.fget),
    ("Response.set_cookie", Response.set_cookie),
    # Every middleware whose __call__ runs per request.
    ("CORSMiddleware.__call__", CORSMiddleware.__call__),
    ("LoggingMiddleware.__call__", LoggingMiddleware.__call__),
    ("TimingMiddleware.__call__", TimingMiddleware.__call__),
    ("SecurityHeadersMiddleware.__call__", SecurityHeadersMiddleware.__call__),
    ("CompressionMiddleware.__call__", CompressionMiddleware.__call__),
    # The organization layer: the key middleware (a warm key is answered from
    # the thread's front), the resolver, and every compiled guard check.
    ("OrgAPIKeyAuth.__call__", OrgAPIKeyAuth.__call__),
    ("OrgResolver.__call__", OrgResolver.__call__),
    ("_MemberCheck.evaluate", _MemberCheck.evaluate),
    ("_RoleCheck.evaluate", _RoleCheck.evaluate),
    ("_PermissionCheck.evaluate", _PermissionCheck.evaluate),
    ("_ScopeCheck.evaluate", _ScopeCheck.evaluate),
    ("_SessionCheck.evaluate", _SessionCheck.evaluate),
    ("_EntitlementCheck.evaluate", _EntitlementCheck.evaluate),
    # The guard framework: the handler @guard returns and the compiled
    # built-in requirements.
    ("GuardedHandler.__call__", GuardedHandler.__call__),
    ("_AuthenticatedCheck.evaluate", _AuthenticatedCheck.evaluate),
    ("_GroupCheck.evaluate", _GroupCheck.evaluate),
    ("_BuiltinPermissionCheck.evaluate", _BuiltinPermissionCheck.evaluate),
    ("_StaffCheck.evaluate", _StaffCheck.evaluate),
    ("_SuperuserCheck.evaluate", _SuperuserCheck.evaluate),
    ("_APIKeyCheck.evaluate", _APIKeyCheck.evaluate),
)

COLLECTED: dict[str, tuple[Read, ...]] = _collect()


@pytest.mark.parametrize("label", [label for label, _ in REQUEST_PATH_FUNCTIONS])
def test_request_path_reads_specialise(label: str) -> None:
    generic = [read for read in COLLECTED[label] if not read.specialised]
    assert not generic, (
        f"{label} has {len(generic)} per-request attribute read(s) that never "
        "specialised: "
        + ", ".join(
            f"{read.attr} (offset {read.offset}, ran {read.runs}x)" for read in generic
        )
        + ". A generic LOAD_ATTR runs PyObject_GetAttr, which takes the "
        "owner's per-object critical section, so on a shared owner it "
        "serialises every server thread. The usual cause is that the class "
        "assigns more names to self than the interpreter's shared-key table "
        "holds and this one sorts past the cut — read the record in "
        "hyperdjango.app._ServeRecord, and run "
        "`uv run python scripts/bench_attr_specialise_bisect.py --diagnose`."
    )


def test_every_judged_function_was_reached() -> None:
    """A function with no judged read at all is a warm-up that stopped working."""
    empty = sorted(
        label
        for label, reads in COLLECTED.items()
        if not reads and label not in STATELESS_PER_REQUEST
    )
    assert not empty, (
        f"{len(empty)} judged function(s) produced no per-request attribute "
        f"read off self or off the serve record: {empty}. Either the request "
        f"mix no longer reaches them — in which case this gate is asserting "
        f"nothing about them — or they no longer read anything off their "
        f"receiver and belong off REQUEST_PATH_FUNCTIONS."
    )


def test_the_application_reads_its_serve_record_through_a_slot() -> None:
    """The record is reached by a slot, which is what makes the read immune.

    A slot is a member descriptor on the type, classified before the shared-key
    table is consulted at all, so it specialises however many names the
    application class grows. Holding the record in an ordinary attribute would
    put it back under the same cut the record exists to escape.
    """
    reads = [
        read for reads in COLLECTED.values() for read in reads if read.attr == "_serve"
    ]
    assert reads, "no function on the request path reads the serve record"
    wrong = [read for read in reads if read.opname != "LOAD_ATTR_SLOT"]
    assert not wrong, (
        "the serve record is not being reached through a slot: "
        + ", ".join(f"{read.function} got {read.opname}" for read in wrong)
        + ". _ServeState declares the slot and HyperApp must inherit it."
    )


def test_the_gate_judges_something() -> None:
    assert REQUEST_PATH_FUNCTIONS, (
        "REQUEST_PATH_FUNCTIONS is empty, so this file asserts nothing."
    )
    assert sum(len(reads) for reads in COLLECTED.values()) > 40, (
        "this gate judged almost no reads, which means the scan stopped "
        "recognising them rather than that the request path stopped making "
        "them."
    )
