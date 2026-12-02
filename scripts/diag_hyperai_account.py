"""
Why does HyperAI's /account page come back without its content?

The e2e suite reports the page loading with a 200 and then failing every
assertion about what is ON it — the tier row, the API-key table, the revoke
link. A status code and a missing body is not enough to act on: the render
could be aborting part-way, the block could not be merging, or the request
could be landing somewhere else entirely.

This walks the same path the e2e test walks — register, log in, create a key,
fetch /account — and writes down what it actually got: the response status, the
body, and everything the server printed while producing it. A render that
aborted says so in the server's own output, which the e2e harness collects and
then discards when the assertion is the only thing reported.

    uv run --no-sync python scripts/diag_hyperai_account.py

Diagnostic, not a test: it asserts nothing and always exits 0 unless it could
not run at all. Its product is `logs/diag_hyperai_account.txt`.
"""

import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from e2e_helper import TEST_PORTS  # noqa: E402

from hyperdjango.testkit import hyper_setup
from hyperdjango.testkit.e2e import AppRunner, Session, http_post  # noqa: E402

OUT = HERE.parent / "logs" / "diag_hyperai_account.txt"


@dataclass(slots=True)
class Capture:
    """What one request produced, kept whole rather than asserted on."""

    label: str
    status: int
    body: str
    location: str = ""


@dataclass(slots=True)
class Diagnostic:
    captures: list[Capture] = field(default_factory=list)
    server_stdout: list[str] = field(default_factory=list)
    server_stderr: list[str] = field(default_factory=list)

    def record(self, label: str, response: object) -> Capture:
        # `Session` returns its own response type; reading the three fields it
        # documents is the whole interaction with it.
        cap = Capture(
            label, response.status, response.body, response.headers.get("location", "")
        )
        self.captures.append(cap)
        return cap

    def write(self, path: Path) -> None:
        lines: list[str] = []
        for cap in self.captures:
            lines.append("=" * 70)
            lines.append(
                f"{cap.label}: status={cap.status} "
                f"location={cap.location!r} bytes={len(cap.body)}"
            )
            lines.append("-" * 70)
            lines.append(cap.body)
            lines.append("")
        lines.append("=" * 70)
        lines.append("SERVER STDOUT")
        lines.append("=" * 70)
        lines.extend(self.server_stdout)
        lines.append("")
        lines.append("=" * 70)
        lines.append("SERVER STDERR")
        lines.append("=" * 70)
        lines.extend(self.server_stderr)
        path.write_text("\n".join(lines), encoding="utf-8")


def main() -> int:
    hyper_setup("services.hyperai.app:app", seed="services.hyperai.seed:run")

    diag = Diagnostic()
    stamp = str(int(time.time()))
    with AppRunner(
        "services.hyperai.app:app",
        host="127.0.0.1",
        port=TEST_PORTS["hyperai_workflow"],
    ) as runner:
        session = Session(runner.url())
        diag.record("GET /register", session.get("/register"))
        diag.record(
            "POST /register",
            session.post(
                "/register",
                body=f"username=diag{stamp}&email=diag{stamp}@test.com"
                f"&password=testpass123",
                content_type="application/x-www-form-urlencoded",
            ),
        )
        # The e2e walks the whole chat flow before it ever looks at the account
        # page, so the replay has to as well: a defect that only shows up after
        # a conversation has been created, streamed to and deleted is invisible
        # to a replay that skips straight to the account page.
        new_chat = diag.record("GET /chat/new", session.get("/chat/new"))
        cid = ""
        if new_chat.location and "/chat/" in new_chat.location:
            cid = new_chat.location.split("/chat/")[-1]
            diag.record(f"GET /chat/{cid}", session.get(f"/chat/{cid}"))
            diag.record(
                f"POST /chat/{cid}/send",
                session.post(
                    f"/chat/{cid}/send",
                    body="content=Hello+from+diag",
                    content_type="application/x-www-form-urlencoded",
                ),
            )
        diag.record("GET /chat/ZZZINVALID999", session.get("/chat/ZZZINVALID999"))
        if cid:
            diag.record(
                f"POST /chat/{cid}/delete",
                session.post(
                    f"/chat/{cid}/delete",
                    body="",
                    content_type="application/x-www-form-urlencoded",
                ),
            )
            diag.record(f"GET /chat/{cid} (deleted)", session.get(f"/chat/{cid}"))

        # The page is fetched BEFORE any key exists, and a create that 400s
        # precedes the create whose key goes missing.
        diag.record("GET /account (no keys yet)", session.get("/account"))
        diag.record(
            "POST /api-keys/create",
            session.post(
                "/api-keys/create",
                body="name=diagnostic",
                content_type="application/x-www-form-urlencoded",
            ),
        )
        diag.record("GET /account (after create)", session.get("/account"))

        # The e2e USES the key against the API before it looks for the revoke
        # link, and that request updates the key row (last used, usage). If the
        # update is what makes the key stop matching `is_active=True`, the
        # account page loses its only row and the link with it.
        created = diag.captures[-2].body
        match = re.search(r"(sk_org_[A-Za-z0-9._]+)", created)
        if match:
            api_response = http_post(
                runner.url("/api/v1/chat/completions"),
                body={
                    "messages": [{"role": "user", "content": "diag"}],
                    "stream": False,
                },
                headers={"Authorization": f"Bearer {match.group(1)}"},
            )
            diag.record("POST /api/v1/chat/completions (bearer)", api_response)
            diag.record("GET /account (after API use)", session.get("/account"))
        else:
            print("no key found in the create response — later steps skipped")

        diag.record(
            "POST /api-keys/create (blank, 400)",
            session.post(
                "/api-keys/create",
                body="name=",
                content_type="application/x-www-form-urlencoded",
            ),
        )
        diag.record(
            "POST /api-keys/create (named, after the 400)",
            session.post(
                "/api-keys/create",
                body="name=second",
                content_type="application/x-www-form-urlencoded",
            ),
        )

        # The e2e suite does these two BETWEEN creating a key and looking for
        # its revoke link, and it is the revoke link that goes missing there.
        # Replaying the same order is the only way to tell whether the page or
        # the sequence is what differs.
        diag.record(
            "POST /logout",
            session.post(
                "/logout", body="", content_type="application/x-www-form-urlencoded"
            ),
        )
        session.get("/login")  # CSRF
        diag.record(
            "POST /login",
            session.post(
                "/login",
                body=f"username=diag{stamp}&password=testpass123",
                content_type="application/x-www-form-urlencoded",
            ),
        )
        diag.record("GET /account (after re-login)", session.get("/account"))
        diag.record(
            "POST /api-keys/create (blank name)",
            session.post(
                "/api-keys/create",
                body="name=",
                content_type="application/x-www-form-urlencoded",
            ),
        )
        diag.record("GET /account (after 400)", session.get("/account"))

        # Read the server's own output AFTER the requests, while the runner is
        # still alive and its streaming threads have had the traffic.
        time.sleep(0.5)
        diag.server_stdout = list(runner._stdout_lines)
        diag.server_stderr = list(runner._stderr_lines)

    diag.write(OUT)
    for cap in diag.captures:
        print(
            f"{cap.label:<28} status={cap.status:<4} bytes={len(cap.body):<7} "
            f"location={cap.location!r}"
        )
    print(
        f"\nserver stdout lines: {len(diag.server_stdout)}, "
        f"stderr lines: {len(diag.server_stderr)}"
    )
    print(f"-> {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
