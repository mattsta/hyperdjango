"""Signed opaque ids are signed with the deployment's secret, never a committed one.

What was wrong. A signed ``IDMixin`` model had to name its HMAC key in its own
source — ``hmac_keys = [KeySlot(key="blog-posts-key-2026-q1", offset=3000)]``
in the REST example, three more in the helpdesk, two dev-literal defaults in
the AI chat service — and ``IDMixin`` refused a signed model that did not. The
key is the whole of what makes a signed id unforgeable, so everyone who could
read the repository could mint a valid id for any row of those models (and
walk them in order), whatever the deployment's own secrets were. Rotating the
key meant editing and redeploying code.

What the fix is. A signed model names no key. On first use its manager derives
one key per secret in ``PUBLIC_ID_SECRETS`` (newest first), else from
``SECRET_KEY``: HMAC-SHA256 of the model's table under the secret, through the
platform's HMAC helper (``derive_id_key``). The first key signs and every key
verifies, so rotation is a settings change that keeps old ids decoding while
the old secret stays listed. Outside DEBUG a missing or weak secret is refused
by name; a DEBUG process with none signs with a per-process secret. The
per-model ``offset``/``epoch`` stay in the model. This file is also the gate:
no ``KeySlot`` and no ``hmac_keys`` in ``services/``, and no literal key in
``hyperdjango/``.

The same was true of the signing secret behind signed API keys. Five
services named it in a site-config default (``api_key_signing_secret:
str = "dev-only-..."``) that a deployment had to remember to override, and
everyone who read the repository could mint keys that pass the HMAC pre-check
of any deployment that did not. ``signing.api_key_signing_keys(table)`` is the
one way now: one key per secret in ``API_KEY_SECRETS`` (newest first), else
from ``SECRET_KEY``, HMAC-derived for the model's table, its key version taken
from the derived key so it is stable across rotations; refused by name outside
DEBUG when missing or weak.

What this proves: a keyless signed model encodes exactly what an explicit key
derived from ``SECRET_KEY`` for its table encodes, and decodes it; two tables
under one secret sign the same pk differently; an id minted under a different
secret does not decode; after rotation (``[new, old]``) an old id still decodes
and new ids are signed with the new secret, and dropping the old secret
refuses the old id; a production process with no secret, or a short one, is
refused naming the setting; a DEBUG process with none round-trips; and the
source tree holds no committed id key. For API keys: the keys are the HMAC
of the table under each secret, differ per table, keep their version when a
new secret is prepended so a key signed before rotation still verifies and
stops verifying when its secret is dropped; a production process with no
secret or a weak one is refused naming the setting; and every API-key model in
the services (a subclass of any framework API-key mixin) takes its
``TokenConfig.keys`` from ``api_key_signing_keys`` of its own table — a
``SigningKey`` over a setting, a site-config field or the session signer's key
is refused by shape, not only a literal — with an empty allowlist.

# hyper-test: unit
"""

import ast
import pathlib

from _treescan import read_source, repo_files

from hyperdjango.auth.user_api_keys import UserAPIKeyMixin
from hyperdjango.conf import SettingNotConfigured
from hyperdjango.native._crypto import hmac_sha256_hex, signing_key
from hyperdjango.orgs import OrgAPIKeyMixin
from hyperdjango.public_id import (
    IDConfig,
    IDManager,
    IDMixin,
    IDMode,
    KeySlot,
    derive_id_key,
)
from hyperdjango.signing import (
    SignedAPIKeyMixin,
    SigningKey,
    TokenEngine,
    api_key_signing_keys,
)
from hyperdjango.testkit import check, finish, override_setting, run_main

ROOT = pathlib.Path(__file__).resolve().parent.parent

ALPHABET = "jFwQGrxX8V2Pv6mHgM359cpqf4RJWCh7"
SECRET = "public-id-secret-0123456789abcdefghijklmnop"
OLD_SECRET = "public-id-old-secret-0123456789abcdefghijk"
NEW_SECRET = "public-id-new-secret-0123456789abcdefghijk"

#: Files that may still hold a committed id key, each with the reason. Every
#: entry is migration debt, named so it cannot be forgotten.
ALLOWED_LITERAL_KEYS: dict[str, str] = {}

#: services/<path> -> why it still signs API keys another way. Only shrinks:
#: an entry with nothing left fails.
ALLOWED_API_KEY_SIGNING: dict[str, str] = {}


def _framework_api_key_mixins() -> frozenset[str]:
    """The names of every framework API-key mixin: ``SignedAPIKeyMixin`` and
    each framework class built on it (the user- and organization-owned
    mixins), found by walking its subclasses rather than listed by hand, so a
    new framework mixin is covered the day it ships."""
    names: set[str] = set()
    pending: list[type] = [SignedAPIKeyMixin]
    while pending:
        cls = pending.pop()
        if cls.__module__.startswith("hyperdjango."):
            names.add(cls.__name__)
        pending.extend(cls.__subclasses__())
    return frozenset(names)


def derived_manager(table: str, offset: int = 0) -> IDManager:
    """What a keyless signed model builds: keys derived from the settings."""
    return IDManager(
        config=IDConfig(
            mode=IDMode.SIGNED,
            alphabet=ALPHABET,
            table_name=table,
            offset=offset,
            derive_keys=True,
        )
    )


def explicit_manager(table: str, key: str, offset: int = 0) -> IDManager:
    return IDManager(
        config=IDConfig(
            mode=IDMode.SIGNED,
            alphabet=ALPHABET,
            hmac_keys=[KeySlot(key=key, offset=offset)],
            table_name=table,
        )
    )


def decodes(manager: IDManager, external_id: str) -> int | None:
    try:
        return manager.decode(external_id)
    except ValueError:
        return None


def test_keys_are_derived_from_the_secret() -> None:
    print("\n── A keyless model signs with the deployment's secret ──")
    with (
        override_setting("PUBLIC_ID_SECRETS", []),
        override_setting("SECRET_KEY", SECRET),
        override_setting("DEBUG", False),
    ):

        class Article(IDMixin):
            class Meta:
                table = "pid_articles"

            class IDConfig:
                mode = IDMode.SIGNED
                alphabet = ALPHABET
                offset = 3000

        manager = Article._id_manager
        check("a signed model needs no key of its own", manager.config.derive_keys)
        minted = manager.encode(42)
        expected = explicit_manager(
            "pid_articles", derive_id_key(SECRET, "pid_articles"), offset=3000
        ).encode(42)
        check(
            "it signs with the key derived from SECRET_KEY for its table",
            minted == expected,
            f"{minted} vs {expected}",
        )
        check("and decodes what it signed", Article.decode_external_id(minted) == 42)
        other_table = derived_manager("pid_comments", offset=3000).encode(42)
        check(
            "another table under the same secret signs the pk differently",
            other_table.split(".")[1] != minted.split(".")[1],
        )
        forged = explicit_manager(
            "pid_articles", "a-key-somebody-committed", offset=3000
        ).encode(42)
        check(
            "an id signed with any other key does not decode",
            decodes(manager, forged) is None,
        )


def test_rotation_keeps_old_ids() -> None:
    print("\n── Rotation is a settings change ──")
    with (
        override_setting("DEBUG", False),
        override_setting("PUBLIC_ID_SECRETS", [OLD_SECRET]),
    ):
        old_id = derived_manager("pid_rotated").encode(7)
    with (
        override_setting("DEBUG", False),
        override_setting("PUBLIC_ID_SECRETS", [NEW_SECRET, OLD_SECRET]),
    ):
        rotated = derived_manager("pid_rotated")
        check(
            "an id signed before rotation still decodes", decodes(rotated, old_id) == 7
        )
        new_id = rotated.encode(7)
        check(
            "new ids are signed with the newest secret",
            new_id
            == explicit_manager(
                "pid_rotated", derive_id_key(NEW_SECRET, "pid_rotated")
            ).encode(7)
            and new_id != old_id,
        )
    with (
        override_setting("DEBUG", False),
        override_setting("PUBLIC_ID_SECRETS", [NEW_SECRET]),
    ):
        retired = derived_manager("pid_rotated")
        check(
            "once the old secret is dropped its ids are refused",
            decodes(retired, old_id) is None and decodes(retired, new_id) == 7,
        )


def test_missing_or_weak_secret() -> None:
    print("\n── No secret, or a weak one ──")
    with (
        override_setting("DEBUG", False),
        override_setting("PUBLIC_ID_SECRETS", []),
        override_setting("SECRET_KEY", ""),
    ):
        try:
            derived_manager("pid_nosecret").encode(1)
            check("production with no secret refuses to sign", False)
        except SettingNotConfigured as exc:
            check(
                "production with no secret refuses to sign, naming the settings",
                "SECRET_KEY" in str(exc) and "PUBLIC_ID_SECRETS" in str(exc),
                str(exc),
            )
    with (
        override_setting("DEBUG", False),
        override_setting("PUBLIC_ID_SECRETS", ["short"]),
    ):
        try:
            derived_manager("pid_weak").encode(1)
            check("production refuses a weak secret", False)
        except SettingNotConfigured as exc:
            check(
                "production refuses a weak secret, naming which one",
                "PUBLIC_ID_SECRETS[0]" in str(exc),
                str(exc),
            )
    with (
        override_setting("DEBUG", True),
        override_setting("PUBLIC_ID_SECRETS", []),
        override_setting("SECRET_KEY", ""),
    ):
        manager = derived_manager("pid_debug")
        minted = manager.encode(99)
        check(
            "a DEBUG process with no secret still round-trips",
            manager.decode(minted) == 99,
        )


def _literal_key_sites(path: pathlib.Path, relative: str) -> list[str]:
    """Where ``path`` commits an id key.

    In ``services/`` a model declares no key at all: any ``KeySlot`` and any
    ``hmac_keys`` is a key the service chose instead of the deployment. In
    ``hyperdjango/`` the framework builds slots from derived keys; a string
    literal as a key is the defect.
    """
    source = read_source(path)
    if source is None:
        return []
    tree = ast.parse(source)
    in_services = relative.startswith("services/")
    sites: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            callee = node.func
            name = (
                callee.id
                if isinstance(callee, ast.Name)
                else callee.attr
                if isinstance(callee, ast.Attribute)
                else ""
            )
            if name == "KeySlot":
                key_args = [kw.value for kw in node.keywords if kw.arg == "key"]
                key_args.extend(node.args[:1])
                literal = any(
                    isinstance(a, ast.Constant) and isinstance(a.value, str)
                    for a in key_args
                )
                if in_services or literal:
                    sites.append(f"{relative}:{node.lineno} KeySlot(...)")
            for kw in node.keywords:
                if kw.arg == "hmac_keys" and (in_services or _holds_literal(kw.value)):
                    sites.append(f"{relative}:{node.lineno} hmac_keys=")
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if (
                    isinstance(target, ast.Name)
                    and target.id == "hmac_keys"
                    and (in_services or _holds_literal(node.value))
                ):
                    sites.append(f"{relative}:{node.lineno} hmac_keys =")
    return sites


def _holds_literal(value: ast.expr) -> bool:
    return any(
        isinstance(n, ast.Constant) and isinstance(n.value, str)
        for n in ast.walk(value)
    )


def test_no_committed_keys() -> None:
    print("\n── No id key committed in the platform or its services ──")
    tracked = repo_files(ROOT)
    offenders: list[str] = []
    for top in ("hyperdjango", "services"):
        for path in sorted((ROOT / top).rglob("*.py")):
            if path.resolve() not in tracked:
                continue
            relative = path.relative_to(ROOT).as_posix()
            if relative in ALLOWED_LITERAL_KEYS:
                continue
            offenders.extend(_literal_key_sites(path, relative))
    check(
        "no KeySlot / hmac_keys literal outside the allowlist",
        not offenders,
        "\n".join(offenders),
    )
    for relative in ALLOWED_LITERAL_KEYS:
        path = ROOT / relative
        check(
            f"the allowlisted {relative} still holds a key (else drop the entry)",
            bool(_literal_key_sites(path, relative)),
        )


def _expected_api_key(secret: str, table: str) -> str:
    return hmac_sha256_hex(
        signing_key(secret), f"hyperdjango.api_key.v1:{table}".encode()
    )


def test_api_key_keys_are_derived() -> None:
    print("\n── API-key signing keys come from the deployment's secret ──")
    with (
        override_setting("DEBUG", False),
        override_setting("API_KEY_SECRETS", []),
        override_setting("SECRET_KEY", SECRET),
    ):
        keys = api_key_signing_keys("ak_keys").derive()
        check(
            "one key, the HMAC of the table under SECRET_KEY",
            len(keys) == 1 and keys[0].secret == _expected_api_key(SECRET, "ak_keys"),
            str([k.version for k in keys]),
        )
        other = api_key_signing_keys("ak_other_keys").derive()
        check(
            "another table under the same secret signs with another key",
            other[0].secret != keys[0].secret,
        )
        engine = TokenEngine(keys=keys)
        token = engine.encode_ref("ref-1")
        forged = TokenEngine(
            keys=[SigningKey(secret="dev-only-apikey-signing", version=keys[0].version)]
        ).encode_ref("ref-1")
        check(
            "a key signed with a committed secret does not verify",
            engine.decode_ref(forged) is None and engine.decode_ref(token) == "ref-1",
        )


def test_api_key_rotation() -> None:
    print("\n── API-key rotation is a settings change ──")
    with (
        override_setting("DEBUG", False),
        override_setting("API_KEY_SECRETS", [OLD_SECRET]),
    ):
        old_keys = api_key_signing_keys("ak_rotated").derive()
        old_token = TokenEngine(keys=old_keys).encode_ref("ref-7")
    with (
        override_setting("DEBUG", False),
        override_setting("API_KEY_SECRETS", [NEW_SECRET, OLD_SECRET]),
    ):
        rotated = api_key_signing_keys("ak_rotated").derive()
        check(
            "the old secret keeps its key version once a new one is prepended",
            len(rotated) == 2 and rotated[1] == old_keys[0],
            str([k.version for k in rotated]),
        )
        engine = TokenEngine(keys=rotated)
        check(
            "a key signed before rotation still verifies",
            engine.decode_ref(old_token) == "ref-7",
        )
        check(
            "new keys are signed with the newest secret",
            rotated[0].secret == _expected_api_key(NEW_SECRET, "ak_rotated"),
        )
    with (
        override_setting("DEBUG", False),
        override_setting("API_KEY_SECRETS", [NEW_SECRET]),
    ):
        retired = TokenEngine(keys=api_key_signing_keys("ak_rotated").derive())
        check(
            "once the old secret is dropped its keys are refused",
            retired.decode_ref(old_token) is None,
        )


def test_api_key_missing_or_weak_secret() -> None:
    print("\n── API keys with no secret, or a weak one ──")
    with (
        override_setting("DEBUG", False),
        override_setting("API_KEY_SECRETS", []),
        override_setting("SECRET_KEY", ""),
    ):
        try:
            api_key_signing_keys("ak_nosecret").derive()
            check("production with no secret refuses to sign API keys", False)
        except SettingNotConfigured as exc:
            check(
                "production with no secret refuses, naming the settings",
                "SECRET_KEY" in str(exc) and "API_KEY_SECRETS" in str(exc),
                str(exc),
            )
    with (
        override_setting("DEBUG", False),
        override_setting("API_KEY_SECRETS", [NEW_SECRET, "short"]),
    ):
        try:
            api_key_signing_keys("ak_weak").derive()
            check("production refuses a weak API-key secret", False)
        except SettingNotConfigured as exc:
            check(
                "production refuses a weak secret, naming which one",
                "API_KEY_SECRETS[1]" in str(exc),
                str(exc),
            )
    with (
        override_setting("DEBUG", True),
        override_setting("API_KEY_SECRETS", []),
        override_setting("SECRET_KEY", ""),
    ):
        keys = api_key_signing_keys("ak_debug").derive()
        engine = TokenEngine(keys=keys)
        check(
            "a DEBUG process with no secret signs with a per-process one",
            engine.decode_ref(engine.encode_ref("ref-9")) == "ref-9"
            and keys == api_key_signing_keys("ak_debug").derive(),
        )


def _called(node: ast.expr) -> str:
    if isinstance(node, ast.Call):
        callee = node.func
        if isinstance(callee, ast.Name):
            return callee.id
        if isinstance(callee, ast.Attribute):
            return callee.attr
    return ""


def _base_name(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _inner_class(node: ast.ClassDef, name: str) -> ast.ClassDef | None:
    for item in node.body:
        if isinstance(item, ast.ClassDef) and item.name == name:
            return item
    return None


def _class_string(node: ast.ClassDef | None, attr: str) -> str | None:
    """The string literal ``attr`` is bound to in class ``node``, if any."""
    if node is None:
        return None
    for item in node.body:
        if (
            isinstance(item, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == attr for t in item.targets)
            and isinstance(item.value, ast.Constant)
            and isinstance(item.value.value, str)
        ):
            return item.value.value
    return None


def _token_config_keys(node: ast.ClassDef) -> ast.expr | None:
    config = _inner_class(node, "TokenConfig")
    if config is None:
        return None
    for item in config.body:
        if isinstance(item, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "keys" for t in item.targets
        ):
            return item.value
        if (
            isinstance(item, ast.AnnAssign)
            and isinstance(item.target, ast.Name)
            and item.target.id == "keys"
        ):
            return item.value
    return None


def _api_key_model_sites(
    node: ast.ClassDef, relative: str, mixins: frozenset[str]
) -> list[str]:
    """An API-key model whose signing keys are not the deployment's.

    The one accepted shape is ``TokenConfig.keys =
    api_key_signing_keys("<its own Meta.table>")``: any other expression — a
    ``SigningKey`` over a setting, a site-config field, the session signer's
    key, another model's table — is a key this repository or another purpose
    chose instead of the deployment's API-key secrets, so it is refused
    whatever it is built from.
    """
    if not any(_base_name(base) in mixins for base in node.bases):
        return []
    where = f"{relative}:{node.lineno} {node.name}"
    keys = _token_config_keys(node)
    if keys is None:
        return [f"{where}: no TokenConfig.keys"]
    if not (
        isinstance(keys, ast.Call)
        and _called(keys) == "api_key_signing_keys"
        and len(keys.args) == 1
        and not keys.keywords
        and isinstance(keys.args[0], ast.Constant)
        and isinstance(keys.args[0].value, str)
    ):
        return [f"{where}: TokenConfig.keys is not api_key_signing_keys('<table>')"]
    table = _class_string(_inner_class(node, "Meta"), "table")
    if keys.args[0].value != table:
        return [
            f"{where}: api_key_signing_keys({keys.args[0].value!r}) names "
            f"another table than Meta.table {table!r}"
        ]
    return []


def _api_key_signing_sites(path: pathlib.Path, relative: str) -> list[str]:
    """Where a service signs API keys with anything but the deployment's secrets.

    Three shapes: an API-key model (a subclass of a framework API-key mixin)
    whose ``TokenConfig.keys`` is anything but ``api_key_signing_keys`` of its
    own table; a string literal bound to a name spelled like a signing secret
    (``api_key_signing_secret: str = "dev-only-..."``); and a
    ``SigningKey(secret="literal")``.
    """
    source = read_source(path)
    if source is None:
        return []
    mixins = _framework_api_key_mixins()
    sites: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ClassDef):
            sites.extend(_api_key_model_sites(node, relative, mixins))
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names = [t.id for t in targets if isinstance(t, ast.Name)]
            value = node.value
            if (
                isinstance(value, ast.Constant)
                and isinstance(value.value, str)
                and any("signing_secret" in n.lower() for n in names)
            ):
                sites.append(f"{relative}:{node.lineno} literal signing secret")
        elif isinstance(node, ast.Call) and _called(node) == "SigningKey":
            secret_args = [kw.value for kw in node.keywords if kw.arg == "secret"]
            secret_args.extend(node.args[:1])
            if any(
                isinstance(a, ast.Constant) and isinstance(a.value, str)
                for a in secret_args
            ):
                sites.append(f"{relative}:{node.lineno} SigningKey(secret=literal)")
    return sites


def test_no_committed_api_key_signing_secrets() -> None:
    print("\n── No API-key signing secret committed in the services ──")
    tracked = repo_files(ROOT)
    offenders: list[str] = []
    for path in sorted((ROOT / "services").rglob("*.py")):
        if path.resolve() not in tracked:
            continue
        relative = path.relative_to(ROOT).as_posix()
        if relative in ALLOWED_API_KEY_SIGNING:
            continue
        offenders.extend(_api_key_signing_sites(path, relative))
    check(
        "every service API-key model signs with api_key_signing_keys of its "
        "table, and no signing secret is a literal in a service",
        not offenders,
        "\n".join(offenders),
    )
    for relative in ALLOWED_API_KEY_SIGNING:
        check(
            f"the allowlisted {relative} still commits a secret (else drop it)",
            bool(_api_key_signing_sites(ROOT / relative, relative)),
        )


def test_api_key_model_gate_is_structural() -> None:
    """The gate judges the shape of ``TokenConfig.keys``, not only literals: the
    shapes the five migrated services used, none of which holds a literal,
    are each refused, and the accepted shape passes."""
    print("\n── The API-key model gate refuses every shape but the derived one ──")
    mixins = _framework_api_key_mixins()
    check(
        "the framework API-key mixins are discovered from SignedAPIKeyMixin",
        {
            SignedAPIKeyMixin.__name__,
            OrgAPIKeyMixin.__name__,
            UserAPIKeyMixin.__name__,
        }
        <= mixins,
        str(sorted(mixins)),
    )
    template = """
class Key(OrgAPIKeyMixin, TimestampMixin, Model):
    class Meta:
        table = "k_keys"

    class TokenConfig:
        keys = {keys}
"""
    refused = {
        "a SigningKey over a setting": (
            '[SigningKey(secret=get_setting("SESSION_SECRET"), version=1)]'
        ),
        "a site-config field": (
            "[SigningKey(secret=_config.api_key_signing_secret, version=1)]"
        ),
        "the session signer's key": (
            '[SigningKey(secret=require_setting("SESSION_SIGNING_KEY"), version=1)]'
        ),
        "another model's table": 'api_key_signing_keys("other_keys")',
        "a table computed at runtime": "api_key_signing_keys(TABLE)",
    }
    for label, keys in refused.items():
        node = ast.parse(template.format(keys=keys)).body[0]
        assert isinstance(node, ast.ClassDef)
        check(
            f"refused: {label}",
            bool(_api_key_model_sites(node, "services/x.py", mixins)),
        )
    accepted = ast.parse(template.format(keys='api_key_signing_keys("k_keys")')).body[0]
    assert isinstance(accepted, ast.ClassDef)
    check(
        "accepted: api_key_signing_keys of its own Meta.table",
        _api_key_model_sites(accepted, "services/x.py", mixins) == [],
    )
    missing = ast.parse(
        "class Key(SignedAPIKeyMixin, TimestampMixin):\n    pass\n"
    ).body[0]
    assert isinstance(missing, ast.ClassDef)
    check(
        "refused: an API-key model with no TokenConfig.keys",
        bool(_api_key_model_sites(missing, "services/x.py", mixins)),
    )


def main() -> bool:
    test_keys_are_derived_from_the_secret()
    test_rotation_keeps_old_ids()
    test_missing_or_weak_secret()
    test_no_committed_keys()
    test_api_key_keys_are_derived()
    test_api_key_rotation()
    test_api_key_missing_or_weak_secret()
    test_api_key_model_gate_is_structural()
    test_no_committed_api_key_signing_secrets()
    return finish()


if __name__ == "__main__":
    run_main(main)
