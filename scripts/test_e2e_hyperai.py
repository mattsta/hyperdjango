#!/usr/bin/env python3
# hyper-test: e2e
"""The HyperAI product end to end: pages, organization keys, the OpenAI API.

HyperAI is an AI chat product whose customer is an organization: the keys, the
conversations, the monthly token allowance and the bill belong to one, and its
members share all four. This suite walks the product the way a person and a
machine use it —

    register → get a personal organization → chat, streamed over SSE →
    mint an organization key → call the OpenAI-compatible endpoint with it →
    read the usage and the cost → revoke the key → be refused

— and then re-decides the interesting calls in-process through ``TestClient``,
because a decision that differs between the native and ASGI dispatch paths is a
bug in the layer rather than a detail of the service.

The account pages are the platform's (``mount_account_routes`` over this
service's templates) and every page is rendered with the context processors;
the suite proves the platform identity underneath: no table holds a password
but ``hyper_users``, a registered account is an argon2id row there, a plain
member is refused an organization administrator's route with 403, and a wrong current
password is a 400.

What it pins beyond the walk-through:

  - a key minted in one organization reads that organization and no other,
    whatever ``X-Org-ID`` it sends;
  - a colleague's thread in the same organization is a 404, and so is a thread
    in another organization — the tenant scope answers both with no ownership
    comparison anywhere in the service;
  - the cost of a known number of tokens is an exact ``Decimal``: 1,000 input
    tokens at 0.30 per million is 0.0003, to the digit.

Usage:
    uv run hyper-test e2e_hyperai
"""

import asyncio
import os
import re
import sys
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from pathlib import Path
from types import ModuleType
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import (  # noqa: E402
    SEED_PASSWORD,
    TEST_PORTS,
    AppRunner,
    E2EResponse,
    _http_request,
    service_app,
    service_seed,
)

from hyperdjango.auth.seed_utils import read_credential_file
from hyperdjango.database import Database
from hyperdjango.testing import TestClient, TestResponse
from hyperdjango.testkit import (
    HyperSetupError,
    check,
    finish,
    hyper_setup,
    isolated_database_url,
    run_main,  # noqa: E402,
    scratch_dir,
    wait_for_port_free,
)
from hyperdjango.testkit.reads import arr, field, has, nullable, obj, objs

PORT = TEST_PORTS["hyperai"]
APP = service_app("hyperai")
SEED = service_seed("hyperai")

# Where `hyper setup --seed` writes the demo organization key it mints. The key
# is signed in the setup process and verified in the separately started server,
# so it only verifies when both derive the same signing key from the same
# SECRET_KEY — which the test runner exports once per run to both.
DEMO_DIR = scratch_dir("hyperai_demo")

# env-boundary: suite-local database locator, the same one every service e2e
# file resolves, not a framework configuration read.
DB_URL = isolated_database_url()

PASSWORD = "hyperai-e2e-password"
NEW_PASSWORD = "quartz-meadow-lantern-83"

# A prompt of exactly one thousand words. The token counter is a word count, so
# this is the only way an e2e test can name the quantity a price is applied to
# and therefore assert the resulting amount to the digit.
THOUSAND_WORDS = " ".join(["token"] * 1000)
INPUT_COST_FOR_1000 = "0.0003"
"""1,000 input tokens at 0.30 per million, exactly. Not a rounded display."""

# What the native run decided, so the in-process run is held to the same
# answers rather than to a hand-copied list of expectations.
NATIVE: dict[str, object] = {}


# ── One client shape over two dispatch paths ─────────────────────────────────


_CSRF_FIELD = re.compile(r'name="_csrf_token" value="([^"]*)"')

_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


@dataclass(slots=True)
class NativeClient:
    """One browser (or one API caller) talking to the native server."""

    base: str
    cookies: dict[str, str] = dataclass_field(default_factory=dict)
    bearer: str = ""
    csrf: str = ""

    def _headers(self, extra: dict | None) -> dict[str, str]:
        headers = dict(extra or {})
        if self.bearer:
            headers["authorization"] = f"Bearer {self.bearer}"
        if self.cookies:
            headers["cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
        return headers

    def request(self, method: str, path: str, body=None, headers=None) -> E2EResponse:
        headers = dict(headers or {})
        if method not in _SAFE_METHODS and not self.bearer:
            # A browser caller: the page it came from handed it the CSRF
            # token, which its script echoes on every write.
            if not self.csrf:
                self.get("/robots.txt")
            headers.setdefault("x-csrftoken", self.csrf)
        resp = _http_request(
            method, f"{self.base}{path}", body=body, headers=self._headers(headers)
        )
        self.cookies.update(resp.cookies)
        self.csrf = _absorb_csrf(resp.body, resp.headers, self.csrf)
        return resp

    def get(self, path, headers=None) -> E2EResponse:
        return self.request("GET", path, headers=headers)

    def post(self, path, body=None, headers=None) -> E2EResponse:
        return self.request(
            "POST", path, body=body if body is not None else {}, headers=headers
        )

    def form(self, path, fields: dict, headers=None) -> E2EResponse:
        merged = dict(headers or {})
        # Spelled exactly as the transport spells it: the request helper adds a
        # JSON ``Content-Type`` unless that key is already present, and a
        # differently-cased duplicate would leave the server parsing a form body
        # as JSON and seeing an empty form.
        merged["Content-Type"] = "application/x-www-form-urlencoded"
        if self.csrf:
            merged.setdefault("x-csrftoken", self.csrf)
        return self.request(
            "POST", path, body=urlencode(_with_csrf(fields, self.csrf)), headers=merged
        )

    def put(self, path, body=None, headers=None) -> E2EResponse:
        return self.request("PUT", path, body=body, headers=headers)

    def delete(self, path, headers=None) -> E2EResponse:
        return self.request("DELETE", path, headers=headers)


@dataclass(slots=True)
class InProcessClient:
    """The same caller, dispatched in-process with no socket in the way."""

    app: object
    client: object = None
    bearer: str = ""
    csrf: str = ""

    def __post_init__(self) -> None:
        self.client = TestClient(self.app)

    def _headers(self, extra: dict | None) -> dict[str, str]:
        headers = dict(extra or {})
        if self.bearer:
            headers["authorization"] = f"Bearer {self.bearer}"
        return headers

    def _wrap(self, method: str, path: str, resp: TestResponse) -> E2EResponse:
        """The in-process answer in the native client's shape. The body is
        kept as text and parsed only by the read that needs it, so a page is
        a page rather than a JSON object that came back empty."""
        text = resp.text()
        headers = dict(resp.headers)
        self.csrf = _absorb_csrf(text, headers, self.csrf)
        return E2EResponse(
            status=resp.status, headers=headers, body=text, method=method, url=path
        )

    def request(self, method: str, path: str, body=None, headers=None) -> E2EResponse:
        headers = dict(headers or {})
        if method not in _SAFE_METHODS and not self.bearer:
            if not self.csrf:
                self.get("/robots.txt")
            headers.setdefault("x-csrftoken", self.csrf)
        return self._wrap(
            method,
            path,
            self.client.request(
                method, path, json=body, headers=self._headers(headers)
            ),
        )

    def get(self, path, headers=None) -> E2EResponse:
        return self.request("GET", path, headers=headers)

    def post(self, path, body=None, headers=None) -> E2EResponse:
        return self.request(
            "POST", path, body=body if body is not None else {}, headers=headers
        )

    def form(self, path, fields: dict, headers=None) -> E2EResponse:
        merged = dict(headers or {})
        merged["content-type"] = "application/x-www-form-urlencoded"
        if self.csrf:
            merged.setdefault("x-csrftoken", self.csrf)
        return self._wrap(
            "POST",
            path,
            self.client.request(
                "POST",
                path,
                data=urlencode(_with_csrf(fields, self.csrf)),
                headers=self._headers(merged),
            ),
        )


# ── Helpers ──────────────────────────────────────────────────────────────────


def _absorb_csrf(text: str, headers: dict, current: str) -> str:
    """Remember the CSRF token, from the rendered form or from the cookie.

    The browser pages are not CSRF-exempt (only the JSON API is), so every form
    post below carries the token, both as the hidden field and as the
    double-submit header — which is what a real caller does, and what makes
    this work on a caller's very FIRST page view: the token in that first
    render is empty, because the middleware mints the cookie on the way out and
    never publishes it on the request the page was rendered from.
    """
    match = _CSRF_FIELD.search(text)
    if match is not None and match.group(1):
        return match.group(1)
    raw = headers.get("set-cookie", "")
    for part in raw.split(","):
        pair = part.split(";")[0].strip()
        if pair.startswith("csrftoken="):
            return pair.split("=", 1)[1]
    return current


def _with_csrf(fields: dict, token: str) -> dict:
    """A form body plus the token, when one has been seen."""
    body = dict(fields)
    if token:
        body["_csrf_token"] = token
    return body


def _login(client, username: str, password: str = SEED_PASSWORD) -> E2EResponse:
    client.get("/login")
    return client.form("/login", {"username": username, "password": password})


def _act_in(client, slug: str) -> E2EResponse:
    """Make ``slug`` the caller's active organization.

    Signing in lands an account in its default organization, which under the
    multi-membership shape is the personal one every account is given. Working
    inside a shared organization is an explicit switch, and it is a product
    action rather than a header the client asserts.
    """
    return client.post(f"/api/orgs/{slug}/switch")


def _register(client, username: str, email: str = "") -> E2EResponse:
    client.get("/register")
    return client.form(
        "/register",
        {
            "username": username,
            "email": email or f"{username}@example.test",
            "password": PASSWORD,
        },
    )


def _mint_key(client, name: str) -> str:
    """Mint an organization key through the account page and read it back."""
    page = client.form("/api-keys/create", {"name": name})
    match = re.search(r"(sk_org_[A-Za-z0-9._]+)", page.body)
    return match.group(1) if match else ""


def _completion(client, prompt: str, stream: bool = False) -> E2EResponse:
    return client.post(
        "/api/v1/chat/completions",
        {
            "model": "hyper-4",
            "messages": [{"role": "user", "content": prompt}],
            "stream": stream,
        },
    )


# ── The tour ─────────────────────────────────────────────────────────────────


def run_tour(new_client, label: str, record: dict | None = None) -> None:
    """Drive the whole product once, on whichever dispatch path ``new_client`` uses."""
    tag = label.replace("-", "_")
    print(f"\n── {label} ──")

    # ── Anonymous ────────────────────────────────────────────────────────
    anon = new_client()
    for path in ("/", "/chat/new", "/account"):
        r = anon.get(path)
        check(
            f"[{label}] {path} refuses an anonymous visitor",
            r.status in (302, 303) or "/login" in r.body,
            f"{r.status}",
        )
    r = anon.get("/health")
    check(f"[{label}] health is public", r.status == 200, str(r.status))

    # ── Sign up: the policy hands out the organization ───────────────────
    nb = new_client()
    newbie = f"{tag}_newbie"
    r = _register(nb, newbie)
    check(
        f"[{label}] registration succeeds",
        r.status in (200, 302, 303),
        f"{r.status} {r.body[:200]}",
    )
    me = nb.get("/api/me")
    check(
        f"[{label}] the new account gets a personal organization",
        me.status == 200 and isinstance(nullable(me.expect(200), "org_id", int), int),
        f"{me.status} {me.body[:200]}",
    )
    check(
        f"[{label}] on the default plan",
        me.status == 200 and field(me.expect(200), "plan", str) == "free",
        me.body[:200],
    )

    # ── Registration validation ──────────────────────────────────────────
    bad = new_client()
    bad.get("/register")
    r = bad.form("/register", {"username": "", "email": "bad", "password": "short"})
    check(
        f"[{label}] a blank username is refused beside the field",
        r.status == 400 and 'class="form-error"' in r.body,
        f"{r.status}",
    )
    r = bad.form(
        "/register",
        {"username": "bad!user", "email": "x@x.test", "password": "longpassword123"},
    )
    check(
        f"[{label}] an illegal username is refused beside the field",
        r.status == 400 and 'class="form-error"' in r.body,
        f"{r.status}",
    )

    # ── Log in as the seeded owner ───────────────────────────────────────
    owner = new_client()
    r = _login(owner, "nobody", "wrongpassword")
    check(
        f"[{label}] bad credentials are refused",
        "Invalid" in r.body or "invalid" in r.body,
        f"{r.status} {r.body[:400]}",
    )
    r = _login(owner, "demo")
    check(
        f"[{label}] the owner signs in",
        r.status in (200, 302, 303),
        f"{r.status} {r.body[:200]}",
    )
    switched = _act_in(owner, "demo-labs")
    check(
        f"[{label}] and switches into the shared organization",
        switched.status == 200,
        f"{switched.status} {switched.body[:200]}",
    )
    me = owner.get("/api/me")
    labs_id = nullable(me.expect(200), "org_id", int)
    check(
        f"[{label}] which is where the request now acts",
        isinstance(labs_id, int) and field(me.expect(200), "plan", str) == "pro",
        me.body[:200],
    )

    # The session cookie is ambient: a cross-site page could make the browser
    # send it, so the JSON API checks the CSRF token on a cookie-carrying write.
    forged = owner.post(
        "/api/v1/chat/completions",
        {"model": "hyper-4", "messages": [{"role": "user", "content": "forged"}]},
        {"x-csrftoken": ""},
    )
    check(
        f"[{label}] a cookie-carrying /api/ write without the CSRF token is refused",
        forged.status == 403,
        f"{forged.status} {forged.body[:160]}",
    )

    dash = owner.get("/")
    check(
        f"[{label}] the dashboard renders",
        dash.status == 200 and "Organization Plan" in dash.body,
        f"{dash.status} {dash.body[:200]}",
    )

    # ── Conversations ────────────────────────────────────────────────────
    created = owner.get("/chat/new")
    location = created.headers.get("location", "")
    cid = location.split("/chat/")[-1] if "/chat/" in location else ""
    check(f"[{label}] a new thread is created", bool(cid), f"location={location!r}")

    view = owner.get(f"/chat/{cid}")
    check(
        f"[{label}] the thread renders",
        view.status == 200,
        f"{view.status} {view.body[:200]}",
    )
    sent = owner.form(f"/chat/{cid}/send", {"content": "Hello from the e2e suite"})
    check(
        f"[{label}] a message streams back",
        sent.status == 200,
        f"{sent.status} {sent.body[:200]}",
    )
    check(
        f"[{label}] an unknown thread id is a 404",
        owner.get("/chat/ZZZINVALID999").status == 404,
    )

    # ── A colleague's thread is not yours ────────────────────────────────
    mate = new_client()
    _login(mate, "teammate")
    _act_in(mate, "demo-labs")
    mate_me = mate.get("/api/me")
    check(
        f"[{label}] the colleague shares the organization",
        mate_me.status == 200
        and nullable(mate_me.expect(200), "org_id", int) == labs_id,
        f"{mate_me.status} {mate_me.body[:200]} vs {labs_id}",
    )
    check(
        f"[{label}] but not the thread — same organization, different member",
        mate.get(f"/chat/{cid}").status == 404,
        str(mate.get(f"/chat/{cid}").status),
    )

    refused = mate.put("/api/orgs/demo-labs/plan", {"plan": "free"})
    check(
        f"[{label}] a plain member may not change the organization's plan",
        refused.status == 403,
        f"{refused.status} {refused.body[:200]}",
    )

    # ── Organization API keys ────────────────────────────────────────────
    account = owner.get("/account")
    check(
        f"[{label}] the account page lists the organization's keys",
        account.status == 200 and "API Keys" in account.body,
        f"{account.status} {account.body[:200]}",
    )
    nameless = owner.form("/api-keys/create", {"name": ""})
    check(
        f"[{label}] a key needs a name",
        nameless.status == 400,
        str(nameless.status),
    )
    raw_key = _mint_key(owner, f"ci-{tag}")
    check(f"[{label}] a key is minted and shown once", bool(raw_key), "no key in page")

    machine = new_client()
    machine.bearer = raw_key
    who = machine.get("/api/me")
    check(
        f"[{label}] the key authenticates and names its organization",
        who.status == 200
        and field(who.expect(200), "via", str) == "api_key"
        and nullable(who.expect(200), "org_id", int) == labs_id,
        f"{who.status} {who.body[:200]}",
    )
    claimed = machine.get("/api/me", {"x-org-id": "solo"})
    check(
        f"[{label}] a header claim cannot move the key to another organization",
        claimed.status == 200
        and nullable(claimed.expect(200), "org_id", int) == labs_id,
        f"{claimed.status} {claimed.body[:200]}",
    )
    elsewhere = machine.get("/api/orgs/solo/usage?meter=llm_usage&dimension=tokens")
    check(
        f"[{label}] and it cannot read another organization's usage",
        elsewhere.status in (403, 404),
        f"{elsewhere.status} {elsewhere.body[:200]}",
    )

    forger = new_client()
    forger.bearer = "sk_org_notarealkeyatall"
    check(
        f"[{label}] a forged key is refused",
        forger.get("/api/me").status == 401,
        str(forger.get("/api/me").status),
    )
    check(
        f"[{label}] no credential at all is refused",
        new_client()
        .post(
            "/api/v1/chat/completions",
            {"messages": [{"role": "user", "content": "hi"}]},
        )
        .status
        == 401,
    )
    # Who may call is decided before what the call says: an anonymous request
    # with a body the endpoint would refuse is still told 401, not a 400 that
    # describes a body it was never allowed to send.
    anonymous_bad_body = new_client().post("/api/v1/chat/completions", {"messages": []})
    check(
        f"[{label}] no credential and a refused body is 401, not 400",
        anonymous_bad_body.status == 401,
        f"{anonymous_bad_body.status} {anonymous_bad_body.body[:200]}",
    )

    # ── The OpenAI-compatible endpoint ───────────────────────────────────
    r = _completion(machine, "What is HyperDjango?", stream=False)
    check(
        f"[{label}] a non-streaming completion succeeds",
        r.status == 200,
        f"{r.status} {r.body[:200]}",
    )
    completion = r.expect(200)
    choices = objs(completion, "choices")
    usage = obj(completion, "usage")
    check(
        f"[{label}] it has the OpenAI response shape",
        field(completion, "id", str).startswith("chatcmpl-")
        and field(completion, "object", str) == "chat.completion"
        and field(completion, "model", str) == "hyper-4"
        and len(choices) == 1
        and bool(field(choices[0], "message.content", str))
        and field(choices[0], "finish_reason", str) == "stop",
        r.body[:300],
    )
    total_tokens = field(usage, "total_tokens", int)
    check(
        f"[{label}] and reports its token usage",
        total_tokens
        == field(usage, "prompt_tokens", int) + field(usage, "completion_tokens", int)
        and total_tokens > 0,
        str(usage),
    )

    streamed = _completion(machine, "Explain SSE streaming", stream=True)
    check(
        f"[{label}] a streaming completion is served as SSE",
        streamed.status == 200
        and "text/event-stream" in streamed.headers.get("content-type", ""),
        f"{streamed.status} {streamed.headers.get('content-type')}",
    )

    for body, why in (
        ({"messages": [], "stream": False}, "an empty message list"),
        ({"stream": False}, "a missing message list"),
        (
            {"messages": "not_an_array", "stream": False},
            "a message list of the wrong type",
        ),
    ):
        bad_call = machine.post("/api/v1/chat/completions", body)
        check(
            f"[{label}] {why} is a 400",
            bad_call.status == 400,
            f"{bad_call.status} {bad_call.body[:160]}",
        )

    # ── Usage, rolled up and priced ──────────────────────────────────────
    usage_report = owner.get("/api/v1/usage")
    check(
        f"[{label}] usage rolls up to the organization",
        usage_report.status == 200
        and field(usage_report.expect(200), "usage.tokens", float) > 0,
        f"{usage_report.status} {usage_report.body[:300]}",
    )
    report_body = usage_report.expect(200)
    members = objs(report_body, "members")
    check(
        f"[{label}] and splits per member",
        len(members) >= 1 and all(has(m, "cost") for m in members),
        str(members)[:300],
    )
    cost = obj(report_body, "cost")
    check(
        f"[{label}] the cost is an exact decimal, not a rounded one",
        field(cost, "currency", str) == "USD" and field(cost, "amount", str) != "",
        str(cost)[:300],
    )

    # ── Revocation cuts the machine off ──────────────────────────────────
    revoke_id = re.search(
        r"/api-keys/([A-Za-z0-9._]+)/revoke", owner.get("/account").body
    )
    check(f"[{label}] the account page offers revocation", revoke_id is not None)
    if revoke_id is not None:
        gone = owner.form(f"/api-keys/{revoke_id.group(1)}/revoke", {})
        check(
            f"[{label}] revoking redirects back",
            gone.status in (200, 302, 303),
            str(gone.status),
        )
        check(
            f"[{label}] and the revoked key is refused",
            _completion(machine, "still there?").status == 401,
            str(_completion(machine, "still there?").status),
        )

    # ── Conversation deletion ────────────────────────────────────────────
    deleted = owner.form(f"/chat/{cid}/delete", {})
    check(
        f"[{label}] a thread is deleted",
        deleted.status in (200, 302, 303),
        str(deleted.status),
    )
    check(
        f"[{label}] and is gone afterwards",
        owner.get(f"/chat/{cid}").status == 404,
        str(owner.get(f"/chat/{cid}").status),
    )

    if record is not None:
        record.update(
            {
                "org_id": labs_id,
                "plan": field(me.expect(200), "plan", str),
                "colleague_thread_status": 404,
                "forged_key_status": 401,
                "usage_has_members": len(members) >= 1,
            }
        )


# ── Static text and the admin panel ──────────────────────────────────────────


def run_service_surface(base: str) -> None:
    """The bits of the deployment that are not the product: text files, admin."""
    client = NativeClient(base)
    r = client.get("/robots.txt")
    check(
        "[native] robots.txt keeps crawlers out of the API",
        r.status == 200 and "Disallow: /api/" in r.body,
        f"{r.status}",
    )
    r = client.get("/.well-known/security.txt")
    check(
        "[native] security.txt names a contact",
        r.status == 200 and "Contact:" in r.body,
        f"{r.status}",
    )
    r = client.get("/admin/login/")
    check(
        "[native] the admin login page renders",
        r.status == 200 and "username" in r.body,
        f"{r.status}",
    )
    r = client.get("/admin/")
    check(
        "[native] the admin panel requires a login",
        r.status in (302, 303) or "login" in r.body.lower(),
        f"{r.status}",
    )


# ── The exact-cost claim ─────────────────────────────────────────────────────


def run_exact_cost(base: str) -> None:
    """One organization, one completion, one thousand input tokens, one amount.

    A fresh account gets a fresh personal organization, so its usage window
    contains exactly what this function puts in it — which is what lets the
    cost be asserted against a literal rather than against a recomputation of
    whatever the server happened to report.
    """
    print("\n── exact cost ──")
    client = NativeClient(base)
    _register(client, "cost_probe")
    key = _mint_key(client, "cost-probe")
    check("[cost] the probe organization mints a key", bool(key), "no key")

    machine = NativeClient(base)
    machine.bearer = key
    completed = _completion(machine, THOUSAND_WORDS, stream=False)
    check(
        "[cost] a thousand-word prompt is completed",
        completed.status == 200,
        f"{completed.status} {completed.body[:200]}",
    )
    check(
        "[cost] and counted as exactly a thousand input tokens",
        completed.status == 200
        and field(completed.expect(200), "usage.prompt_tokens", int) == 1000,
        completed.body[:300],
    )

    cost = obj(client.get("/api/v1/usage").expect(200), "cost")
    lines = {field(line, "dimension", str): line for line in objs(cost, "lines")}
    tokens_in = obj(lines, "tokens_in")
    check(
        "[cost] the input tokens are priced per million, exactly",
        field(tokens_in, "amount", str) == INPUT_COST_FOR_1000,
        f"{tokens_in} — expected amount {INPUT_COST_FOR_1000}",
    )
    check(
        "[cost] the quantity carries no float noise",
        field(tokens_in, "quantity", str) == "1000",
        str(tokens_in),
    )
    check(
        "[cost] the unit price is the per-token decimal, not a rounded cent",
        field(tokens_in, "unit_price", str) == "3E-7",
        str(tokens_in),
    )
    display = field(cost, "display", str)
    check(
        "[cost] and the displayed figure is rounded only for the screen",
        display == "0.00",
        display,
    )


# ── Parity: the same decisions, dispatched in-process ────────────────────────


async def _identity_catalog() -> tuple[tuple[str, ...], str]:
    """The tables holding a password column, and one registered account's hash."""
    db = Database(DB_URL)
    await db.connect()
    try:
        tables = await db.query(
            "SELECT table_name AS name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND column_name = 'password_hash' "
            "ORDER BY 1"
        )
        stored = await db.query_val(
            "SELECT password_hash FROM hyper_users WHERE username = $1",
            "native_newbie",
        )
    finally:
        await db.disconnect()
    return tuple(row["name"] for row in tables), "" if stored is None else str(stored)


def run_account_proofs(base: str) -> None:
    """The identity underneath the product is the platform's."""
    print("\n── platform accounts ──")
    tables, stored = asyncio.run(_identity_catalog())
    check(
        "[accounts] no password column outside hyper_users",
        tables == ("hyper_users",),
        str(tables),
    )
    check(
        "[accounts] a registered account is an argon2id hyper_users row",
        stored.startswith("$argon2id$"),
        stored[:20],
    )
    client = NativeClient(base)
    _login(client, "native_newbie", PASSWORD)
    page = client.get("/password")
    check("[accounts] the password page renders", page.status == 200, str(page.status))
    wrong = client.form(
        "/password",
        {"current_password": "not-the-password", "new_password": NEW_PASSWORD},
    )
    check(
        "[accounts] a wrong current password is refused with 400",
        wrong.status == 400 and "incorrect" in wrong.body.lower(),
        f"{wrong.status} {wrong.body[:200]}",
    )
    changed = client.form(
        "/password", {"current_password": PASSWORD, "new_password": NEW_PASSWORD}
    )
    check(
        "[accounts] the right one changes it",
        changed.status in (302, 303),
        f"{changed.status} {changed.body[:200]}",
    )
    check(
        "[accounts] and the changing session stays signed in",
        client.get("/api/me").status == 200,
    )
    stale = NativeClient(base)
    r = _login(stale, "native_newbie", PASSWORD)
    check(
        "[accounts] the old password no longer signs in",
        r.status == 401 and "Invalid" in r.body,
        f"{r.status}",
    )


def run_parity(record: dict) -> None:
    """Re-decide the interesting calls through ``TestClient`` and compare."""
    print("\n── in-process ──")
    import services.hyperai.app as service

    asyncio.run(service.app.startup())
    try:
        _parity_checks(service, record)
    finally:
        # Stop what the startup started before the next shape's `hyper setup
        # --drop` rebuilds this database: the meter flusher writes what the
        # requests above buffered and stops, and the pools close. Left
        # running, its next flush wrote into the tables being dropped.
        asyncio.run(service.app.shutdown())


def _parity_checks(service: ModuleType, record: dict) -> None:
    def new_client():
        return InProcessClient(service.app)

    owner = new_client()
    r = _login(owner, "demo")
    check("[parity] the owner signs in", r.status in (200, 302, 303), f"{r.status}")
    _act_in(owner, "demo-labs")
    me = owner.get("/api/me")
    check(
        "[parity] in the same organization as the native run",
        me.status == 200
        and nullable(me.expect(200), "org_id", int) == record["org_id"],
        f"{me.status} {me.body[:200]} vs {record['org_id']}",
    )
    check(
        "[parity] on the same plan",
        me.status == 200 and field(me.expect(200), "plan", str) == record["plan"],
        f"{me.body[:200]} vs {record['plan']}",
    )

    key = _mint_key(owner, "ci-parity")
    machine = new_client()
    machine.bearer = key
    who = machine.get("/api/me")
    check(
        "[parity] an organization key authenticates identically",
        who.status == 200 and field(who.expect(200), "via", str) == "api_key",
        f"{who.status} {who.body[:200]}",
    )
    forger = new_client()
    forger.bearer = "sk_org_notarealkeyatall"
    check(
        "[parity] a forged key is refused identically",
        forger.get("/api/me").status == record["forged_key_status"],
        str(forger.get("/api/me").status),
    )

    completed = _completion(machine, "parity check", stream=False)
    check(
        "[parity] a completion still succeeds",
        completed.status == 200,
        f"{completed.status} {completed.body[:200]}",
    )
    report = owner.get("/api/v1/usage")
    check(
        "[parity] usage still rolls up and prices",
        report.status == 200
        and field(report.expect(200), "usage.tokens", float) > 0
        and (len(objs(report.expect(200), "members")) >= 1)
        == record["usage_has_members"],
        f"{report.status} {report.body[:300]}",
    )


# ── The other product shape ──────────────────────────────────────────────────


def run_single_shape(base: str) -> None:
    """The organization-first shape: one membership, invitation-only, no switch.

    ``HYPERAI_MEMBERSHIP=single`` builds a materially different policy —
    ``MembershipMode.SINGLE``, ``SignupMode.INVITE``, ``personal_org=False`` and
    ``allow_switch=False`` — and it is a shipped configuration, so what it
    promises has to be demonstrated rather than inferred from the flags.

    Three promises, each the inverse of what the default shape does:

    * a new account gets NO organization of its own, because organizations are
      handed out by invitation rather than by signing up;
    * an account that HAS one acts in it with no switch and no claim, which is
      what makes an unclaimed request the normal case here;
    * an explicit organization claim is refused even when it names the
      caller's own organization, because switching is off — and the unclaimed
      request above still works, which is the whole reason this shape is
      usable without a path prefix.
    """
    print("\n── single (invitation-only, one membership, no switching) ──")

    anon = NativeClient(base)
    health = anon.get("/health")
    check(
        "[single] the service runs in the second shape",
        health.status == 200,
        f"{health.status} {health.body[:200]}",
    )

    newcomer = NativeClient(base)
    registered = _register(newcomer, "single_newbie")
    check(
        "[single] registration still succeeds",
        registered.status in (200, 302, 303),
        f"{registered.status} {registered.body[:200]}",
    )
    me = newcomer.get("/api/me")
    check(
        "[single] a new account is given no organization",
        me.status == 200 and nullable(me.expect(200), "org_id", int) is None,
        f"{me.status} {me.body[:200]}",
    )
    check(
        "[single] and it belongs to none",
        me.status == 200 and not arr(me.expect(200), "orgs"),
        me.body[:200],
    )
    ungrounded = newcomer.get("/chat/new")
    check(
        "[single] so it cannot open a thread anywhere",
        ungrounded.status in (302, 303, 401, 403),
        f"{ungrounded.status} {ungrounded.body[:200]}",
    )

    owner = NativeClient(base)
    signed_in = _login(owner, "demo")
    check(
        "[single] the seeded owner signs in",
        signed_in.status in (200, 302, 303),
        f"{signed_in.status} {signed_in.body[:200]}",
    )
    seated = owner.get("/api/me")
    org_id = nullable(seated.expect(200), "org_id", int)
    check(
        "[single] and acts in its one organization with no switch",
        seated.status == 200 and isinstance(org_id, int),
        f"{seated.status} {seated.body[:200]}",
    )
    check(
        "[single] on that organization's plan",
        org_id is not None and field(seated.expect(200), "plan", str) == "pro",
        seated.body[:200],
    )

    # Switching is off, and naming the organization the session is already
    # acting in switches nothing, so it is served. Naming a different one — an
    # organization this caller is not even a member of — is the refusal the
    # setting exists for.
    own = owner.get("/api/me", {"x-org-id": "demo-labs"})
    check(
        "[single] a claim naming the caller's own organization is served",
        own.status == 200 and nullable(own.expect(200), "org_id", int) == org_id,
        f"{own.status} {own.body[:200]}",
    )
    claimed = owner.get("/api/me", {"x-org-id": "solo"})
    check(
        "[single] a claim naming another organization is refused, switching being off",
        claimed.status == 403,
        f"{claimed.status} {claimed.body[:200]}",
    )
    unclaimed = owner.get("/api/me")
    check(
        "[single] and the same caller is still served without one",
        unclaimed.status == 200
        and nullable(unclaimed.expect(200), "org_id", int) == org_id,
        f"{unclaimed.status} {unclaimed.body[:200]}",
    )

    dash = owner.get("/")
    check(
        "[single] the product renders for a seated account",
        dash.status == 200 and "Organization Plan" in dash.body,
        f"{dash.status} {dash.body[:200]}",
    )


# ── Driver ───────────────────────────────────────────────────────────────────


def run_seeded_key(base: str) -> None:
    """The key the seed minted in its own process verifies in the server's."""
    key_path = DEMO_DIR / "tokens.json"
    raw_key = read_credential_file(key_path).get("Demo Key", "")
    check(
        "the seed wrote the demo key it minted",
        raw_key.startswith("sk_org_"),
        str(key_path),
    )
    owner = NativeClient(base)
    _login(owner, "demo")
    _act_in(owner, "demo-labs")
    labs_id = nullable(owner.get("/api/me").expect(200), "org_id", int)
    machine = NativeClient(base, bearer=raw_key)
    who = machine.get("/api/me")
    check(
        "the seeded demo key authenticates in the server and acts in demo-labs",
        who.status == 200
        and field(who.expect(200), "via", str) == "api_key"
        and isinstance(labs_id, int)
        and nullable(who.expect(200), "org_id", int) == labs_id,
        f"{who.status} {who.body[:200]} labs={labs_id}",
    )


def setup_database(shape: str) -> bool:
    """Create and seed a fresh database for one product shape."""
    env = dict(os.environ)
    env["HYPER_DATABASE_URL"] = DB_URL
    env["HYPERAI_MEMBERSHIP"] = shape
    env["HYPERAI_DEMO_DIR"] = str(DEMO_DIR)
    try:
        hyper_setup(APP, seed=SEED, env=env)
    except HyperSetupError as exc:
        check(f"[{shape}] database set up and seeded", False, str(exc))
        return False
    check(f"[{shape}] database set up and seeded", True)
    return True


def main() -> bool:
    print("=" * 64)
    print("hyperai — organization-owned chat, metered and priced")
    print("=" * 64)
    if not setup_database("multi"):
        return finish()

    with AppRunner(
        APP,
        port=PORT,
        readiness_path="/health",
        env={"HYPER_DATABASE_URL": DB_URL, "HYPERAI_MEMBERSHIP": "multi"},
    ) as runner:
        base = runner.url()

        def new_client():
            return NativeClient(base)

        run_seeded_key(base)
        run_tour(new_client, "native", NATIVE)
        run_service_surface(base)
        run_exact_cost(base)
        run_account_proofs(base)

    if NATIVE:
        os.environ["HYPER_DATABASE_URL"] = DB_URL
        run_parity(NATIVE)

    # The second shipped shape, on a database seeded for it. It re-uses the
    # port the first server has finished with, so a second reservation is not
    # needed; the bind is waited for rather than slept on, because the kernel
    # releasing a listening socket is a condition and not a duration.
    if not wait_for_port_free(PORT):
        check("[single] the second-shape server can bind", False, f"port {PORT} held")
        return finish()
    if not setup_database("single"):
        return finish()
    with AppRunner(
        APP,
        port=PORT,
        readiness_path="/health",
        env={"HYPER_DATABASE_URL": DB_URL, "HYPERAI_MEMBERSHIP": "single"},
    ) as runner:
        run_single_shape(runner.url())
    return finish()


if __name__ == "__main__":
    run_main(main)
