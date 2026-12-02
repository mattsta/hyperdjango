"""Tachyon — CPython 3.15's sampling profiler — as the platform's live profiler.

``profiling.sampling`` (PEP 799) reads a running process's stacks from
outside it, at up to 1 MHz, without stopping it. That is the profiler a
free-threaded server needs. ``cProfile`` instruments one thread from inside
it, which hides exactly what limits twenty-four threads: one thread waiting
on what another holds. Tachyon samples every thread (``-a``) in CPU mode and
says where each spends its time, with ``--native`` showing the time spent in
the Zig extension and ``--opcodes`` showing which instructions failed to
specialise (an unspecialised attribute load takes a per-object lock, rule
13 of ``docs/performance-ramp.md``).

Reading another process's memory needs permission:

* **macOS** — root, or the ``com.apple.security.cs.debugger`` entitlement on
  the PROFILER's binary. :func:`profiler_interpreter` makes a copy of this
  interpreter (statically linked on the uv builds, so the copy runs with
  ``PYTHONHOME`` set to the installation), signs it ad hoc with that
  entitlement the way ``hyper-build`` signs the extension, and caches it under
  ``~/.cache/hyperdjango/tachyon/`` keyed by the interpreter's own hash.
  Verified 2026-10-09 on 3.15.0rc3: attached to a separate four-thread
  process, 3,000 samples in 3 s, every thread, no errors, no sudo.
* **Linux** — root, ``CAP_SYS_PTRACE``, or Yama ``ptrace_scope`` 0 (the
  default 1 restricts attaching to a parent). The interpreter is used as is,
  and :func:`attach_refusal` names the setting when it is in the way.

The profiler and its target must be the same minor version and the same
build (free-threaded or not); a copy of this interpreter is both.
"""

import os
import platform
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

# Lazy: the `hyper` CLI builds its parser from this module's tables, and the
# CLI must start with no native extension built (`hyper doctor` reports that).
lazy from hyperdjango.native._crypto import sha256_hex_truncated

#: The entitlement Tachyon's ``task_for_pid`` needs on macOS.
_DEBUGGER_ENTITLEMENTS = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>com.apple.security.cs.debugger</key>
    <true/>
</dict>
</plist>
"""

_CACHE = Path.home() / ".cache" / "hyperdjango" / "tachyon"
_YAMA = Path("/proc/sys/kernel/yama/ptrace_scope")
#: How long an attach may take beyond the sampling it was asked for: starting
#: the profiler, attaching, writing the output. Past it the attach is stopped
#: and refused by name -- a host that never lets the attach through (a
#: headless macOS VM: task_for_pid waits on an authorization nobody can give)
#: must not hang its caller.
ATTACH_GRACE_S = 60.0

#: The output formats ``profiling.sampling`` writes, by their flag.
FORMATS: frozendict[str, str] = frozendict(
    {
        "pstats": "--pstats",
        "collapsed": "--collapsed",
        "flamegraph": "--flamegraph",
        "gecko": "--gecko",
        "heatmap": "--heatmap",
        "binary": "--binary",
    }
)

#: What a sample counts: wall time, CPU time only, GIL holding, or threads
#: with an active exception.
MODES: frozenset[str] = frozenset({"wall", "cpu", "gil", "exception"})


@dataclass(frozen=True, slots=True)
class ProfilerInterpreter:
    """The interpreter that runs ``profiling.sampling`` against a target."""

    executable: Path
    #: Extra environment for it (``PYTHONHOME`` for the signed macOS copy).
    env: frozendict[str, str]


@dataclass(frozen=True, slots=True)
class SampleRequest:
    """One ``profiling.sampling attach`` run."""

    pid: int
    seconds: float
    output: Path
    output_format: str = "flamegraph"
    mode: str = "cpu"
    all_threads: bool = True
    native: bool = False
    opcodes: bool = False
    rate: str = "1khz"
    #: A ``binary`` capture to diff against: the output is then a
    #: differential flame graph (what got hotter, what got cooler).
    diff_baseline: Path | None = None

    def argv(self) -> list[str]:
        """The ``attach`` arguments, refusing a format or mode by name."""
        if self.output_format not in FORMATS:
            raise ValueError(
                f"Tachyon output format {self.output_format!r}: one of {sorted(FORMATS)}"
            )
        if self.mode not in MODES:
            raise ValueError(f"Tachyon mode {self.mode!r}: one of {sorted(MODES)}")
        argv = [
            "-m",
            "profiling.sampling",
            "attach",
            "-d",
            f"{self.seconds:g}",
            "-r",
            self.rate,
            "--mode",
            self.mode,
        ]
        if self.diff_baseline is not None:
            argv += ["--diff-flamegraph", str(self.diff_baseline)]
        else:
            argv.append(FORMATS[self.output_format])
        argv += ["-o", str(self.output)]
        if self.all_threads:
            argv.append("-a")
        if self.native:
            argv.append("--native")
        if self.opcodes:
            argv.append("--opcodes")
        argv.append(str(self.pid))
        return argv


def _interpreter_digest(path: Path) -> str:
    return sha256_hex_truncated(path.read_bytes(), 16)


def _signed_copy(source: Path) -> Path:
    """This interpreter, copied and signed with the debugger entitlement.

    Cached by the source's hash, so an interpreter upgrade makes a new copy
    and an unchanged one is signed once.
    """
    _CACHE.mkdir(parents=True, exist_ok=True)
    target = _CACHE / f"{source.name}-{_interpreter_digest(source)}"
    if target.is_file():
        return target
    entitlements = _CACHE / "debugger.entitlements"
    entitlements.write_text(_DEBUGGER_ENTITLEMENTS, encoding="utf-8")
    staging = target.with_suffix(".staging")
    shutil.copy2(source, staging)
    subprocess.run(
        [
            "codesign",
            "--force",
            "--sign",
            "-",
            "--entitlements",
            str(entitlements),
            str(staging),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    staging.replace(target)
    return target


def profiler_interpreter() -> ProfilerInterpreter:
    """The interpreter to run Tachyon with on this host (see the module doc)."""
    source = Path(sys.executable).resolve()
    if platform.system() == "Darwin":
        return ProfilerInterpreter(
            executable=_signed_copy(source),
            env=frozendict({"PYTHONHOME": sys.base_prefix}),
        )
    return ProfilerInterpreter(executable=source, env=frozendict())


def attach_refusal() -> str:
    """Why attaching would be refused on this host, or empty when it should work."""
    if platform.system() == "Linux" and os.geteuid() != 0 and _YAMA.is_file():
        scope = _YAMA.read_text(encoding="utf-8").strip()
        if scope != "0":
            return (
                f"Yama ptrace_scope is {scope}: attaching to a process that is not "
                f"this one's child needs root, CAP_SYS_PTRACE, or "
                f"`echo 0 | sudo tee {_YAMA}`"
            )
    if platform.system() == "Darwin" and shutil.which("codesign") is None:
        return "codesign is not available, so the profiler copy cannot be given the debugger entitlement"
    return ""


def sample(request: SampleRequest) -> subprocess.CompletedProcess[str]:
    """Run one Tachyon attach and wait for it. Raises with the profiler's own
    output when it fails, never returns a silent empty profile."""
    refusal = attach_refusal()
    if refusal:
        raise PermissionError(refusal)
    interpreter = profiler_interpreter()
    request.output.parent.mkdir(parents=True, exist_ok=True)
    budget = request.seconds + ATTACH_GRACE_S
    try:
        done = subprocess.run(
            [str(interpreter.executable), *request.argv()],
            # env-boundary: the profiler subprocess inherits this process's
            # environment plus PYTHONHOME for the signed copy; nothing here
            # reads a setting.
            env={**os.environ, **interpreter.env},
            capture_output=True,
            text=True,
            check=False,
            timeout=budget,
        )
    except subprocess.TimeoutExpired as expired:
        raise TimeoutError(
            f"Tachyon attach to pid {request.pid} did not complete within "
            f"{budget:g}s ({request.seconds:g}s of sampling + {ATTACH_GRACE_S:g}s); "
            "the host did not let the profiler attach (on macOS: a session "
            "with no one to authorize debugger access, such as a CI VM)"
        ) from expired
    if done.returncode != 0:
        raise RuntimeError(
            f"Tachyon attach to pid {request.pid} failed ({done.returncode}): "
            f"{(done.stderr or done.stdout).strip()[-2000:]}"
        )
    return done


def replay(
    binary: Path,
    output: Path,
    output_format: str,
    diff_baseline: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    """Convert a ``binary`` capture to another format (``replay``); with
    ``diff_baseline`` (another binary capture) a differential flame graph:
    what got hotter and what got cooler since the baseline."""
    if output_format not in FORMATS or output_format == "binary":
        raise ValueError(
            f"replay format {output_format!r}: one of {sorted(set(FORMATS) - {'binary'})}"
        )
    shape = (
        ["--diff-flamegraph", str(diff_baseline)]
        if diff_baseline is not None
        else [FORMATS[output_format]]
    )
    interpreter = profiler_interpreter()
    done = subprocess.run(
        [
            str(interpreter.executable),
            "-m",
            "profiling.sampling",
            "replay",
            *shape,
            "-o",
            str(output),
            str(binary),
        ],
        # env-boundary: the profiler subprocess inherits this process's environment
        # plus PYTHONHOME for the signed copy; nothing here reads a setting.
        env={**os.environ, **interpreter.env},
        capture_output=True,
        text=True,
        check=False,
    )
    if done.returncode != 0:
        raise RuntimeError(
            f"Tachyon replay of {binary} failed: {(done.stderr or done.stdout).strip()[-2000:]}"
        )
    return done
