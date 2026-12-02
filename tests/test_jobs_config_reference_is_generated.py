"""Gate: docs/jobs-configuration.md is what the job engine declares.

What was wrong. The engine's knobs were documented in four places that
disagreed: the deployment guide's tables, the monitor's and scheduler's
``--help`` only (``--claimed-grace-seconds``, ``--retention-*``), and
``tuning.md``, which left out ``JOBS_WORKERS``; one table gave
``--priority-ceiling`` a default of 1000 when it defaults to the deployment's
``priority_ceiling``, and ``JOBS_SHUTDOWN_TIMEOUT_SECONDS`` appeared in no jobs
page at all.

What this holds:

* the marked region of ``docs/jobs-configuration.md`` is exactly what
  ``scripts/gen_jobs_config_reference.py`` renders now from the ``JOB_ENGINE_*``
  platform settings, ``JobsConfig``, the ``[worker]``, ``[monitor]`` and
  ``[scheduler]`` tables (``COMMAND_TABLES``) and ``JobQueue`` -- so a new
  key, flag or field without a row, or a row for one that is gone, fails here;
* every one of them has a description (the generator refuses one without);
* an embedded queue's monitor and a dedicated ``hyper jobs monitor`` start
  from the same defaults (``MonitorPolicy`` against ``[monitor]``).

Regenerate with ``uv run python scripts/gen_jobs_config_reference.py --write``.
"""

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from gen_jobs_config_reference import (  # noqa: E402
    DOC_PATH,
    disagreements,
    render_reference,
    splice,
)


def test_the_jobs_configuration_reference_matches_the_code() -> None:
    doc = DOC_PATH.read_text(encoding="utf-8")
    assert splice(doc, render_reference()) == doc, (
        f"{DOC_PATH.relative_to(REPO_ROOT)} is out of date with the job engine's "
        "declarations — run: uv run python scripts/gen_jobs_config_reference.py --write"
    )


def test_the_embedded_and_dedicated_monitor_share_their_defaults() -> None:
    assert not disagreements(), "\n".join(disagreements())
