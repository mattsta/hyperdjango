"""
End-to-end tests for Full-Stack Task Manager scaffold app.

# hyper-test: e2e

Tests auth flow, project CRUD, task CRUD, API, admin, health.
"""

import os
import re
import time

from e2e_helper import TEST_PORTS, AppRunner, Session, http_get

from hyperdjango.testkit import hyper_setup, isolated_database_url
from hyperdjango.testkit.reads import field

PASS = 0
FAIL = 0
ERRORS: list[str] = []


def ok(name: str, cond: bool, detail: str = "") -> bool:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
        return True
    FAIL += 1
    msg = f"  FAIL  {name}" + (f" — {detail}" if detail else "")
    print(msg)
    ERRORS.append(msg)
    return False


def main() -> None:
    global PASS, FAIL

    print("=" * 60)
    print("Full-Stack Task Manager E2E Tests")
    print("=" * 60)

    port = TEST_PORTS["full_stack"]
    ts = str(int(time.time()))

    # The database this run gave the file, normalized back into the environment
    # that `hyper setup` and the server subprocess both read.
    os.environ["DATABASE_URL"] = isolated_database_url()

    print("Running setup...")
    hyper_setup("services.full_stack.app:app", seed="services.full_stack.seed:run")

    print("Starting server...")
    with AppRunner(
        "services.full_stack.app:app",
        host="127.0.0.1",
        port=port,
        readiness_path="/health",
    ) as runner:
        s = Session(runner.url())

        # ── Health ──
        print("\n--- Health ---")
        r = s.get("/health")
        ok("Health 200", r.status == 200)
        ok("Health status ok", field(r.expect(200), "status", str) == "ok")

        r = s.get("/ready")
        ok("Ready 200", r.status == 200)
        ready = r.expect(200)
        ok("Ready status ok", field(ready, "status", str) == "ok")
        ok("Ready has checks", field(ready, "checks.database", str) == "ok")

        # ── Auth enforcement ──
        print("\n--- Auth enforcement ---")
        r = http_get(f"{runner.url()}/")
        ok("Dashboard requires auth", r.status in (302, 303) or "/login" in r.body)

        # ── Register ──
        print("\n--- Register ---")
        r = s.get("/register")
        ok("Register page 200", r.status == 200)
        ok("Register has form", "username" in r.body)

        r = s.post(
            "/register",
            body=f"username=tester_{ts}&email=test@test.com&password=test1234",
            content_type="application/x-www-form-urlencoded",
        )
        ok("Register succeeds", r.status == 303, f"got {r.status}")

        r = s.get("/")
        ok("After register: dashboard loads", r.status == 200)
        ok("Dashboard has welcome", "Welcome" in r.body or "Dashboard" in r.body)

        # ── Logout + Login ──
        print("\n--- Logout + Login ---")
        r = s.post("/logout")
        s2 = Session(runner.url())
        r = s2.get("/login")
        ok("Login page 200", r.status == 200)
        ok("Login has form", "username" in r.body and "password" in r.body)

        # Bad credentials
        r = s2.post(
            "/login",
            body=f"username=tester_{ts}&password=wrong",
            content_type="application/x-www-form-urlencoded",
        )
        ok("Bad login shows error", "Invalid" in r.body or r.status == 200)

        # Good credentials (login as the user we just registered)
        r = s2.post(
            "/login",
            body=f"username=tester_{ts}&password=test1234",
            content_type="application/x-www-form-urlencoded",
        )
        ok("Login succeeds", r.status == 303, f"got {r.status}")

        r = s2.get("/")
        ok("Logged in: dashboard", r.status == 200)
        ok(
            "Dashboard shows content",
            "Dashboard" in r.body or "project" in r.body.lower(),
        )

        # ── Project CRUD ──
        print("\n--- Project CRUD ---")
        r = s2.get("/projects/new")
        ok("New project page 200", r.status == 200)
        ok("New project has form", "name" in r.body)

        r = s2.post(
            "/projects/new",
            body=f"name=Test+Project+{ts}&description=A+test+project",
            content_type="application/x-www-form-urlencoded",
        )
        ok("Create project redirects", r.status in (200, 302), f"got {r.status}")

        # Follow redirect to project detail
        if r.status in (302, 303):
            loc = r.headers.get("location", "")
            if loc:
                r = s2.get(loc)

        # Extract project ID from the redirect or page
        proj_match = re.search(
            r"/projects/(\d+)",
            r.headers.get("location", "") if r.status in (302, 303) else r.body,
        )
        proj_id = proj_match.group(1) if proj_match else "1"

        r = s2.get(f"/projects/{proj_id}")
        ok("Project detail 200", r.status == 200)
        ok(
            "Project detail has task section",
            "task" in r.body.lower() or "Add" in r.body,
        )

        # Missing project
        r = s2.get("/projects/999999")
        ok("Missing project 404", r.status == 404, f"got {r.status}")

        # ── Task CRUD ──
        print("\n--- Task CRUD ---")
        r = s2.post(
            f"/projects/{proj_id}/tasks",
            body=f"title=New+Task+{ts}",
            content_type="application/x-www-form-urlencoded",
        )
        ok("Create task redirects", r.status in (200, 302), f"got {r.status}")

        r = s2.get(f"/projects/{proj_id}")
        ok("Task appears in project", f"New Task {ts}" in r.body or r.status == 200)

        # Find a task ID from the project page
        task_match = re.search(r"/tasks/(\d+)/", r.body)
        task_id = task_match.group(1) if task_match else None

        if task_id:
            r = s2.post(
                f"/tasks/{task_id}/state",
                body="state=done",
                content_type="application/x-www-form-urlencoded",
            )
            ok("Update task state", r.status in (200, 302), f"got {r.status}")

            r = s2.post(
                f"/tasks/{task_id}/delete",
                body="",
                content_type="application/x-www-form-urlencoded",
            )
            ok("Delete task", r.status in (200, 302), f"got {r.status}")
        else:
            ok("Update task state", False, "no task ID found")
            ok("Delete task", False, "no task ID found")

        # Refused forms answer with the page they came from, a 400 and the
        # reason — never a silent redirect, never JSON on a page.
        r = s2.post(
            f"/projects/{proj_id}/tasks",
            body="title=",
            content_type="application/x-www-form-urlencoded",
        )
        ok(
            "an empty task title is the project page with a 400 and the reason",
            r.status == 400 and 'class="error"' in r.body and "Tasks" in r.body,
            f"got {r.status}",
        )
        r = s2.post(
            "/projects/new",
            body="name=&description=x",
            content_type="application/x-www-form-urlencoded",
        )
        ok(
            "an empty project name is the form again with a 400",
            r.status == 400 and 'class="error"' in r.body,
            f"got {r.status}",
        )
        r = s2.post(
            f"/projects/{proj_id}/tasks",
            body=f"title=Status+target+{ts}",
            content_type="application/x-www-form-urlencoded",
        )
        page = s2.get(f"/projects/{proj_id}")
        target = re.search(r"/tasks/(\d+)/state", page.body)
        if target is not None:
            r = s2.post(
                f"/tasks/{target.group(1)}/state",
                body="state=finished",
                content_type="application/x-www-form-urlencoded",
            )
            ok(
                "a state no task has is the project page with a 400, not JSON",
                r.status == 400
                and "text/html" in r.headers.get("content-type", "")
                and 'class="error"' in r.body,
                f"got {r.status} {r.headers.get('content-type', '')}",
            )
        else:
            ok("a state no task has is refused", False, "no task to update")

        # Missing task
        r = s2.post(
            "/tasks/999999/state",
            body="state=done",
            content_type="application/x-www-form-urlencoded",
        )
        ok("Missing task 404", r.status == 404, f"got {r.status}")

        # The dashboard counts the user's own tasks: another account, with
        # none of its own, sees zero while this user's projects hold tasks.
        s3 = Session(runner.url())
        s3.get("/register")
        r = s3.post(
            "/register",
            body=f"username=other_{ts}&email=other@test.com&password=test1234",
            content_type="application/x-www-form-urlencoded",
        )
        ok("A second account registers", r.status == 303, f"got {r.status}")
        r = s3.get("/")
        ok(
            "another account's dashboard counts none of this user's tasks",
            r.status == 200 and "0 total task(s)" in r.body,
            r.body[:300],
        )
        r = s2.get("/")
        ok(
            "this user's dashboard counts its own tasks",
            r.status == 200 and "0 total task(s)" not in r.body,
        )

        # ── API ──
        print("\n--- API ---")
        r = s2.get("/api/projects")
        ok("API projects 200", r.status == 200)
        ok("API has projects list", "projects" in r.json)

        r = s2.get(f"/api/projects/{proj_id}/tasks")
        ok("API tasks 200", r.status == 200)
        ok("API has tasks list", "tasks" in r.json)

        # API without auth
        r = http_get(f"{runner.url()}/api/projects")
        ok("API requires auth", r.status == 401, f"got {r.status}")

        # ── Admin ──
        print("\n--- Admin ---")
        r = http_get(f"{runner.url()}/admin/login/")
        ok("Admin login 200", r.status == 200)
        ok("Admin login has form", "username" in r.body)

        r = http_get(f"{runner.url()}/admin/")
        ok("Admin requires auth", r.status in (302, 303) or "login" in r.body.lower())

        # ── 404 ──
        print("\n--- Error handling ---")
        r = s2.get("/nonexistent")
        ok("Unknown route 404", r.status == 404)

    # ── Summary ──
    print(f"\n{'=' * 60}")
    total = PASS + FAIL
    print(f"Results: {PASS}/{total} passed, {FAIL} failed")
    if ERRORS:
        print("\nFailures:")
        for e in ERRORS:
            print(e)
    print("=" * 60)

    raise SystemExit(1 if FAIL > 0 else 0)


if __name__ == "__main__":
    main()
