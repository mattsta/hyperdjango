#!/usr/bin/env python3
# hyper-test: e2e
"""Every HyperPager page, accessible and inside its load budget (plan row D8).

Against the running service, signed in as the seeded lead, every page is
fetched as a browser would and parsed (the standard library's
``html.parser``). Each must hold the rules of the WCAG / axe checks that apply
to server-rendered HTML:

* the document states its language (``<html lang>``) and a non-empty
  ``<title>``; it has one ``<main>`` and a labelled ``<nav>``;
* it has one ``<h1>``, and no heading skips a level after it;
* every form control a person operates (input, select, textarea — not hidden,
  submit or button inputs) has a label: a ``<label for>`` naming its id, a
  ``<label>`` around it, or ``aria-label`` / ``aria-labelledby``;
* every button and every link has text or an ``aria-label``; every image has
  ``alt``; every table header cell has ``scope``;
* no two elements share an ``id``.

The load budget is what decides Largest Contentful Paint on these pages —
server-rendered, the largest element is text in the HTML itself: the
document is at most :data:`HTML_BUDGET_BYTES` and nothing blocks rendering
in ``<head>`` (scripts load at the end of the body, styles are inline), so
the first paint needs the one HTML response and nothing after it.

Usage:
    uv run hyper-test e2e_hyperpager_a11y
"""

import os
import sys
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import (  # noqa: E402
    SEED_PASSWORD,
    TEST_PORTS,
    AppRunner,
    HyperSetupError,
    Session,
    hyper_setup,
    service_app,
    service_seed,
)

from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.reads import field as read  # noqa: E402
from hyperdjango.testkit.reads import objs

PORT = TEST_PORTS["hyperpager_a11y"]
APP = service_app("hyperpager")
SEED = service_seed("hyperpager")

# env-boundary: suite-local database locator, the same one every service e2e
# file resolves, not a framework configuration read.
DB_URL = isolated_database_url()

IN_ACME = {"x-org-id": "acme"}
HTML_BUDGET_BYTES = 128 * 1024
"""The most bytes a page's HTML may be."""
_UNLABELLED_TYPES = frozenset({"hidden", "submit", "button", "reset", "image"})
_HEADINGS = ("h1", "h2", "h3", "h4", "h5", "h6")


@dataclass(slots=True)
class _Open:
    tag: str
    attrs: dict[str, str]
    text: list[str] = field(default_factory=list)


# Not slotted: HTMLParser keeps its own per-instance parse state.
@dataclass
class PageAudit(HTMLParser):
    """Everything one page's markup says about its accessibility."""

    findings: list[str] = field(default_factory=list)
    lang: str = ""
    title: list[str] = field(default_factory=list)
    mains: int = 0
    navs_labelled: int = 0
    headings: list[int] = field(default_factory=list)
    ids: dict[str, int] = field(default_factory=dict)
    label_for: set[str] = field(default_factory=set)
    controls: list[tuple[str, dict[str, str], bool]] = field(default_factory=list)
    head_blockers: list[str] = field(default_factory=list)
    _stack: list[_Open] = field(default_factory=list)
    _in_head: bool = False
    _in_title: bool = False
    _label_depth: int = 0

    def __post_init__(self) -> None:
        HTMLParser.__init__(self, convert_charrefs=True)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        named = {k: (v or "") for k, v in attrs}
        if "id" in named:
            self.ids[named["id"]] = self.ids.get(named["id"], 0) + 1
        if tag == "html":
            self.lang = named.get("lang", "")
        elif tag == "head":
            self._in_head = True
        elif tag == "title":
            self._in_title = True
        elif tag == "main":
            self.mains += 1
        elif tag == "nav" and named.get("aria-label"):
            self.navs_labelled += 1
        elif tag in _HEADINGS:
            self.headings.append(int(tag[1]))
        elif tag == "label":
            self._label_depth += 1
            if named.get("for"):
                self.label_for.add(named["for"])
        elif tag in ("input", "select", "textarea"):
            if tag != "input" or named.get("type", "text") not in _UNLABELLED_TYPES:
                self.controls.append((tag, named, self._label_depth > 0))
        elif tag == "img" and "alt" not in named:
            self.findings.append(f"an image without alt: {named.get('src', '')}")
        elif tag == "th" and "scope" not in named:
            self.findings.append("a table header cell without scope")
        # Render-blocking as Lighthouse counts it: a resource the parser must
        # fetch before it paints — an external script without defer or async,
        # an external stylesheet. An inline script needs no request.
        if (
            self._in_head
            and tag == "script"
            and named.get("src")
            and "defer" not in named
            and "async" not in named
        ):
            self.head_blockers.append(f"script {named['src']}")
        if self._in_head and tag == "link" and named.get("rel") == "stylesheet":
            self.head_blockers.append(f"stylesheet {named.get('href', '')}")
        if tag in ("button", "a"):
            self._stack.append(_Open(tag, named))

    def handle_endtag(self, tag: str) -> None:
        if tag == "head":
            self._in_head = False
        elif tag == "title":
            self._in_title = False
        elif tag == "label":
            self._label_depth = max(0, self._label_depth - 1)
        if tag in ("button", "a") and self._stack and self._stack[-1].tag == tag:
            opened = self._stack.pop()
            text = "".join(opened.text).strip()
            if not text and not opened.attrs.get("aria-label"):
                what = opened.attrs.get("href", opened.attrs.get("id", ""))
                self.findings.append(f"a {tag} with no accessible name: {what}")

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title.append(data)
        for opened in self._stack:
            opened.text.append(data)

    def verdict(self) -> list[str]:
        """Every rule this page breaks."""
        found = list(self.findings)
        if not self.lang:
            found.append("<html> states no lang")
        if not "".join(self.title).strip():
            found.append("an empty <title>")
        if self.mains != 1:
            found.append(f"{self.mains} <main> elements")
        if self.navs_labelled < 1:
            found.append("no labelled <nav>")
        if self.headings.count(1) != 1:
            found.append(f"{self.headings.count(1)} <h1> elements")
        for before, after in zip(self.headings, self.headings[1:], strict=False):
            if after > before + 1:
                found.append(f"a heading skips from h{before} to h{after}")
        for tag, attrs, wrapped in self.controls:
            if not (
                wrapped
                or attrs.get("id", "") in self.label_for
                or attrs.get("aria-label")
                or attrs.get("aria-labelledby")
            ):
                found.append(f"an unlabelled {tag}: {attrs.get('name', '')}")
        found += [f"id {i!r} used {n} times" for i, n in self.ids.items() if n > 1]
        found += [f"render-blocking {b} in <head>" for b in self.head_blockers]
        return found


def audit(body: str) -> list[str]:
    page = PageAudit()
    page.feed(body)
    page.close()
    return page.verdict()


def sign_in(base: str) -> Session:
    client = Session(base)
    client.get("/login")
    client.post("/login", {"username": "maya", "password": SEED_PASSWORD}).expect(200)
    client.post("/api/orgs/acme/switch")
    return client


def pages(lead: Session) -> list[str]:
    """Every page of the service, with real ids for the ones that take one."""
    incidents = objs(lead.get("/api/incidents", IN_ACME).expect(200), "results")
    schedules = objs(lead.get("/api/schedules", IN_ACME).expect(200), "results")
    policies = objs(
        lead.get("/api/escalation-policies", IN_ACME).expect(200), "results"
    )
    services = objs(lead.get("/api/services", IN_ACME).expect(200), "results")
    found = [
        "/",
        "/incidents",
        "/oncall",
        "/oncall/me",
        "/schedules",
        "/policies",
        "/policies/new",
        "/services",
        "/analytics",
        "/analytics?group_by=urgency",
        f"/schedules/{read(schedules[0], 'id', int)}",
        f"/policies/{read(policies[0], 'id', int)}",
        f"/services/{read(services[0], 'id', int)}",
    ]
    if incidents:
        incident = read(incidents[0], "id", int)
        found += [f"/incidents/{incident}", f"/incidents/{incident}/postmortem"]
    return found


def trigger(base: str, lead: Session) -> None:
    """One incident, so the pages that show one have one."""
    services = objs(lead.get("/api/services", IN_ACME).expect(200), "results")
    service_id = read(services[0], "id", int)
    key = read(
        lead.post(
            f"/api/services/{service_id}/keys", {"name": "a11y"}, headers=IN_ACME
        ).expect(201),
        "key",
        str,
    )
    Session(base).post(
        "/v2/enqueue",
        {
            "routing_key": key,
            "event_action": "trigger",
            "dedup_key": "a11y-e2e",
            "payload": {"summary": "a11y: disk", "source": "db-1", "severity": "error"},
        },
    ).expect(202)


def tour(base: str) -> None:
    lead = sign_in(base)
    trigger(base, lead)
    for path in pages(lead):
        answer = lead.get(path, IN_ACME)
        broken = (
            audit(answer.body)
            if answer.status == 200
            else [f"answered {answer.status}"]
        )
        check(f"{path}: accessible as served", broken == [], "; ".join(broken))
        size = len(answer.body.encode("utf-8"))
        check(
            f"{path}: inside the load budget ({size} bytes, nothing render-blocking)",
            size <= HTML_BUDGET_BYTES,
            f"{size} bytes",
        )
    login = Session(base).get("/login")
    check(
        "/login (signed out): accessible as served",
        audit(login.body) == [],
        "; ".join(audit(login.body)),
    )


def test_the_audit_sees_each_rule() -> None:
    """The checker itself, on markup that breaks each rule once."""
    broken = (
        "<html><head><title></title><script src='x.js'></script></head><body>"
        "<main></main><main></main><h1>a</h1><h3>b</h3><h1>c</h1>"
        "<input name='q'><button></button><a href='/x'></a><img src='p.png'>"
        "<table><tr><th>h</th></tr></table><p id='d'></p><p id='d'></p>"
        "</body></html>"
    )
    found = audit(broken)
    expected = [
        "states no lang",
        "an empty <title>",
        "2 <main> elements",
        "no labelled <nav>",
        "2 <h1> elements",
        "skips from h1 to h3",
        "an unlabelled input",
        "a button with no accessible name",
        "a a with no accessible name",
        "an image without alt",
        "without scope",
        "id 'd' used 2 times",
        "render-blocking script",
    ]
    check(
        "the audit finds each rule broken once",
        all(any(e in f for f in found) for e in expected),
        repr(found),
    )
    clean = (
        "<html lang='en'><head><title>t</title></head><body>"
        "<nav aria-label='Primary'><a href='/'>Home</a></nav><main>"
        "<h1>t</h1><h2>s</h2><label for='q'>Q</label><input id='q'>"
        "<label>W <select name='w'></select></label><button>Go</button>"
        "<table><tr><th scope='col'>h</th></tr></table></main></body></html>"
    )
    check(
        "…and nothing on markup that keeps them", audit(clean) == [], repr(audit(clean))
    )


def main() -> bool:
    print("=" * 64)
    print("hyperpager — accessibility and load budget of every page")
    print("=" * 64)
    test_the_audit_sees_each_rule()
    env = {"HYPER_DATABASE_URL": DB_URL}
    try:
        hyper_setup(APP, seed=SEED, drop=True, env={**os.environ, **env})
    except HyperSetupError as exc:
        print(exc)
        check("database set up and seeded", False, str(exc)[:500])
        return finish()
    with AppRunner(APP, port=PORT, readiness_path="/health", env=env) as runner:
        tour(runner.url())
    return finish()


if __name__ == "__main__":
    run_main(main)
