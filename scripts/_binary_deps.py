"""What a shared object asks its loader for, read from the file itself.

Two formats, no platform tools: an ELF shared object (Linux: DT_NEEDED,
DT_SONAME, DT_RUNPATH/DT_RPATH, e_machine) and a Mach-O image (macOS, thin or
universal: LC_LOAD_DYLIB and its weak/re-export/lazy/upward kin, LC_ID_DYLIB,
LC_RPATH, the LC_BUILD_VERSION minimum). Read here rather than through
``readelf``/``otool`` so a Linux wheel can be inspected on macOS and the other
way round, and so the release check and its tests read one parser.

Used by scripts/test_zig_linux_cross_build.py (the cross-built object records
the target's OpenSSL sonames and no build-host runtime path) and
scripts/check_wheel_vendoring.py (a release wheel's extension resolves
OpenSSL to the copies bundled in the wheel).
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

# ── ELF ──────────────────────────────────────────────────────────────────

ELF_MAGIC = b"\x7fELF"

#: ELF e_machine values (offset 18, little-endian u16).
EM_X86_64 = 62
EM_AARCH64 = 183

#: e_machine -> the architecture name a wheel platform tag uses.
ELF_MACHINE_ARCH: dict[int, str] = {EM_X86_64: "x86_64", EM_AARCH64: "aarch64"}

#: Section and dynamic-entry constants (ELF64, little-endian: both targets).
_SHT_DYNAMIC = 6
_DT_NULL = 0
_DT_NEEDED = 1
_DT_SONAME = 14
_DT_RPATH = 15
_DT_RUNPATH = 29


@dataclass(frozen=True, slots=True)
class DynamicDeps:
    """What an ELF shared object asks its loader for."""

    needed: tuple[str, ...]
    runpath: tuple[str, ...]
    soname: str | None = None


def _read_at(f: BinaryIO, offset: int, size: int) -> bytes:
    f.seek(offset)
    return f.read(size)


def _c_string(table: bytes, offset: int) -> str:
    end = table.index(b"\0", offset)
    return table[offset:end].decode("utf-8", "replace")


def elf_machine(path: Path) -> int | None:
    """The e_machine of an ELF file, or None when the file is not ELF."""
    with path.open("rb") as f:
        head = f.read(20)
    if len(head) < 20 or head[:4] != ELF_MAGIC:
        return None
    return int.from_bytes(head[18:20], "little")


def elf_dynamic(path: Path) -> DynamicDeps:
    """DT_NEEDED, DT_SONAME and DT_RUNPATH/DT_RPATH of a 64-bit little-endian
    ELF, read section by section (the object is tens of megabytes in Debug)."""
    with path.open("rb") as f:
        header = _read_at(f, 0, 64)
        if header[:4] != ELF_MAGIC or header[4] != 2 or header[5] != 1:
            raise ValueError(f"{path}: not a 64-bit little-endian ELF object")
        shoff = struct.unpack_from("<Q", header, 0x28)[0]
        shentsize, shnum = struct.unpack_from("<HH", header, 0x3A)
        sections = [
            struct.unpack("<IIQQQQIIQQ", _read_at(f, shoff + i * shentsize, 64))
            for i in range(shnum)
        ]
        dynamic = next((s for s in sections if s[1] == _SHT_DYNAMIC), None)
        if dynamic is None:
            return DynamicDeps(needed=(), runpath=())
        strtab = sections[dynamic[6]]
        strings = _read_at(f, strtab[4], strtab[5])
        entries = _read_at(f, dynamic[4], dynamic[5])
    needed: list[str] = []
    runpath: list[str] = []
    soname: str | None = None
    for tag, value in struct.iter_unpack("<qQ", entries):
        if tag == _DT_NULL:
            break
        if tag == _DT_NEEDED:
            needed.append(_c_string(strings, value))
        elif tag == _DT_SONAME:
            soname = _c_string(strings, value)
        elif tag in (_DT_RPATH, _DT_RUNPATH):
            runpath.extend(_c_string(strings, value).split(":"))
    return DynamicDeps(needed=tuple(needed), runpath=tuple(runpath), soname=soname)


# ── Mach-O ───────────────────────────────────────────────────────────────

_MH_MAGIC_64 = 0xFEEDFACF
_FAT_MAGIC = 0xCAFEBABE
_FAT_MAGIC_64 = 0xCAFEBABF

_LC_LOAD_DYLIB = 0xC
_LC_ID_DYLIB = 0xD
_LC_LOAD_WEAK_DYLIB = 0x80000018
_LC_RPATH = 0x8000001C
_LC_REEXPORT_DYLIB = 0x8000001F
_LC_LAZY_LOAD_DYLIB = 0x20
_LC_LOAD_UPWARD_DYLIB = 0x80000023
_LC_VERSION_MIN_MACOSX = 0x24
_LC_BUILD_VERSION = 0x32

#: Every load command that names a library the image needs at load time.
_DEPENDENCY_COMMANDS = frozenset(
    {
        _LC_LOAD_DYLIB,
        _LC_LOAD_WEAK_DYLIB,
        _LC_REEXPORT_DYLIB,
        _LC_LAZY_LOAD_DYLIB,
        _LC_LOAD_UPWARD_DYLIB,
    }
)

#: LC_BUILD_VERSION platform value for macOS.
_PLATFORM_MACOS = 1

#: cputype -> the architecture name a wheel platform tag uses.
MACHO_CPU_ARCH: dict[int, str] = {0x0100000C: "arm64", 0x01000007: "x86_64"}


@dataclass(frozen=True, slots=True)
class MachOImage:
    """One architecture slice of a Mach-O image: what it is called, what it
    loads, where it searches, and the oldest macOS it states it runs on."""

    arch: str
    install_name: str | None
    needed: tuple[str, ...]
    rpaths: tuple[str, ...]
    min_macos: tuple[int, int, int] | None


def is_macho(path: Path) -> bool:
    with path.open("rb") as f:
        head = f.read(4)
    if len(head) < 4:
        return False
    return int.from_bytes(head, "little") == _MH_MAGIC_64 or int.from_bytes(
        head, "big"
    ) in (_FAT_MAGIC, _FAT_MAGIC_64)


def _version(packed: int) -> tuple[int, int, int]:
    """A Mach-O xxxx.yy.zz nibble-packed version."""
    return (packed >> 16, (packed >> 8) & 0xFF, packed & 0xFF)


def _lc_string(command: bytes, offset: int) -> str:
    end = command.index(b"\0", offset)
    return command[offset:end].decode("utf-8", "replace")


def _thin_image(f: BinaryIO, base: int) -> MachOImage:
    header = _read_at(f, base, 32)
    magic, cputype, _sub, _ftype, ncmds, sizeofcmds = struct.unpack_from(
        "<IiIIII", header, 0
    )
    if magic != _MH_MAGIC_64:
        raise ValueError(f"not a 64-bit little-endian Mach-O slice (magic {magic:#x})")
    commands = _read_at(f, base + 32, sizeofcmds)
    needed: list[str] = []
    rpaths: list[str] = []
    install_name: str | None = None
    min_macos: tuple[int, int, int] | None = None
    offset = 0
    for _ in range(ncmds):
        cmd, cmdsize = struct.unpack_from("<II", commands, offset)
        command = commands[offset : offset + cmdsize]
        if cmd in _DEPENDENCY_COMMANDS:
            needed.append(_lc_string(command, struct.unpack_from("<I", command, 8)[0]))
        elif cmd == _LC_ID_DYLIB:
            install_name = _lc_string(command, struct.unpack_from("<I", command, 8)[0])
        elif cmd == _LC_RPATH:
            rpaths.append(_lc_string(command, struct.unpack_from("<I", command, 8)[0]))
        elif cmd == _LC_BUILD_VERSION:
            platform_id, minos = struct.unpack_from("<II", command, 8)
            if platform_id == _PLATFORM_MACOS:
                min_macos = _version(minos)
        elif cmd == _LC_VERSION_MIN_MACOSX:
            min_macos = _version(struct.unpack_from("<I", command, 8)[0])
        offset += cmdsize
    return MachOImage(
        arch=MACHO_CPU_ARCH.get(cputype & 0xFFFFFFFF, f"cputype:{cputype:#x}"),
        install_name=install_name,
        needed=tuple(needed),
        rpaths=tuple(rpaths),
        min_macos=min_macos,
    )


#: ELF program header type of the thread-local storage template.
_PT_TLS = 7
#: Mach-O 64-bit segment command, and the section types of thread-local data.
_LC_SEGMENT_64 = 0x19
_S_THREAD_LOCAL_REGULAR = 0x11
_S_THREAD_LOCAL_ZEROFILL = 0x12
_SECTION_TYPE_MASK = 0xFF


def elf_tls_bytes(path: Path) -> int:
    """The per-thread TLS block size of an ELF object: PT_TLS's p_memsz.

    Zero when the object has no thread-local storage. This is what the C
    library allocates for each thread that touches the object.
    """
    with path.open("rb") as f:
        ident = _read_at(f, 0, 16)
        if ident[:4] != b"\x7fELF" or ident[4] != 2:
            raise ValueError(f"{path}: not a 64-bit ELF object")
        end = "<" if ident[5] == 1 else ">"
        header = _read_at(f, 0, 64)
        phoff = struct.unpack_from(end + "Q", header, 0x20)[0]
        phentsize, phnum = struct.unpack_from(end + "HH", header, 0x36)
        for index in range(phnum):
            entry = _read_at(f, phoff + index * phentsize, 56)
            p_type = struct.unpack_from(end + "I", entry, 0)[0]
            if p_type == _PT_TLS:
                return struct.unpack_from(end + "Q", entry, 0x28)[0]
    return 0


def _thin_tls_bytes(f: BinaryIO, base: int) -> int:
    header = _read_at(f, base, 32)
    ncmds = struct.unpack_from("<I", header, 16)[0]
    offset = base + 32
    total = 0
    for _ in range(ncmds):
        cmd, cmdsize = struct.unpack("<II", _read_at(f, offset, 8))
        if cmd == _LC_SEGMENT_64:
            command = _read_at(f, offset, cmdsize)
            nsects = struct.unpack_from("<I", command, 64)[0]
            for index in range(nsects):
                section = 72 + index * 80
                size = struct.unpack_from("<Q", command, section + 40)[0]
                flags = struct.unpack_from("<I", command, section + 64)[0]
                if flags & _SECTION_TYPE_MASK in (
                    _S_THREAD_LOCAL_REGULAR,
                    _S_THREAD_LOCAL_ZEROFILL,
                ):
                    total += size
        offset += cmdsize
    return total


def macho_tls_bytes(path: Path) -> int:
    """The per-thread TLS size of a Mach-O image: its thread-local data and
    zero-fill sections (``__thread_data`` + ``__thread_bss``). For a universal
    binary, the largest slice."""
    with path.open("rb") as f:
        return max(_thin_tls_bytes(f, offset) for offset in _slice_offsets(f, path))


def tls_bytes(path: Path) -> int:
    """The per-thread TLS block of a shared object on either platform."""
    return macho_tls_bytes(path) if is_macho(path) else elf_tls_bytes(path)


def _slice_offsets(f: BinaryIO, path: Path) -> list[int]:
    """Where each architecture slice of a Mach-O file starts (0 for thin)."""
    head = _read_at(f, 0, 8)
    if int.from_bytes(head[:4], "little") == _MH_MAGIC_64:
        return [0]
    magic, count = struct.unpack(">II", head)
    if magic not in (_FAT_MAGIC, _FAT_MAGIC_64):
        raise ValueError(f"{path}: not a Mach-O image")
    entry, layout = (32, ">iiQQII") if magic == _FAT_MAGIC_64 else (20, ">iiIII")
    return [
        struct.unpack(layout, _read_at(f, 8 + i * entry, entry))[2]
        for i in range(count)
    ]


def macho_images(path: Path) -> tuple[MachOImage, ...]:
    """Every architecture slice of a Mach-O file (one for a thin image)."""
    with path.open("rb") as f:
        return tuple(_thin_image(f, offset) for offset in _slice_offsets(f, path))
