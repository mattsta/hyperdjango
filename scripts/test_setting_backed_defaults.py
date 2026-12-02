"""Setting-backed defaults: a class built directly reads the setting, never a copy of it.

# hyper-test: unit

Run: uv run hyper-test setting_backed_defaults

``MailConfig``, ``OrgPolicy.header``, the two session stores and
``MemoryStorage`` each carried a literal default beside a path that read the
setting (and the session stores' literal -- a day -- was not even the
setting's default, two weeks). A class constructed directly ignored the
setting. Each now reads it: this file sets each setting to a value nobody
would default to and constructs the class directly.
"""

from hyperdjango.auth.db_sessions import DatabaseSessionStore
from hyperdjango.auth.sessions import InMemorySessionStore
from hyperdjango.mail import MailConfig
from hyperdjango.orgs import OrgPolicy, OrgShape
from hyperdjango.storage import MemoryStorage
from hyperdjango.testkit import check, finish, override_setting, run_main


def test_mail_config_reads_the_settings() -> None:
    with (
        override_setting("EMAIL_HOST", "smtp.override.test"),
        override_setting("DEFAULT_FROM_EMAIL", "noreply@override.test"),
    ):
        config = MailConfig.from_settings()
        explicit = MailConfig.from_settings(host="given.test")
    check("host is EMAIL_HOST", config.host == "smtp.override.test", config.host)
    check(
        "default_from is DEFAULT_FROM_EMAIL",
        config.default_from == "noreply@override.test",
        config.default_from,
    )
    check("an argument wins over its setting", explicit.host == "given.test")
    refused = False
    try:
        MailConfig(host="h")  # type: ignore[call-arg]  # no copied defaults
    except TypeError:
        refused = True
    check("MailConfig carries no copied defaults", refused)


def test_org_policy_header_reads_the_setting() -> None:
    with override_setting("ORG_HEADER", "x-tenant-override"):
        direct = OrgPolicy()
        preset = OrgPolicy.preset(OrgShape.WORKSPACES)
        given = OrgPolicy.preset(OrgShape.ORG_FIRST, header="x-given")
    check("a direct policy reads ORG_HEADER", direct.header == "x-tenant-override")
    check("a preset reads ORG_HEADER now", preset.header == "x-tenant-override")
    check("an explicit header wins", given.header == "x-given")


def test_session_stores_live_as_long_as_the_cookie() -> None:
    with override_setting("SESSION_COOKIE_AGE_SECONDS", 4321):
        memory = InMemorySessionStore()
        database = DatabaseSessionStore()
    check("InMemorySessionStore reads the cookie age", memory.max_age == 4321)
    check("DatabaseSessionStore reads the cookie age", database.max_age == 4321)
    check("an explicit max_age wins", InMemorySessionStore(max_age=60).max_age == 60)


def test_memory_storage_reads_media_url() -> None:
    with override_setting("MEDIA_URL", "/uploads/"):
        storage = MemoryStorage()
    check("MemoryStorage reads MEDIA_URL", storage.base_url == "/uploads/")


def main() -> bool:
    test_mail_config_reads_the_settings()
    test_org_policy_header_reads_the_setting()
    test_session_stores_live_as_long_as_the_cookie()
    test_memory_storage_reads_media_url()
    return finish()


if __name__ == "__main__":
    run_main(main)
