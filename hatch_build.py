"""Wheel build hook: a hyperdjango wheel is a platform wheel.

The wheel carries the native extension (``hyperdjango/_hyperdjango_native*``,
listed as an artifact in pyproject.toml), so it is tagged for the interpreter
and platform that built it -- ``cp315-cp315t-<platform>`` -- never
``py3-none-any``. The tag is what the release repair step works from:
``auditwheel repair`` refuses a pure wheel, and ``delocate-wheel`` retags the
platform from the libraries it bundles (scripts/check_wheel_vendoring.py
refuses a wheel still tagged ``none-any``).

A standard wheel without the release extension is refused by name: it would
install and fail on its first native import. An editable build (``uv sync``)
is left alone -- it runs before ``hyper-build`` on a fresh checkout and finds
the extension in the source tree at import time.
"""

from __future__ import annotations

import importlib.machinery
from pathlib import Path

from hatchling.builders.hooks.plugin.interface import BuildHookInterface

#: The values hatchling's build data holds that this hook writes.
type BuildData = dict[str, bool | str | list[str] | dict[str, str]]

#: The release extension's file name stem (hyperdjango._native_variant's
#: RELEASE filename, before the interpreter's extension suffix).
RELEASE_EXTENSION_STEM = "_hyperdjango_native"


# Not a dataclass: hatchling instantiates its plugin interface with its own
# constructor (root, config, build_config, metadata, directory, target_name),
# and a dataclass would replace that constructor.
class NativeWheelHook(BuildHookInterface):
    PLUGIN_NAME = "custom"

    def initialize(self, version: str, build_data: BuildData) -> None:
        if self.target_name != "wheel" or version != "standard":
            return
        suffix = importlib.machinery.EXTENSION_SUFFIXES[0]
        extension = (
            Path(self.root) / "hyperdjango" / f"{RELEASE_EXTENSION_STEM}{suffix}"
        )
        if not extension.is_file():
            raise RuntimeError(
                f"a hyperdjango wheel carries the native extension, and "
                f"{extension} does not exist: build it first (uv run hyper-build; "
                f"a release wheel: python zig/build_hyperdjango.py --install --relocatable)"
            )
        build_data["pure_python"] = False
        build_data["infer_tag"] = True
