"""The only check a process without the compiled extension can answer.

Registered instead of the full check set when the extension did not import.
Every other check reads the native layer, the database driver or the server it
cannot reach, so there is exactly one true thing to report — and it is the
thing the operator needs, phrased as the command that fixes it.
"""

from hyperdjango._native_variant import build_command
from hyperdjango.doctor._native import NATIVE
from hyperdjango.doctor._registry import (
    CheckResult,
    CheckStatus,
    DoctorContext,
    doctor_check,
)


@doctor_check("build", "native_extension", order=10)
def check_native_extension_absent(ctx: DoctorContext) -> list[CheckResult]:
    return [
        CheckResult(
            name="native_extension",
            category="build",
            status=CheckStatus.FAIL,
            message="Native extension is not built — the platform cannot run",
            detail=NATIVE.error,
            hint=f"Build it: {build_command()}",
        )
    ]
