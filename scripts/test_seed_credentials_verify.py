"""A seed never hands out a credential it has not verified.

What was wrong. ``hyper service run`` seeds against the database the last run
left, and an idempotent seed that found its identities already present kept
the token file it wrote on some earlier run -- whether or not those tokens
still verified. On 2026-11-12 HyperSecret's ``tokens.json`` from July no longer
matched its database, and ``hyper service run live_config`` failed in its
provision step with ``401: Invalid or revoked token``.

What this holds, for every bundled seed that hands out tokens (HyperSecret's
and HyperManager's service identities, HyperAI's demo organization key), each
through :func:`hyperdjango.auth.seed_utils.hand_out_credentials`:

* a first seed writes a token for every declared name, mode 0600, and each one
  verifies in THIS process against the seeded database (the platform verify
  the server runs);
* a rerun over a valid file writes nothing (byte-for-byte the same file);
* a file holding tokens from another database is replaced: every name gets a
  token that verifies, none of the foreign ones survives;
* a missing file is reissued;
* a key rotated outside the seed (its old token still inside the overlap, so
  it authenticates but is no longer current) is re-minted; a revoked
  organization key is replaced by a fresh one; a revoked service identity is
  withheld from the file rather than handed out or silently reactivated.

Measured: about 35 s, peak_rss_mb 426 (eighteen ``hyper setup`` runs).

    uv run hyper-test seed_credentials_verify
"""

# hyper-test: db_isolated
# hyper-test-concurrency: exclusive
# hyper-test-timeout: 900

import asyncio
import shutil
import stat
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _service_env import service_env  # noqa: E402
from e2e_helper import hyper_setup  # noqa: E402

from hyperdjango.auth.seed_utils import (  # noqa: E402
    read_credential_file,
    write_credential_file,
)
from hyperdjango.database import Database, set_db  # noqa: E402
from hyperdjango.orgs.keys import OrgAPIKey  # noqa: E402
from hyperdjango.services_registry import SERVICES  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
    scratch_dir,
)
from services.hypermanager.models import ManagerIdentity  # noqa: E402
from services.hypersecret.models import ServiceIdentity  # noqa: E402

DB_URL = isolated_database_url()
DEMO_ROOT = scratch_dir("seed_credentials")


async def _org_key_current(_name: str, raw_key: str) -> bool:
    key = await OrgAPIKey.verify(raw_key)
    return key is not None and key.superseded_at is None


@dataclass(frozen=True, slots=True)
class TokenSeed:
    """A bundled seed that hands out tokens, and how this test checks one."""

    service: str
    demo_dir_env: str
    names: tuple[str, ...]
    current: Callable[[str, str], Awaitable[bool]]

    @property
    def demo_dir(self) -> Path:
        return DEMO_ROOT / self.service

    @property
    def tokens_path(self) -> Path:
        return self.demo_dir / "tokens.json"

    def seed(self, *, drop: bool) -> None:
        service = SERVICES[self.service]
        env = service_env(service, DB_URL)
        env[self.demo_dir_env] = str(self.demo_dir)
        hyper_setup(service.app_path, seed=service.seed_path, drop=drop, env=env)


SEEDS = (
    TokenSeed(
        "hypersecret",
        "HYPERSECRET_DEMO_DIR",
        (
            "operator:admin",
            "service:prod-api",
            "service:prod-frontend",
            "service:staging-api",
            "ci:deployer",
        ),
        ServiceIdentity.current_token_of,
    ),
    TokenSeed(
        "hypermanager",
        "HYPERMANAGER_DEMO_DIR",
        (
            "operator:admin",
            "producer:hypersecret",
            "producer:hyperpager",
            "service:pager-automation",
            "service:platform-api",
            "service:staging-worker",
        ),
        ManagerIdentity.current_token_of,
    ),
    TokenSeed("hyperai", "HYPERAI_DEMO_DIR", ("Demo Key",), _org_key_current),
)


async def _all_current(seed: TokenSeed, tokens: dict[str, str]) -> list[str]:
    """The declared names whose token in ``tokens`` is missing or not current."""
    bad: list[str] = []
    for name in seed.names:
        token = tokens.get(name, "")
        if not token or not await seed.current(name, token):
            bad.append(name)
    return bad


async def _exercise(seed: TokenSeed) -> None:
    label = seed.service
    if seed.demo_dir.exists():
        shutil.rmtree(seed.demo_dir)

    # First seed: every name handed out, 0600, every token verifies here.
    seed.seed(drop=True)
    first = read_credential_file(seed.tokens_path)
    mode = stat.S_IMODE(seed.tokens_path.stat().st_mode)
    check(f"{label}: first seed writes the file 0600", mode == 0o600, oct(mode))
    check(
        f"{label}: first seed's tokens all verify",
        not await _all_current(seed, first),
        ", ".join(await _all_current(seed, first)),
    )

    # A rerun over a valid file writes nothing.
    before = seed.tokens_path.read_bytes()
    seed.seed(drop=False)
    check(
        f"{label}: a rerun over a valid file leaves it byte-identical",
        seed.tokens_path.read_bytes() == before,
    )

    # A new database incarnation: the old file's tokens are foreign to it.
    seed.seed(drop=True)
    second = read_credential_file(seed.tokens_path)
    check(
        f"{label}: tokens from a dropped database are reissued and verify",
        not await _all_current(seed, second)
        and all(second[n] != first[n] for n in seed.names),
    )
    foreign_still = [n for n in seed.names if await seed.current(n, first[n])]
    check(
        f"{label}: the dropped database's tokens do not verify here",
        not foreign_still,
        ", ".join(foreign_still),
    )

    # Tokens from another database written over a seeded one's file: the
    # identities exist, so each is re-minted by rotation.
    write_credential_file(seed.tokens_path, first)
    seed.seed(drop=False)
    third = read_credential_file(seed.tokens_path)
    check(
        f"{label}: a file of another database's tokens is re-minted and verifies",
        not await _all_current(seed, third)
        and all(third[n] != first[n] for n in seed.names),
    )

    # A missing file is reissued.
    seed.tokens_path.unlink()
    seed.seed(drop=False)
    fourth = read_credential_file(seed.tokens_path)
    check(
        f"{label}: a missing file is reissued and verifies",
        not await _all_current(seed, fourth),
    )


async def _rotated_outside_the_seed() -> None:
    """A token inside a rotation overlap authenticates but is not current."""
    seed = SEEDS[1]
    name = "service:platform-api"
    held = read_credential_file(seed.tokens_path)
    rotated = await ManagerIdentity.rotate(name, overlap=timedelta(hours=1))
    check("hypermanager: rotated outside the seed", rotated is not None)
    check(
        "hypermanager: the old token still authenticates inside the overlap",
        await ManagerIdentity.verify(held[name]) is not None,
    )
    seed.seed(drop=False)
    after = read_credential_file(seed.tokens_path)
    check(
        "hypermanager: the overlapping token is re-minted to a current one",
        after[name] != held[name] and await seed.current(name, after[name]),
    )
    unchanged = [n for n in seed.names if n != name and after[n] != held[n]]
    check(
        "hypermanager: the other identities' tokens are kept",
        not unchanged,
        ", ".join(unchanged),
    )


async def _revoked_org_key() -> None:
    """A revoked demo key is replaced by a fresh one."""
    seed = SEEDS[2]
    held = read_credential_file(seed.tokens_path)["Demo Key"]
    key = await OrgAPIKey.verify(held)
    check("hyperai: the demo key verifies before revocation", key is not None)
    if key is None:
        return
    await OrgAPIKey.deactivate(key.id)
    seed.seed(drop=False)
    after = read_credential_file(seed.tokens_path)["Demo Key"]
    check(
        "hyperai: a revoked demo key is replaced by one that verifies",
        after != held and await seed.current("Demo Key", after),
    )


async def _revoked_identity() -> None:
    """A revoked identity is withheld, never reactivated by a seed."""
    seed = SEEDS[0]
    name = "service:staging-api"
    held = read_credential_file(seed.tokens_path)
    await ServiceIdentity.revoke(name)
    seed.seed(drop=False)
    after = read_credential_file(seed.tokens_path)
    revoked = await ServiceIdentity.objects.filter(name=name).first()
    check(
        "hypersecret: a revoked identity is withheld from the file",
        name not in after,
        str(sorted(after)),
    )
    check(
        "hypersecret: the seed leaves the revoked identity revoked",
        revoked is not None and not revoked.is_active,
    )
    kept = {n: t for n, t in held.items() if n != name}
    check("hypersecret: the other identities' tokens are kept", after == kept)


async def _main() -> bool:
    db = Database(DB_URL, max_size=2)
    await db.connect()
    set_db(db)
    for seed in SEEDS:
        print(f"\n── {seed.service} ──")
        await _exercise(seed)
        if seed.service == "hypersecret":
            await _revoked_identity()
        elif seed.service == "hypermanager":
            await _rotated_outside_the_seed()
        else:
            await _revoked_org_key()
    if DEMO_ROOT.exists():
        shutil.rmtree(DEMO_ROOT)
    return finish()


if __name__ == "__main__":
    run_main(lambda: asyncio.run(_main()))
