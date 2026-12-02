"""An organization's settings are constrained by their field's declaration, not a side table.

# hyper-test: unit

What was wrong. ``Organization.settings`` and ``public_metadata`` could not
carry their validator on the field: the DDL type mapper did not unwrap
``Annotated``, so ``Annotated[dict, org_settings]`` would have produced a TEXT
column. The constraint lived instead in ``orgs.models.FIELD_VALIDATORS``, a
dict keyed by (model name, field name) that only ``validate_org_field`` knew to
consult after the compiled validator — so a plain construction
``Organization(settings={"x": float("nan")})`` never ran it, and the rule "the
constraint lives on the field that stores it" held for every field but these
two.

What the fix is. The platform now unwraps ``Annotated`` for DDL, the extractor
and serializers, and the engine applies the callable; the two fields declare
``Annotated[dict[str, JSONValue], org_settings]`` and ``FIELD_VALIDATORS`` is
gone. ``validate_org_field`` is the compiled validator and nothing else.

What this proves: constructing an organization with a non-finite setting, a NUL
key or an over-long public-metadata key is refused by the engine, naming the
setting; the write authority's ``validate_org_field`` refuses the same values
with no side table; a valid map passes; the columns are still JSONB NOT NULL;
and the side table no longer exists.

Peak RSS from the run JSON: under the sampler's floor (a sub-second unit file).
"""

from hyperdjango.models import generate_ddl_for_model
from hyperdjango.orgs import models as org_models
from hyperdjango.orgs.models import (
    ORG_SETTINGS_KEY_MAX_LENGTH,
    Organization,
    validate_org_field,
)
from hyperdjango.testkit import check, finish, run_main


def construction_refusal(**fields) -> str:
    try:
        # authority-write: the construction is the field validator under test; the row is never saved
        Organization(slug="acme", name="Acme", **fields)
    except ValueError as exc:
        return str(exc)
    return ""


def authority_refusal(field: str, value) -> str:
    try:
        validate_org_field(Organization, field, value)
    except ValueError as exc:
        return str(exc)
    return ""


def column_line(create: str, column: str) -> str:
    for line in create.splitlines():
        if line.strip().startswith(f'"{column}" '):
            return line.strip()
    return ""


def main() -> bool:
    print("\n── The declaration is on the field ──")
    refusal = construction_refusal(settings={"ratio": float("nan")})
    check(
        "constructing with a non-finite setting is refused, naming it",
        "ratio" in refusal and "finite" in refusal,
        refusal,
    )
    refusal = construction_refusal(settings={"a\x00b": 1})
    check("a NUL in a settings key is refused", "control character" in refusal, refusal)
    refusal = construction_refusal(
        public_metadata={"k" * (ORG_SETTINGS_KEY_MAX_LENGTH + 1): "v"}
    )
    check(
        "public metadata is held to the same declaration",
        "longer than" in refusal,
        refusal,
    )
    check(
        "the write authority's check is the same compiled validator",
        "finite" in authority_refusal("settings", {"ratio": float("inf")}),
    )
    check(
        "a valid map passes",
        validate_org_field(Organization, "settings", {"locale": "fr", "n": 3})
        == {"locale": "fr", "n": 3},
    )
    create = generate_ddl_for_model(Organization)[0]
    check(
        "both columns are still JSONB NOT NULL",
        column_line(create, "settings").startswith('"settings" JSONB NOT NULL')
        and column_line(create, "public_metadata").startswith(
            '"public_metadata" JSONB NOT NULL'
        ),
        f"{column_line(create, 'settings')} / {column_line(create, 'public_metadata')}",
    )
    check(
        "the side table of validators is gone",
        "FIELD_VALIDATORS" not in vars(org_models),
    )
    return finish()


if __name__ == "__main__":
    run_main(main)
