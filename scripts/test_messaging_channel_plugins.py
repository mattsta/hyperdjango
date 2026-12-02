"""A distribution outside the platform ships a message channel as a plugin.

A page reaches a person through a channel; every channel but email is a
provider (SMS, voice, push) a deployment chooses, and the platform bundles
none. This test installs a real plugin the way an installed distribution
looks to ``importlib.metadata`` — a module on ``sys.path`` and a
``.dist-info`` declaring a ``hyperdjango.channels`` entry point — beside a
deliberately broken one, and holds:

- the plugin's module is imported on the first lookup and its channel is
  installed, with the capabilities, settings and address grammar it declared;
  the broken plugin is a recorded failure naming its entry point, and every
  other channel (email included) still loads;
- ``hyper doctor --category messaging`` lists the installed channels with
  what each can do, FAILs naming the broken plugin, and FAILs naming a
  required setting that is not set — until it is set;
- a channel's settings are declared when it registers, so a deployment sets
  them as it sets the platform's: ``HYPER_<NAME>`` in the environment or
  ``.env`` (they used to resolve only from Django settings, so a standalone
  deployment could not configure a provider at all);
- a declaration is checked by name at registration: a channel name outside
  the grammar, no SEND, a setting declared twice, no address grammar, and a
  setting name that is not a setting name are refused;
- a capability a channel does not declare is refused where it is used: a
  delivery receipt on a channel without RECEIPTS; and every capability a
  channel can declare is one the platform acts on (no declared-but-unused
  ``ACTIONS``).

Peak RSS: under 150 MB.

Run: uv run hyper-test messaging_channel_plugins
"""

# hyper-test: unit

from __future__ import annotations

import asyncio
import importlib
import os
import shutil
import sys
from dataclasses import dataclass

from hyperdjango.conf import SETTING_DEFINITIONS, clear_settings_cache
from hyperdjango.doctor import DoctorReport, run_doctor
from hyperdjango.messaging import (
    CHANNEL_ENTRY_POINT_GROUP,
    ChannelCapability,
    ChannelSetting,
    ContactRefused,
    MessageOutcome,
    MessageRequest,
    OutcomeKind,
    channel_discovery_failures,
    channel_names,
    installed_channels,
    record_receipt,
    register_channel,
    unregister_channel,
)
from hyperdjango.testkit import check, finish, override_setting, run_main, scratch_dir

SITE = scratch_dir("messaging_channel_plugins") / "site"

PLUGIN = '''"""A text-message channel, as a provider's distribution ships one."""

from dataclasses import dataclass

from hyperdjango.messaging import (
    ChannelCapability,
    ChannelSetting,
    MessageOutcome,
    MessageRequest,
    OutcomeKind,
    register_channel,
)


@dataclass(frozen=True, slots=True)
class SmsChannel:
    name: str = "h1sms"
    provider: str = "acme"
    capabilities: frozenset = frozenset(
        {ChannelCapability.SEND, ChannelCapability.RECEIPTS, ChannelCapability.INBOUND}
    )
    settings: tuple = (
        ChannelSetting("H1_SMS_TOKEN", "the provider's API token", secret=True),
        ChannelSetting("H1_SMS_FROM", "the sending number", required=False),
    )
    address_grammar: str = "an E.164 phone number (+15551234567)"

    def checked_address(self, address: str) -> str:
        if not (address.startswith("+") and address[1:].isdigit()):
            raise ValueError(f"{address!r} is not an E.164 number")
        return address

    async def send(self, request: MessageRequest) -> MessageOutcome:
        return MessageOutcome(OutcomeKind.SENT, provider_message_id="m1")

    async def parse_inbound(self, request) -> tuple:
        return ()

    async def parse_receipts(self, request) -> tuple:
        return ()


register_channel(SmsChannel())
'''

BROKEN = '''"""A channel plugin that cannot be imported, which is the point of it."""

raise RuntimeError("this channel plugin is deliberately broken")
'''


def _install(dist: str, module: str, source: str, entry: str) -> None:
    """A module plus the .dist-info declaring its ``hyperdjango.channels``
    entry point — an installed distribution, to ``importlib.metadata``.
    ``dist`` has no hyphen: metadata de-duplicates by the part before one."""
    SITE.mkdir(parents=True, exist_ok=True)
    (SITE / f"{module}.py").write_text(source)
    info = SITE / f"{dist}-1.0.dist-info"
    info.mkdir(exist_ok=True)
    (info / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: {dist}\nVersion: 1.0\n"
    )
    (info / "entry_points.txt").write_text(
        f"[{CHANNEL_ENTRY_POINT_GROUP}]\n{entry} = {module}\n"
    )


def _results(report: DoctorReport, name: str):
    return [
        r
        for summary in report.categories
        for r in summary.checks
        if r.category == "messaging" and r.name == name
    ]


def check_discovery() -> None:
    names = channel_names()
    check(
        "the plugin's channel is installed beside email",
        "h1sms" in names and "email" in names,
        f"{names!r}",
    )
    failures = channel_discovery_failures()
    check(
        "the broken plugin is a recorded failure naming its entry point",
        [f.entry_point for f in failures] == ["h1broken"]
        and "deliberately broken" in failures[0].error,
        f"{failures!r}",
    )
    sms = {a.name: a for a in installed_channels()}["h1sms"]
    check(
        "its declaration is what the plugin declared",
        sms.capabilities
        == {
            ChannelCapability.SEND,
            ChannelCapability.RECEIPTS,
            ChannelCapability.INBOUND,
        }
        and [s.name for s in sms.settings] == ["H1_SMS_TOKEN", "H1_SMS_FROM"]
        and "E.164" in sms.address_grammar,
        repr(sms),
    )


def check_doctor() -> None:
    report = run_doctor(skip_db=True, output_format="json", category_filter="messaging")
    (channels,) = _results(report, "channels")
    check(
        "the doctor FAILs naming the broken plugin, and lists what is installed",
        channels.status.value == "fail"
        and "h1broken" in channels.message
        and "h1sms/acme: inbound, receipts, send — an E.164" in channels.detail,
        f"{channels.status} {channels.message} {channels.detail}",
    )
    (settings,) = _results(report, "channel_settings")
    check(
        "a required setting that is not set FAILs, naming it",
        settings.status.value == "fail"
        and "h1sms/acme: H1_SMS_TOKEN" in settings.detail
        and "H1_SMS_FROM" in settings.detail,
        f"{settings.status} {settings.message} {settings.detail}",
    )
    with override_setting("H1_SMS_TOKEN", "t0k3n"):
        report = run_doctor(
            skip_db=True, output_format="json", category_filter="messaging"
        )
    (settings,) = _results(report, "channel_settings")
    check(
        "once it is set the check passes, and the secret is never printed",
        settings.status.value == "pass"
        and "t0k3n" not in settings.detail + settings.message,
        f"{settings.status} {settings.message} {settings.detail}",
    )


@dataclass(frozen=True, slots=True)
class _Probe:
    name: str = "h1probe"
    provider: str = "probe"
    capabilities: frozenset[ChannelCapability] = frozenset({ChannelCapability.SEND})
    settings: tuple[ChannelSetting, ...] = ()
    address_grammar: str = "anything"

    def checked_address(self, address: str) -> str:
        return address

    async def send(self, request: MessageRequest) -> MessageOutcome:
        return MessageOutcome(OutcomeKind.SENT)


def _refused(build, kind: type[Exception] = ValueError) -> bool:
    try:
        build()
    except kind:
        return True
    return False


def check_declarations() -> None:
    for what, probe in (
        ("a name outside the grammar", _Probe(name="H1 Bad")),
        ("no SEND", _Probe(capabilities=frozenset({ChannelCapability.RECEIPTS}))),
        (
            "a setting declared twice",
            _Probe(settings=(ChannelSetting("H1_X"), ChannelSetting("H1_X"))),
        ),
        ("no address grammar", _Probe(address_grammar="")),
        (
            "INBOUND without parse_inbound",
            _Probe(
                capabilities=frozenset(
                    {ChannelCapability.SEND, ChannelCapability.INBOUND}
                )
            ),
        ),
        (
            "RECEIPTS without parse_receipts",
            _Probe(
                capabilities=frozenset(
                    {ChannelCapability.SEND, ChannelCapability.RECEIPTS}
                )
            ),
        ),
    ):
        check(
            f"registration refused: {what}",
            _refused(lambda p=probe: register_channel(p)),
            "",
        )
    check(
        "a setting name that is not one is refused",
        _refused(lambda: ChannelSetting("lower_case")),
        "",
    )


def check_environment_tier() -> None:
    """A deployment configures a plugin's provider the way it configures the
    platform: ``HYPER_<NAME>`` (or ``.env``). Registration declares the
    channel's settings, so every tier reads them; a channel that names a
    platform setting reads it as the platform defines it."""
    probe = _Probe(
        name="h1env",
        provider="env",
        settings=(
            ChannelSetting("H1_ENV_TOKEN", "the provider's token", secret=True),
            ChannelSetting("EMAIL_HOST", "the relay it hands mail to"),
        ),
    )
    platform_email_host = SETTING_DEFINITIONS["EMAIL_HOST"]
    # env-boundary: the drill is the operator's export, read by the settings
    # framework once the channel declares the name.
    os.environ["HYPER_H1_ENV_TOKEN"] = "from-the-environment"
    try:
        register_channel(probe)
        token = probe.settings[0].value()
    finally:
        unregister_channel("h1env")
        # env-boundary: removing the variable this check exported.
        os.environ.pop("HYPER_H1_ENV_TOKEN", None)
        clear_settings_cache()
    check(
        "a channel setting exported as HYPER_<NAME> is read once the channel "
        "is registered",
        token == "from-the-environment",
        repr(token),
    )
    check(
        "a channel naming a platform setting leaves its definition alone",
        SETTING_DEFINITIONS["EMAIL_HOST"] is platform_email_host,
    )


def check_capabilities_are_enforced() -> None:
    try:
        asyncio.run(record_receipt("email", "m1", delivered=True, db=None))  # type: ignore[arg-type]  # refused before the database
        refused = ""
    except ContactRefused as exc:
        refused = str(exc)
    check(
        "a receipt on a channel without RECEIPTS is refused",
        "declares no delivery receipts" in refused,
        refused,
    )
    # Every capability a channel can declare is one the platform acts on
    # (sending; receipts; inbound replies; verification codes): a declared
    # capability nothing reads would be a promise the platform never keeps.
    check(
        "the declarable capabilities are exactly the ones the platform uses",
        {c.name for c in ChannelCapability}
        == {"SEND", "RECEIPTS", "INBOUND", "VERIFICATION"},
        sorted(c.name for c in ChannelCapability),
    )


def main() -> bool:
    shutil.rmtree(SITE.parent, ignore_errors=True)
    _install("h1smsplugin", "h1_sms_plugin", PLUGIN, "h1sms")
    _install("h1brokenplugin", "h1_broken_plugin", BROKEN, "h1broken")
    sys.path.insert(0, str(SITE))
    importlib.invalidate_caches()
    try:
        check_discovery()
        check_doctor()
        check_declarations()
        check_environment_tier()
        check_capabilities_are_enforced()
    finally:
        sys.path.remove(str(SITE))
    return finish()


if __name__ == "__main__":
    run_main(main)
