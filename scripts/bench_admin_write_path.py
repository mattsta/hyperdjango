"""HyperAdmin changelist and change-save latency, in process.

Measures the two admin paths a change to how the admin writes can move: the
changelist GET (the read path every admin page view pays) and the change-form
POST (parse, validate, write, audit line, redirect). Each is timed over
``ITERATIONS`` requests, ``RUNS`` times after a warmup; the median per-request
time is reported with the spread of the runs, so a before/after pair is read
against the machine's own noise.

The database is the caller's: point ``DATABASE_URL`` at a scratch database
this script may drop and create its tables in.

Run:
    DATABASE_URL=postgresql://localhost/<scratch> \\
        uv run python scripts/bench_admin_write_path.py --label before
Writes logs/bench_admin_write_path_<label>.json.
"""

import argparse
import asyncio
import json
import os
import statistics
import time
from pathlib import Path
from urllib.parse import urlencode

from hyperdjango import HyperApp
from hyperdjango.admin import ADMIN_SESSION_COOKIE, HyperAdmin
from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.native._crypto import sign_data
from hyperdjango.testing import TestClient

LOGS = Path(__file__).resolve().parent.parent / "logs"
SECRET = "bench-admin-write-path-secret-0123456789"
PASSWORD = "bench-admin-write-path-password"
FORM = {"content-type": "application/x-www-form-urlencoded"}
ROWS = 200
WARMUP = 100
ITERATIONS = 400
RUNS = 5


class BenchWidget(TimestampMixin, Model):
    class Meta:
        table = "bench_admin_widgets"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(max_length=80)
    sku: str = Field(default="", max_length=40)
    qty: int = Field(default=0, ge=0)
    price: float = Field(default=0.0)
    active: bool = Field(default=True)
    notes: str = Field(default="")


def timed(fn, iterations: int) -> float:
    """Microseconds per call over ``iterations`` calls."""
    start = time.perf_counter()
    for i in range(iterations):
        fn(i)
    return (time.perf_counter() - start) / iterations * 1e6


def summary(samples: list[float]) -> dict[str, float]:
    return {
        "median_us": statistics.median(samples),
        "min_us": min(samples),
        "max_us": max(samples),
        "spread_pct": (max(samples) - min(samples)) / statistics.median(samples) * 100,
    }


async def prepare(db: Database) -> tuple[int, list[int]]:
    await drop_rbac_tables(db)
    await ensure_rbac_tables(db)
    await create_table_for_model(BenchWidget, db=db, drop=True)
    checker = PermissionChecker(db)
    root = await checker.create_user("bench-root", PASSWORD, is_superuser=True)
    await checker.set_global_role(root.id, "staff", True)
    ids: list[int] = []
    for i in range(ROWS):
        widget = BenchWidget(name=f"widget {i}", sku=f"SKU-{i}", qty=i, price=i * 1.5)
        await widget.save(db=db)
        ids.append(widget.id)
    return root.id, ids


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--label", required=True)
    args = parser.parse_args()
    url = os.environ["DATABASE_URL"]

    db = Database(url, max_size=4)
    asyncio.run(db.connect())
    set_db(db)
    _root_id, ids = asyncio.run(prepare(db))

    app = HyperApp(title="bench-admin-write-path", debug=False)
    app._db = db
    admin = HyperAdmin(app, prefix="/admin", secret_key=SECRET)
    admin.register(BenchWidget, slug="bench-widgets")
    client = TestClient(app)
    client.post(
        "/admin/login/",
        data=f"username=bench-root&password={PASSWORD}",
        headers=FORM,
    )
    csrf = sign_data(f"csrf:{(client.cookie(ADMIN_SESSION_COOKIE) or '')}", SECRET)

    def changelist(_i: int) -> None:
        resp = client.get("/admin/bench-widgets/")
        assert resp.status == 200, resp.status

    def change(i: int) -> None:
        pk = ids[i % len(ids)]
        body = {
            "_csrf_token": csrf,
            "name": f"widget {pk} rev {i}",
            "sku": f"SKU-{pk}",
            "qty": str(i % 500),
            "price": "2.5",
            "active": "on",
            "notes": "",
        }
        resp = client.post(
            f"/admin/bench-widgets/{pk}/", data=urlencode(body), headers=FORM
        )
        assert resp.status == 302, (resp.status, resp.text()[:300])

    results: dict[str, dict[str, float]] = {}
    for name, fn in (("changelist", changelist), ("change_save", change)):
        timed(fn, WARMUP)
        samples = [timed(fn, ITERATIONS) for _ in range(RUNS)]
        results[name] = summary(samples)
        print(
            f"{name:12s} median {results[name]['median_us']:9.1f} us  "
            f"spread {results[name]['spread_pct']:5.1f}%  "
            f"runs {[round(s, 1) for s in samples]}"
        )

    LOGS.mkdir(exist_ok=True)
    out = LOGS / f"bench_admin_write_path_{args.label}.json"
    out.write_text(json.dumps(results, indent=2))
    print(f"wrote {out}")
    asyncio.run(db.disconnect())


if __name__ == "__main__":
    main()
