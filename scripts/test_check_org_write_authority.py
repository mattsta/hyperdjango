#!/usr/bin/env python3
# hyper-test: unit
"""The single-membership-authority gate catches a planted second writer.

The gate named after the layer's headline guarantee — one write authority for
memberships — had six checks and none of them mentioned ``Membership`` or
``OrgService``. A direct ``Membership(...).save()``, a
``Membership.objects.create(...)`` or a raw ``INSERT INTO hyper_memberships``
anywhere in the tree passed it untouched, and it scanned ``hyperdjango/`` only,
so ``services/`` and ``scripts/`` were invisible to it. The shipped code was
clean; nothing held it there.

A gate is only worth what its detector proves, so this file plants each bypass
shape in a temporary tree and asserts the checker reports it AND names the line
it is on:

  * constructing an authority model,
  * a write verb on its manager or a chained queryset,
  * ``.save()`` on a local bound to an authority row,
  * ``INSERT``/``UPDATE``/``DELETE`` naming an authority table in SQL text,
  * the same shapes for ``Organization`` rows, which the gate did not cover —
    so a service could take an organization out of service by writing the row
    itself, with no generation bump, signal, key-cache drop or audit row,
  * a status-timeline write of the layer's own lifecycle (``set_status`` /
    ``clear_status`` with its categories or on a bound organization or
    membership row, the timeline manager's verbs naming its entities),

that the ``# authority-write:`` marker is the only way past, and that the two
ways a gate goes quietly wrong — matching a same-named class from elsewhere in
the tree, and flagging the authority's own writes — do not happen.

Run: uv run hyper-test check_org_write_authority
"""

import pathlib
import subprocess
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import check_org_write_authority as gate  # noqa: E402
from _treescan import shipped

from hyperdjango.testkit import check, finish, run_main  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parent.parent
CHECKER = ROOT / "scripts" / "check_org_write_authority.py"

_IMPORT = "from hyperdjango.orgs import Membership\n"


def _reasons(source: str, rel: str = "services/x/app.py") -> list[str]:
    return [v.reason for v in gate.check_source(source, rel)]


def _linenos(source: str, rel: str = "services/x/app.py") -> list[int]:
    return [v.lineno for v in gate.check_source(source, rel)]


# ── Each bypass shape is caught, and located ─────────────────────────────────


def test_construction() -> None:
    source = _IMPORT + "\n\ndef f(user, org):\n    row = Membership(user_id=1)\n"
    check(
        "constructing a membership is a write",
        len(_reasons(source)) == 1,
        str(_reasons(source)),
    )
    check("and it names the line", _linenos(source) == [5], str(_linenos(source)))


def test_manager_verbs() -> None:
    for verb in ("create", "bulk_create", "update_or_create", "delete"):
        source = (
            _IMPORT + f"\n\nasync def f():\n    await Membership.objects.{verb}()\n"
        )
        check(f"Membership.objects.{verb}() is a write", len(_reasons(source)) == 1)


def test_chained_queryset_write() -> None:
    source = (
        _IMPORT + "\n\nasync def f(org):\n"
        "    await Membership.objects.filter(org_id=org.id).delete()\n"
    )
    check(
        "a write on a chained queryset is a write",
        _reasons(source) and "delete" in _reasons(source)[0],
        str(_reasons(source)),
    )


def test_save_on_a_bound_row() -> None:
    source = (
        _IMPORT + "\n\nasync def f(org):\n"
        "    row = await Membership.objects.filter(org_id=org.id).first()\n"
        "    row.state = 'suspended'\n"
        "    await row.save()\n"
    )
    check(
        "save() on a local bound to a membership is a write",
        _linenos(source) == [7],
        str(gate.check_source(source, "services/x/app.py")),
    )


def test_organization_rows_have_one_writer() -> None:
    """An organization row written around the service skips its generation
    bump, its slug lock, its signal and its audit row."""
    header = "from hyperdjango.orgs.models import Organization\n\n\n"
    for body in (
        "def f():\n    Organization(slug='acme', name='Acme')\n",
        "async def f():\n    await Organization.objects.create(slug='acme')\n",
        "async def f(org_id):\n"
        "    await Organization.objects.filter(id=org_id).update(owner_user_id=2)\n",
        "async def f(org_id):\n"
        "    row = await Organization.objects.filter(id=org_id).first()\n"
        "    await row.save()\n",
    ):
        check(
            f"an Organization write is caught: {body.splitlines()[1].strip()[:50]}",
            len(_reasons(header + body)) == 1,
            str(_reasons(header + body)),
        )
    check(
        "reading organizations is not writing them",
        _reasons(
            header
            + "async def f():\n    await Organization.objects.filter(id=1).first()\n"
        )
        == [],
    )
    check(
        "OrgService writes organizations",
        gate.check_source(
            header
            + "async def f():\n    await Organization.objects.create(slug='a')\n",
            "hyperdjango/orgs/service.py",
        )
        == [],
    )


def test_org_status_timeline_has_one_writer() -> None:
    """Taking an organization out of service (or a member) is the service's:
    a timeline write elsewhere skips the generation bump, the key-cache drop,
    the signal and the audit row that make it take effect."""
    header = (
        "from hyperdjango.orgs.models import (\n"
        "    LIFECYCLE, ORG_ENTITY, SUSPENSION, Organization, Membership,\n"
        ")\n\n\n"
    )
    for body in (
        "async def f(org):\n    await org.set_status(LIFECYCLE, 'deactivated')\n",
        "async def f(org):\n    await org.clear_status(SUSPENSION)\n",
        "async def f(org):\n    await org.set_status(category=SUSPENSION, status='x')\n",
        "async def f(m_id):\n"
        "    m = await Membership.objects.filter(id=m_id).first()\n"
        "    await m.set_status('lifecycle', 'suspended')\n",
        "async def f(tl, org_id):\n"
        "    await tl.add_event(ORG_ENTITY, org_id, 'lifecycle', 'deactivated')\n",
        "async def f(tl, org_id):\n"
        "    await tl.end_status('organization', org_id, 'suspension')\n",
    ):
        lines = body.splitlines()
        check(
            f"an org status write is caught: {lines[-1].strip()[:55]}",
            len(_reasons(header + body)) == 1,
            str(_reasons(header + body)),
        )
    check(
        "another entity's status is not the organization layer's",
        _reasons(
            header + "async def f(tenant, tl):\n"
            "    await tenant.set_status('lifecycle', 'suspended')\n"
            "    await tl.add_event('tenant', 1, 'lifecycle', 'suspended')\n"
        )
        == [],
    )
    check(
        "a justified fixture write passes",
        _reasons(
            header + "async def f(org):\n"
            "    # authority-write: the key middleware is tested against an "
            "out-of-service organization on its own\n"
            "    await org.set_status(LIFECYCLE, 'deactivated')\n"
        )
        == [],
    )
    check(
        "the service writes the timeline",
        gate.check_source(
            header
            + "async def f(org):\n    await org.set_status(LIFECYCLE, 'deactivated')\n",
            "hyperdjango/orgs/service.py",
        )
        == [],
    )


def test_raw_sql_for_every_authority_table() -> None:
    for table in (
        "hyper_organizations",
        "hyper_memberships",
        "hyper_user_groups",
        "hyper_subscription_periods",
        "hyper_org_invites",
    ):
        for statement in (
            f"INSERT INTO {table} (a) VALUES (1)",
            f"UPDATE {table} SET a = 1",
            f"DELETE FROM {table} WHERE a = 1",
        ):
            source = f'async def f(db):\n    await db.execute("{statement}")\n'
            check(
                f"{statement.split()[0]} {table} is a write",
                len(_reasons(source)) == 1,
                str(_reasons(source)),
            )


def test_multi_line_sql_is_located_at_its_own_line() -> None:
    source = (
        "async def f(db):\n"
        "    await db.execute(\n"
        '        "DELETE FROM hyper_memberships WHERE org_id IN "\n'
        '        "(SELECT id FROM hyper_organizations)"\n'
        "    )\n"
    )
    check(
        "a split SQL literal is reported on the line holding the verb",
        _linenos(source) == [3],
        str(_linenos(source)),
    )


# ── The marker is the only way past ──────────────────────────────────────────


def test_marker_clears_a_model_write() -> None:
    source = (
        _IMPORT + "\n\nasync def f():\n"
        "    # authority-write: the subject is the table's own unique constraint\n"
        "    await Membership.objects.create(user_id=1, org_id=1)\n"
    )
    check(
        "a justified model write passes", _reasons(source) == [], str(_reasons(source))
    )


def test_marker_clears_sql_from_anywhere_in_the_statement() -> None:
    source = (
        "async def f(db):\n"
        "    # authority-write: the refused write IS the assertion about the index\n"
        "    await db.execute(\n"
        '        "UPDATE hyper_memberships SET is_default = TRUE WHERE id = $1", 1\n'
        "    )\n"
    )
    check(
        "a marker above the statement covers the SQL inside it",
        _reasons(source) == [],
        str(_reasons(source)),
    )


def test_a_bare_marker_does_not_count() -> None:
    source = (
        _IMPORT + "\n\nasync def f():\n"
        "    # authority-write\n"
        "    await Membership.objects.create(user_id=1, org_id=1)\n"
    )
    check(
        "a marker with no reason is not a justification",
        len(_reasons(source)) == 1,
        str(_reasons(source)),
    )


def test_a_detached_comment_does_not_vouch() -> None:
    source = (
        _IMPORT + "\n\nasync def f():\n"
        "    # authority-write: belongs to something else entirely\n"
        "\n"
        "    await Membership.objects.create(user_id=1, org_id=1)\n"
    )
    check(
        "a marker separated by a blank line does not launder the write below it",
        len(_reasons(source)) == 1,
        str(_reasons(source)),
    )


# ── The two ways a gate goes quietly wrong ───────────────────────────────────


def test_a_same_named_class_from_elsewhere_is_not_the_authority() -> None:
    for source in (
        "from hyperdjango.channels import Subscription\n"
        "\n\ndef f():\n    return Subscription(id=1, channel_name='room')\n",
        "from services.hyperticket.models import TeamMembership\n"
        "\n\nasync def f():\n    await TeamMembership.objects.create(team_id=1)\n",
    ):
        check(
            "a class that only shares a word is not an authority model",
            _reasons(source) == [],
            str(_reasons(source)),
        )


def test_reads_are_not_writes() -> None:
    source = (
        _IMPORT + "\n\nasync def f(org):\n"
        "    rows = await Membership.objects.filter(org_id=org.id).all()\n"
        "    n = await Membership.objects.count()\n"
        "    return rows, n\n"
    )
    check(
        "reading memberships is not a write",
        _reasons(source) == [],
        str(_reasons(source)),
    )


def test_the_authority_may_write_its_own_rows() -> None:
    source = (
        _IMPORT + "\n\nasync def f(tx):\n"
        "    await Membership.objects.create(user_id=1, org_id=1)\n"
        '    await tx.execute("UPDATE hyper_memberships SET state = $1", "active")\n'
    )
    check(
        "OrgService writes memberships",
        gate.check_source(source, "hyperdjango/orgs/service.py") == [],
        str(_reasons(source, "hyperdjango/orgs/service.py")),
    )
    check(
        "and PermissionChecker writes role grants",
        gate.check_source(
            'async def f(tx):\n    await tx.execute("INSERT INTO hyper_user_groups (a) VALUES (1)")\n',
            "hyperdjango/auth/permissions.py",
        )
        == [],
    )
    check(
        "but the role table is not OrgService's to write",
        len(
            gate.check_source(
                'async def f(tx):\n    await tx.execute("INSERT INTO hyper_user_groups (a) VALUES (1)")\n',
                "hyperdjango/orgs/service.py",
            )
        )
        == 1,
    )


# ── The gate as a program: a planted file fails the run and is named ─────────


def test_a_planted_file_fails_the_command() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tree = pathlib.Path(tmp)
        (tree / "services" / "rogue").mkdir(parents=True)
        planted = tree / "services" / "rogue" / "app.py"
        planted.write_text(
            "from hyperdjango.orgs import Membership\n"
            "\n"
            "\n"
            "async def join_everyone(user_id, org_id):\n"
            "    await Membership.objects.create(user_id=user_id, org_id=org_id)\n",
            encoding="utf-8",
        )
        proc = subprocess.run(
            [sys.executable, str(CHECKER), "services"],
            cwd=tmp,
            capture_output=True,
            text=True,
        )
    check(
        "the command exits non-zero on a planted bypass",
        proc.returncode == 1,
        f"rc={proc.returncode} out={proc.stdout!r}",
    )
    check(
        "and names the file and the line",
        "services/rogue/app.py:5:" in proc.stdout,
        proc.stdout,
    )
    check(
        "and says which authority was bypassed",
        "write authority" in proc.stdout,
        proc.stdout,
    )


def test_a_clean_tree_passes_the_command() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tree = pathlib.Path(tmp)
        (tree / "services" / "clean").mkdir(parents=True)
        (tree / "services" / "clean" / "app.py").write_text(
            "from hyperdjango.orgs import Membership\n"
            "\n"
            "\n"
            "async def roster(org_id):\n"
            "    return await Membership.objects.filter(org_id=org_id).all()\n",
            encoding="utf-8",
        )
        proc = subprocess.run(
            [sys.executable, str(CHECKER), "services"],
            cwd=tmp,
            capture_output=True,
            text=True,
        )
    check(
        "a tree that only reads passes",
        proc.returncode == 0,
        f"rc={proc.returncode} out={proc.stdout!r} err={proc.stderr!r}",
    )


# ── The shipped tree is clean ────────────────────────────────────────────────


def test_the_repository_has_no_unjustified_bypass() -> None:
    violations: list[str] = []
    for root in ("hyperdjango", "services", "scripts"):
        for path in sorted(shipped((ROOT / root), "*.py")):
            for violation in gate.check_file(path, ROOT):
                violations.append(
                    f"{path.relative_to(ROOT)}:{violation.lineno}: {violation}"
                )
    check(
        "no membership, invitation, subscription or role row is written "
        "outside the authority that owns it",
        not violations,
        "\n    " + "\n    ".join(violations),
    )


def test_a_file_that_vanished_mid_scan_is_not_a_crash() -> None:
    """The gate scans the tree while other test files run; one of them creates
    and deletes a script under scripts/ between the glob and the read."""
    gone = pathlib.Path("scripts") / "test_zz_vanished_mid_scan_probe.py"
    check(
        "a path that no longer exists yields no violations rather than raising",
        gate.check_file(gone) == [],
        "check_file raised or reported on a file that is not there",
    )


def main() -> bool:
    test_construction()
    test_manager_verbs()
    test_chained_queryset_write()
    test_save_on_a_bound_row()
    test_organization_rows_have_one_writer()
    test_org_status_timeline_has_one_writer()
    test_raw_sql_for_every_authority_table()
    test_multi_line_sql_is_located_at_its_own_line()
    test_marker_clears_a_model_write()
    test_marker_clears_sql_from_anywhere_in_the_statement()
    test_a_bare_marker_does_not_count()
    test_a_detached_comment_does_not_vouch()
    test_a_same_named_class_from_elsewhere_is_not_the_authority()
    test_reads_are_not_writes()
    test_the_authority_may_write_its_own_rows()
    test_a_planted_file_fails_the_command()
    test_a_clean_tree_passes_the_command()
    test_the_repository_has_no_unjustified_bypass()
    test_a_file_that_vanished_mid_scan_is_not_a_crash()
    return finish()


if __name__ == "__main__":
    run_main(main)
