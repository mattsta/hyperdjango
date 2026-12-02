"""Doctor check: will this platform's signing keys still sign tomorrow?

``security/jws_keys`` reads :class:`~hyperdjango.jws.JwsKey` per purpose:
FAIL when a purpose has keys but none valid now (nothing it signs verifies —
every advertisement, receipt and identity document it serves is refused by
its peers); WARN when the current key ends within
:data:`~hyperdjango.jws.ROTATION_WARN` and no successor ends later (peers
must see the next key published a week before it signs); PASS otherwise.
SKIP where the application keeps no keys table, or the run has no database.
"""

from datetime import datetime

from hyperdjango.database import Database
from hyperdjango.doctor._registry import (
    CheckResult,
    CheckStatus,
    DoctorContext,
    doctor_check,
)
from hyperdjango.doctor.database_read import read_database
from hyperdjango.jws import ROTATION_WARN, JwsKey, current_of

_CATEGORY = "security"
_NAME = "jws_keys"


def _result(status: CheckStatus, message: str, hint: str = "") -> CheckResult:
    return CheckResult(
        name=_NAME, category=_CATEGORY, status=status, message=message, hint=hint
    )


async def read_jws_keys(db: Database) -> CheckResult:
    """The check's answer from ``db`` (module docstring)."""
    present = await db.query_val(
        "SELECT to_regclass($1) IS NOT NULL", JwsKey._meta.table
    )
    if not present:
        return _result(CheckStatus.SKIP, "this application keeps no signing keys")
    now: datetime = await db.query_val("SELECT clock_timestamp()")
    rows = await JwsKey.objects.using(db).order_by("purpose", "not_before").all()
    by_purpose: dict[str, list[JwsKey]] = {}
    for row in rows:
        by_purpose.setdefault(row.purpose, []).append(row)
    dead: list[str] = []
    ending: list[str] = []
    for purpose, keys in sorted(by_purpose.items()):
        current = current_of(keys, now)
        if current is None:
            dead.append(purpose)
            continue
        successor = any(
            k.revoked_at is None and k.expires > current.expires for k in keys
        )
        if current.expires - now <= ROTATION_WARN and not successor:
            ending.append(
                f"{purpose}: {current.kid} ends {current.expires.isoformat()}"
            )
    if dead:
        return _result(
            CheckStatus.FAIL,
            f"no signing key is valid now for: {', '.join(dead)}",
            "Generate a key (hyperdjango.jws.generate_key) — every token these "
            "purposes serve is refused until one is valid.",
        )
    if ending:
        return _result(
            CheckStatus.WARN,
            f"current key ending with no successor — {'; '.join(ending)}",
            "Generate the successor now (hyperdjango.jws.generate_key with a "
            "not_before at least a week ahead) so peers see it published "
            "before it signs.",
        )
    return _result(
        CheckStatus.PASS,
        f"{len(by_purpose)} purpose(s) sign with a valid key and a successor in time",
    )


@doctor_check(_CATEGORY, _NAME, order=27)
def check_jws_keys(ctx: DoctorContext) -> list[CheckResult]:
    """Every purpose's current signing key is valid and has a successor in
    time (module docstring)."""
    return read_database(ctx, _CATEGORY, _NAME, read_jws_keys)
