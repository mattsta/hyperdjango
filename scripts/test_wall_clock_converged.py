"""Every converted wall-clock read moves with the platform clock.

What was wrong: 98 shipped sites read ``datetime.now(UTC)``, the job engine
wrapped the same call in ``jobs.db.utcnow``, the timeline in ``_utcnow``, and
some fifty more read ``time.time()`` for an instant -- none of which
``testkit.clock.shifted_wall_clock`` moves. Under a moved clock an
organization invitation expired on real time while the trial it granted ended
on shifted time; a login lockout, a reset token and a Retry-After date were
judged against a clock the rest of the platform had left behind.

What the fix is: every wall-clock read is ``hyperdjango.clock`` --
``utc_now()`` for an instant, ``unix_time()`` for a ``time.time()``-shaped
number, ``local_now()`` for the host's local wall clock -- and a duration is
``time.monotonic()``. ``tests/test_wall_clock_through_the_platform.py`` refuses
every other route.

This proves, with the clock moved forward a day (and a year): the three clock
spellings move together; ``formats.now()`` and a release stamp move; a
password-reset token made before the move has expired after it; a login
lockout's failures age out of the window; a Retry-After HTTP-date that was a
minute ahead is in the past; a cron's default "after" is the moved clock;
a release stamp minted a year later carries the later year.

Measured peak RSS: ~140 MB.

# hyper-test: unit
"""

from datetime import UTC, timedelta
from email.utils import format_datetime

from hyperdjango.auth.password_reset import PasswordResetTokenGenerator
from hyperdjango.auth.sessions import InProcessLoginLockout
from hyperdjango.clock import local_now, unix_time, utc_now
from hyperdjango.formats import now as formats_now
from hyperdjango.jobs.cron import next_cron_run
from hyperdjango.ratelimit_client import parse_retry_after
from hyperdjango.testkit import check, finish, override_setting, run_main
from hyperdjango.testkit.clock import shifted_wall_clock
from hyperdjango.versioning import mint_release_stamp, parse_release_stamp

DAY = timedelta(days=1)


class _ResetUser:
    """The user shape a reset token reads: an id and a password hash."""

    id = 7
    password_hash = "argon2id$fixed"
    last_login = None


def main() -> bool:
    real = utc_now()
    reset = PasswordResetTokenGenerator("k" * 48, timeout=3600)
    token = reset.make_token(_ResetUser())
    check("a fresh reset token is valid", reset.check_token(_ResetUser(), token))
    lockout = InProcessLoginLockout()
    for _ in range(3):
        lockout.record("10.0.0.1", 600.0)
    check("three failures lock the address", lockout.blocked("10.0.0.1", 3, 600.0))
    retry_date = format_datetime(
        real.astimezone(UTC) + timedelta(minutes=1), usegmt=True
    )
    check(
        "a Retry-After a minute ahead asks to wait", parse_retry_after(retry_date) > 0
    )
    with shifted_wall_clock() as clock:
        clock.advance(DAY)
        moved = utc_now()
        check("utc_now moved a day", moved - real >= DAY, str(moved - real))
        check("unix_time moved with it", abs(unix_time() - moved.timestamp()) < 5.0)
        check(
            "local_now is the same instant",
            abs((local_now() - moved).total_seconds()) < 5.0,
        )
        with override_setting("USE_TZ", True):
            check("formats.now() moved", formats_now() - real >= DAY)
        with override_setting("USE_TZ", False):
            naive = formats_now()
            check(
                "formats.now() without USE_TZ is the moved local wall",
                naive.tzinfo is None
                and abs((naive - local_now().replace(tzinfo=None)).total_seconds())
                < 5.0,
            )
        check(
            "a reset token made a day ago (timeout 1h) has expired",
            not reset.check_token(_ResetUser(), token),
        )
        check(
            "the lockout's failures aged out of its window",
            not lockout.blocked("10.0.0.1", 3, 600.0),
        )
        check(
            "the Retry-After date is now in the past",
            parse_retry_after(retry_date) == 0,
        )
        hourly = next_cron_run("0 * * * *", "UTC")
        check(
            "a cron's next tick counts from the moved clock",
            moved < hourly <= moved + timedelta(hours=1),
            hourly.isoformat(),
        )
        clock.advance(timedelta(days=366))
        stamp = parse_release_stamp(mint_release_stamp())
        check(
            "a release stamp is minted on the moved clock",
            stamp.year > real.year,
            str(stamp),
        )
    return finish()


if __name__ == "__main__":
    run_main(main)
