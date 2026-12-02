# PyJobby, brought into HyperDjango

Copied whole from the standalone PyJobby repository at its last release
(2.0.0) with `git archive`: the package, the SQL schema, templates, static
files, docs, examples, scripts and tests. It is not a fork kept in step: from
that copy on, this repository IS PyJobby, and the standalone repository is
deprecated.

## Where it lives now

- The engine is the platform package `hyperdjango.jobs` (`hyperdjango/jobs/`),
  importable wherever the platform is.
- This directory is the PyJobby service: its front (`app.py`), seed, config
  (`jobs.toml`), docs (`docs/`), examples and the engine's tests
  (`pyjobby_tests/`).

## What the conversion changed

The code was converted IN PLACE to the platform's practices, one step at a
time, with PyJobby's own tests green at every step. Behaviour changed only
where a conversion needed it, and the commit says why. Every capability of
the original was kept — moved or extended, never removed:

- asyncpg → the platform driver (`hyperdjango.database.Database`, pg.zig),
  with the connection parameters the original reached through asyncpg (TLS,
  Unix sockets, pgpass and service files, multi-host failover, statement
  cancellation) implemented natively; `jobs.toml`'s `[db_params]` takes
  libpq's keywords and the asyncpg spellings that have an exact equivalent;
- the SQL schema files → models built by `hyper setup`
  (`hyperdjango/jobs/models.py`);
- loguru → `hyperdjango.logging`;
- the config loader → the platform's site-config authority (`JOBS_*`
  overrides, `${NAME}` substitution, strict refusals);
- click console scripts (`pj`, `pj-admin`, `pj-scheduler`, `pj-monitor`,
  `pj-web`, `pj-ws`, `pj-bench`) → `hyper jobs …` commands;
- the aiohttp web admin and WebSocket server → routes on the platform server,
  behind the platform's sign-in, RBAC and API keys: the bundled front, or
  `hyper jobs web` / `hyper jobs ws` as servers of their own;
- the per-worker `[web_listen]` listener → `Job.web()` served by the
  application serving the job's queue (`hyperdjango/jobs/job_web.py`);
- the hand-written `/metrics` → `hyperdjango.telemetry`, behind the platform's
  scrape token;
- its doctor → the platform doctor's `jobs` category (`hyper jobs doctor`
  is its alias);
- a process per worker → a thread fleet by default, with a supervised
  process per worker as an option (`[worker] isolation = "processes"`).

History before the copy: the standalone repository.

`LICENSE` is the standalone repository's licence, kept with the copy it
covers.
