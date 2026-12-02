"""The statements one HyperPager intake issues — the I10 path is bound by
round trips, not CPU (row G4), so this is its instrument.

Provisions a scratch database (drop + seed), boots the application in
process, mints an integration key, and records ``--intakes`` NEW alerts (each
one opens an incident, starts its escalation run and pages) through the real
intake, each inside a per-request profile (``hyperdjango.profiling``), which
captures every statement the database layer sends. Prints the statements per
intake and the statements grouped by their text (first ``--width`` chars),
most frequent first. Writes the same to logs/hyperpager_intake_statements.txt.

    uv run python scripts/count_hyperpager_intake.py
    uv run python scripts/count_hyperpager_intake.py --intakes 20 --width 140
"""

import argparse
import asyncio
import os
import secrets
from collections import Counter
from pathlib import Path

DEFAULT_URL = "postgres://localhost/hyperdjango_bench"
# Before any platform import: settings read the environment when they load.
os.environ.setdefault("HYPER_DATABASE_URL", DEFAULT_URL)
os.environ.setdefault("HYPER_SECRET_KEY", secrets.token_urlsafe(48))
os.environ["HYPERPAGER_INGEST_CEILING_PER_MINUTE"] = "100000000"

from hyperdjango.auth.user import User  # noqa: E402
from hyperdjango.orgs import Organization, org_context  # noqa: E402
from hyperdjango.profiling import end_profile, start_profile  # noqa: E402
from hyperdjango.services_registry import app_path, seed_path  # noqa: E402
from hyperdjango.testkit import hyper_setup  # noqa: E402
lazy from services.hyperpager.app import app
lazy from services.hyperpager.events import INGEST_SCOPE, EventPayload, record_event
lazy from services.hyperpager.models import (
    EventAction,
    IntegrationKey,
    PagerService,
    Severity,
)

LOGS = Path(__file__).resolve().parent.parent / "logs"


async def _count(intakes: int, width: int) -> list[str]:
    per_intake: list[int] = []
    texts: Counter[str] = Counter()
    async with app.lifespan():
        db = app.db
        acme = await Organization.objects.filter(slug="acme").first()
        maya = await User.objects.filter(username="maya").first()
        assert acme is not None and maya is not None
        with org_context(acme.id):
            service = await PagerService.objects.using(db).order_by("id").first()
            assert service is not None
            key = (
                await IntegrationKey.mint(
                    by=maya.id, scopes=INGEST_SCOPE, service_id=service.id, db=db
                )
            ).instance.id
            for n in range(intakes + 1):
                start_profile("POST", "/v2/enqueue")
                await record_event(
                    key,
                    EventAction.TRIGGER,
                    dedup_key=f"count-{n}-{secrets.token_hex(4)}",
                    payload=EventPayload(
                        summary="p99 over budget",
                        source="count",
                        severity=Severity.ERROR,
                    ),
                    db=db,
                )
                profile = end_profile()
                assert profile is not None
                if n == 0:
                    continue  # warm-up: first-use reads (views, generations)
                per_intake.append(len(profile.sql_queries))
                for query in profile.sql_queries:
                    texts[" ".join(query.sql.split())[:width]] += 1
    lines = [
        f"intakes: {intakes}  statements per intake: {per_intake}",
        f"mean: {sum(per_intake) / len(per_intake):.1f}",
        "",
        "count  per-intake  statement",
    ]
    for text, count in texts.most_common():
        lines.append(f"{count:5d}  {count / intakes:9.2f}  {text}")
    return lines


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--intakes", type=int, default=10)
    parser.add_argument("--width", type=int, default=110)
    args = parser.parse_args()
    url = os.environ["HYPER_DATABASE_URL"]
    hyper_setup(
        app_path("hyperpager"),
        seed=seed_path("hyperpager"),
        drop=True,
        env={**os.environ, "HYPER_DATABASE_URL": url},
    )
    lines = asyncio.run(_count(args.intakes, args.width))
    out = LOGS / "hyperpager_intake_statements.txt"
    out.write_text("\n".join(lines) + "\n")
    print("\n".join(lines[:4]))
    print(f"→ {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
