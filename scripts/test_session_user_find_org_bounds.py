"""``SessionUser.find_org`` bounds an id claim before converting it.

What was wrong. ``find_org`` read a claim that missed every slug as an
organization id with ``int(claim)`` whenever it was ASCII digits, whatever its
length. The organizations resolver bounds its claims before calling, but any
other caller — an application reading a header or a URL segment into
``request.user.find_org`` — handed a client-chosen string straight to
``int()``: past the interpreter's digit limit that raises ``ValueError`` (a
500 on the request), and below it the conversion costs time quadratic in the
length of text an attacker picked.

What the fix is. The id form is refused, as a miss, when it has more digits
than a 64-bit row id; the conversion only ever sees a string a row id could be.

What this proves: a 5000-digit claim and a 20-digit claim are misses (None),
not exceptions; a claim with exactly as many digits as the widest integer key is
still converted; a real membership is still found by slug and by id.

# hyper-test: unit
"""

from hyperdjango.auth.user import SessionUser
from hyperdjango.pgtypes import INTEGER_COLUMN_RANGES

#: The widest integer key column: the most digits find_org converts.
_WIDEST_ID = INTEGER_COLUMN_RANGES["BIGINT"][1]
from hyperdjango.testkit import check, finish, run_main


def _user(org_id: int) -> SessionUser:
    return SessionUser(
        {
            "id": 1,
            "username": "alice",
            "active_org_id": org_id,
            "orgs": [
                {
                    "id": org_id,
                    "slug": "acme",
                    "name": "Acme",
                    "default": True,
                    "roles": ["member"],
                }
            ],
            "org_roles": ["member"],
            "org_permissions": [],
        }
    )


def main() -> bool:
    user = _user(42)

    print("\n── An over-long id claim is a miss, not a 500 ──")
    for digits in (5000, 4301, len(str(_WIDEST_ID)) + 1):
        raised = ""
        found = "unset"
        try:
            found = user.find_org("9" * digits)
        except ValueError as exc:
            raised = str(exc)
        check(f"a {digits}-digit claim raises nothing", raised == "", raised)
        check("…and names no organization", found is None)

    print("\n── A claim a row id can be is still converted ──")
    widest = _user(_WIDEST_ID)
    entry = widest.find_org(str(_WIDEST_ID))
    check(
        "a claim with the largest row id's digit count finds its membership",
        entry is not None and entry.id == _WIDEST_ID,
    )
    check("a slug claim finds the membership", user.find_org("acme") is not None)
    by_id = user.find_org("42")
    check("an id claim finds the membership", by_id is not None and by_id.id == 42)
    check("an unknown id claim is a miss", user.find_org("43") is None)
    return finish()


if __name__ == "__main__":
    run_main(main)
