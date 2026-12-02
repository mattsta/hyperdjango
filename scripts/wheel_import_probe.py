"""Import an installed hyperdjango wheel's native extension and prove the
OpenSSL it runs on is the copy the wheel carries.

Run by the interpreter of an environment the wheel is installed in, isolated
(``-I``: no current directory, script directory or PYTHON* variables on the
path) and with no DYLD_* / LD_LIBRARY_PATH in its environment, so nothing but
the installed package can supply a library:

    <venv>/bin/python -I scripts/wheel_import_probe.py

It imports ``hyperdjango._hyperdjango_native``, asks it which OpenSSL its TLS
runs on (``_tls_version()``), and lists the libssl / libcrypto images the
process actually mapped (dyld's image list on macOS, /proc/self/maps on
Linux). It passes only when the extension came from the installed package,
the version is OpenSSL 3.x, both libraries are mapped, and every mapped copy
is a file of the installed distribution (``importlib.metadata.files``) -- a
system or build-host OpenSSL would be a path the wheel does not own.

Prints one JSON object (the facts and the ``problems`` found) and exits 0 when
there are none. Used by .github/workflows/release.yml after the repair step
and by scripts/test_wheel_vendoring.py.
"""

from __future__ import annotations

import ctypes
import importlib.metadata
import json
import os
import re
import sys
from pathlib import Path

import hyperdjango
from hyperdjango import _hyperdjango_native as native

#: libssl / libcrypto by file name: libssl.3.dylib, libssl.so.3,
#: libssl-1a2b3c4d.so.3.
OPENSSL_RE = re.compile(r"^lib(ssl|crypto)(?:[.-]|\Z)")

#: Loader variables that would let something other than the wheel supply a
#: library.
LOADER_VARIABLES: tuple[str, ...] = (
    "DYLD_LIBRARY_PATH",
    "DYLD_FALLBACK_LIBRARY_PATH",
    "DYLD_INSERT_LIBRARIES",
    "LD_LIBRARY_PATH",
    "LD_PRELOAD",
)


def loaded_images() -> list[str]:
    """Every shared object this process has mapped."""
    if sys.platform == "darwin":
        libc = ctypes.CDLL(None)
        count = libc._dyld_image_count
        count.restype = ctypes.c_uint32
        name = libc._dyld_get_image_name
        name.restype = ctypes.c_char_p
        name.argtypes = [ctypes.c_uint32]
        return [name(i).decode() for i in range(count())]
    images: set[str] = set()
    for line in Path("/proc/self/maps").read_text().splitlines():
        fields = line.split(maxsplit=5)
        if len(fields) == 6 and fields[5].startswith("/"):
            images.add(fields[5])
    return sorted(images)


def main() -> int:
    problems: list[str] = []
    set_loader_vars = [v for v in LOADER_VARIABLES if v in os.environ]
    if set_loader_vars:
        problems.append(f"loader variables are set: {set_loader_vars}")
    package_dir = Path(hyperdjango.__file__).resolve().parent
    extension = Path(native.__file__).resolve()
    if extension.parent != package_dir:
        problems.append(f"the extension {extension} is not the installed package's")
    tls_version = native._tls_version()
    if not tls_version.startswith("OpenSSL 3."):
        problems.append(f"the extension's TLS runs on {tls_version!r}, not OpenSSL 3")
    distribution = importlib.metadata.distribution("hyperdjango")
    owned = {
        Path(distribution.locate_file(f)).resolve() for f in distribution.files or ()
    }
    openssl: dict[str, list[str]] = {"ssl": [], "crypto": []}
    for image in loaded_images():
        match = OPENSSL_RE.match(Path(image).name)
        if match:
            openssl[match.group(1)].append(image)
    for lib, images in openssl.items():
        if not images:
            problems.append(f"no lib{lib} is mapped")
        for image in images:
            if Path(image).resolve() not in owned:
                problems.append(f"lib{lib} was loaded from {image}, outside the wheel")
    print(
        json.dumps(
            {
                "python": sys.executable,
                "package_dir": str(package_dir),
                "extension": str(extension),
                "tls_version": tls_version,
                "openssl_images": openssl,
                "problems": problems,
            },
            indent=2,
        )
    )
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
