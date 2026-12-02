# hyper-test: e2e
"""The e2e client's header and cookie contract, against a live server.

Two defects in ``hyperdjango.testkit.e2e`` made a test lie about the server it
was driving, so both are pinned here against a real one:

- a response that sets TWO cookies (a session and a CSRF cookie in the same
  turn) must yield BOTH from ``E2EResponse.cookies`` and land both in a
  ``Session``'s jar — a flat header dict keeps only the last Set-Cookie,
- a caller-supplied ``content-type`` must win whatever its case, so a form body
  posted with a lowercase header is parsed by the server as a form and not as
  JSON.

The app under test is defined in this module: the runner imports it by name,
so there is no service to keep in step with the checks.

Run: uv run hyper-test e2e_helper_headers
"""

from pathlib import Path

from hyperdjango import HyperApp
from hyperdjango.response import Response

app = HyperApp(debug=False)


@app.get("/two-cookies")
async def two_cookies(request):
    """One response, two cookies — the shape a login turn produces."""
    response = Response.json({"ok": True})
    response.set_cookie("sessionid", "sess-value", path="/")
    response.set_cookie("csrftoken", "csrf-value", path="/", httponly=False)
    return response


@app.post("/echo")
async def echo(request):
    """Report how the SERVER read the body, not how the client meant it."""
    form = await request.form()
    return {
        "content_type": request.headers.get("content-type", ""),
        "form": {key: values[0] for key, values in (form or {}).items()},
        "raw": request.body.decode("utf-8", errors="replace"),
    }


def main() -> bool:
    from e2e_helper import TEST_PORTS, AppRunner, Session, http_get, http_post

    from hyperdjango.testkit import check, finish

    with AppRunner(
        "test_e2e_helper_headers:app",
        port=TEST_PORTS["e2e_helper_headers"],
        readiness_path="/two-cookies",
        env={"PYTHONPATH": str(Path(__file__).resolve().parent)},
    ) as runner:
        print("\n── every Set-Cookie is parsed ──")
        resp = http_get(runner.url("/two-cookies"))
        check(
            "a two-cookie response yields both cookies",
            resp.cookies == {"sessionid": "sess-value", "csrftoken": "csrf-value"},
            str(resp.cookies),
        )
        check(
            "the raw Set-Cookie values are kept in order",
            len(resp.set_cookies) == 2 and resp.set_cookies[0].startswith("sessionid="),
            str(resp.set_cookies),
        )

        session = Session(runner.url())
        session.get("/two-cookies")
        check(
            "a Session merges every cookie into its jar",
            session.cookie_jar.get("sessionid") == "sess-value"
            and session.cookie_jar.get("csrftoken") == "csrf-value",
            str(session.cookie_jar),
        )

        print("\n── the caller's content-type wins ──")
        resp = http_post(
            runner.url("/echo"),
            body="a=1&b=2",
            headers={"content-type": "application/x-www-form-urlencoded"},
        )
        body = resp.json
        check(
            "a lowercase content-type is not overridden by the JSON default",
            body["content_type"] == "application/x-www-form-urlencoded",
            body["content_type"],
        )
        check(
            "the server parses the body as the form it is",
            body["form"] == {"a": "1", "b": "2"},
            str(body["form"]),
        )

        resp = http_post(runner.url("/echo"), body={"a": 1})
        check(
            "with no caller header the JSON default still applies",
            resp.json["content_type"] == "application/json",
            resp.json["content_type"],
        )

        resp = http_post(
            runner.url("/echo"),
            body="a=1",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        check(
            "the canonical spelling wins too",
            resp.json["content_type"] == "application/x-www-form-urlencoded",
            resp.json["content_type"],
        )

    return finish()


if __name__ == "__main__":
    from hyperdjango.testkit import run_main

    run_main(main)
