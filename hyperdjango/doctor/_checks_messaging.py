"""Doctor checks: which message channels are installed, and can they send?

A page reaches a person through a channel — email, a text message, a call —
and every channel but email is a PLUGIN a deployment installs
(``hyperdjango.channels`` entry points, :mod:`hyperdjango.messaging`). Two
things go wrong silently until a page needs them: a plugin that will not
import (its channel is simply absent, and a contact method on it can never be
reached), and a plugin installed without the settings it reads (its first
send fails at 3 a.m.). These checks say both before then, and list every
installed channel with what it can do.

They read no database: the registry and the settings are the process's own.
"""

from hyperdjango.doctor._registry import (
    CheckResult,
    CheckStatus,
    DoctorContext,
    doctor_check,
)
from hyperdjango.messaging import (
    channel_discovery_failures,
    installed_channels,
)

CATEGORY = "messaging"


def _result(
    name: str, status: CheckStatus, message: str, *, detail: str = "", hint: str = ""
) -> CheckResult:
    return CheckResult(
        name=name,
        category=CATEGORY,
        status=status,
        message=message,
        detail=detail,
        hint=hint,
    )


@doctor_check(CATEGORY, "channels", order=10)
def check_channels(ctx: DoctorContext) -> list[CheckResult]:
    """Every channel plugin imported; the installed channels and what each
    can do."""
    failures = channel_discovery_failures()
    channels = installed_channels()
    listing = "\n".join(
        f"{adapter.name}/{adapter.provider}: "
        f"{', '.join(sorted(c.value for c in adapter.capabilities))}"
        f" — {adapter.address_grammar}"
        for adapter in channels
    )
    if failures:
        return [
            _result(
                "channels",
                CheckStatus.FAIL,
                f"{len(failures)} channel plugin(s) would not import: "
                + ", ".join(f"{f.entry_point} ({f.module})" for f in failures),
                detail="\n".join(f"{f.entry_point}: {f.error}" for f in failures)
                + ("\ninstalled:\n" + listing if listing else ""),
                hint="A contact method on a missing channel is never reached. Fix "
                "or uninstall the plugin's distribution.",
            )
        ]
    return [
        _result(
            "channels",
            CheckStatus.PASS,
            f"{len(channels)} channel provider(s) installed: "
            + ", ".join(f"{adapter.name}/{adapter.provider}" for adapter in channels),
            detail=listing,
        )
    ]


@doctor_check(CATEGORY, "channel_settings", order=20)
def check_channel_settings(ctx: DoctorContext) -> list[CheckResult]:
    """Every required setting an installed channel declares is set."""
    missing: list[str] = []
    unset_optional: list[str] = []
    declared = 0
    for adapter in installed_channels():
        for setting in adapter.settings:
            declared += 1
            if setting.value():
                continue
            line = f"{adapter.name}/{adapter.provider}: {setting.name}" + (
                f" ({setting.help})" if setting.help else ""
            )
            (missing if setting.required else unset_optional).append(line)
    if missing:
        return [
            _result(
                "channel_settings",
                CheckStatus.FAIL,
                f"{len(missing)} required channel setting(s) not set",
                detail="\n".join(missing + unset_optional),
                hint="Set each in the deployment's settings or as HYPER_<NAME>; "
                "a channel without them fails its first send.",
            )
        ]
    if declared == 0:
        return [
            _result(
                "channel_settings",
                CheckStatus.PASS,
                "no installed channel declares settings",
            )
        ]
    return [
        _result(
            "channel_settings",
            CheckStatus.PASS,
            f"every required channel setting is set ({declared} declared)",
            detail="\n".join(f"optional, not set: {line}" for line in unset_optional),
        )
    ]
