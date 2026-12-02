# PyJobby: the job engine's bundled service

The platform's job engine is `hyperdjango.jobs`, part of HyperDjango: an
application that wants durable jobs uses it directly — a `JobQueue`, an
enqueue in its own transaction, workers in its own processes — and needs
nothing from this directory. Start at [Jobs](../../docs/jobs.md).

This directory is **PyJobby**, the service that operates a job database:

- a platform front (`app.py`) serving the web admin, its JSON API, the live
  dashboard, API keys, job classes' own endpoints and `/metrics`, behind the
  platform's sign-in and RBAC;
- the three processes it declares beside the front: a worker fleet, the
  scheduler and the monitor (`hyper jobs worker | scheduler | monitor`);
- its seed (`seed.py`: the jobs roles and three accounts), its configuration
  (`jobs.toml`), the Prometheus alert rules (`alerts/jobs.rules.yml`);
- the engine's reference documentation (`docs/`, published on the site under
  Jobs) and the engine's tests (`pyjobby_tests/`).

`VENDORED.md` records where the engine came from and what its conversion
into the platform changed.

## Run it

```bash
uv run hyper service run pyjobby     # setup + seed + front + worker, scheduler, monitor
uv run hyper service info pyjobby    # its database, its processes, the equivalent commands
uv run hyper service stop pyjobby    # stop the front and its processes
```

One command takes it from nothing to working: a database of its own
(`hyper_service_pyjobby`), the schema (`hyper setup` builds it from the
engine's models), the seed, the front on the registry's port, and once the
front is ready the declared processes, supervised with it:

| Process   | Command                                                         | Log                                         |
| --------- | --------------------------------------------------------------- | ------------------------------------------- |
| front     | the HyperApp in `app.py`, the registry's port                   | `.hyper/run/service.pyjobby.<port>.log`     |
| worker    | `hyper jobs worker -c services/pyjobby/jobs.toml --queue default` | `.hyper/run/service.pyjobby.worker.log`     |
| scheduler | `hyper jobs scheduler -c services/pyjobby/jobs.toml`            | `.hyper/run/service.pyjobby.scheduler.log`  |
| monitor   | `hyper jobs monitor -c services/pyjobby/jobs.toml`              | `.hyper/run/service.pyjobby.monitor.log`    |

The front runs no workers or housekeeping of its own, which is why the
service declares a scheduler and a monitor: in a deployment where every
worker is a `hyper jobs worker` process, nothing else would fire schedules
or recover a lost worker's jobs
([Jobs: deployment § The processes to run](docs/deployment-guide.md#the-processes-to-run)).

## Sign in

Open the front's URL (the run prints it) and sign in. The seed provisions the
roles `jobs_viewer` (the permission `jobs.view`: every page and read) and
`jobs_operator` (also `jobs.operate`: retry, cancel, delete, pause, resume,
create schedules), and three platform accounts:

| Account    | Role                    |
| ---------- | ----------------------- |
| `admin`    | superuser: everything   |
| `operator` | `jobs_operator`         |
| `viewer`   | `jobs_viewer`           |

Passwords come from `HYPER_ADMIN_PASSWORD` (admin) and `seed_password()`
(the others), generated and printed by the seed when unset — never written
in this directory. Nobody registers on the front: accounts are created by
the seed or `hyper createsuperuser`, and roles granted with the platform's
RBAC.

| Route                                  | What                                                     |
| -------------------------------------- | -------------------------------------------------------- |
| `/`, `/jobs`, `/queues`, `/workers`, `/dead-letters`, `/schedules` | the web admin (htmx pages)              |
| `/api/*`                               | its JSON API and actions                                 |
| `/api/keys`                            | a signed-in account's API keys (mint, list, revoke)      |
| `/live`, `/ws`, `/api/live`            | the live dashboard, its WebSocket feed, its counters     |
| `/jobs/web/<job_name>`                 | a job class's own `web()` endpoint                       |
| `/metrics`                             | the Prometheus scrape, behind `TELEMETRY_SCRAPE_TOKEN`   |
| `/health`, `/ready`, `/docs`           | liveness, readiness (database + schema), API docs        |

A script uses a platform API key instead of a session: `uv run hyper jobs
keys mint --user operator --scopes jobs.view` prints one, once
([Jobs: the admin surface § Scripting the API with a key](docs/ADMIN_TOOLS.md#scripting-the-api-with-a-key)).

## Watch a job finish

`services.pyjobby.demo_jobs.EchoJob` finishes at once with the arguments it
was given; `jobs.toml` names its module in `[worker] jobs`, the packages the
worker may import job classes from. With `DATABASE_URL` set to the service's
database (`hyper service info pyjobby` prints it):

```bash
uv run hyper jobs jobs enqueue services.pyjobby.demo_jobs.EchoJob --kwargs '{"message": "hi"}'
uv run hyper jobs jobs inspect <the id it printed>
```

or from Python, waiting for the result:

```python
from hyperdjango.jobs import JobClient

async with await JobClient.create() as client:
    job_id = await client.enqueue("services.pyjobby.demo_jobs.EchoJob", message="hi")
    print(await client.wait_for_result(job_id))  # {"echo": {"message": "hi"}}
```

## Configuration

`jobs.toml` is the deployment's configuration, read by every process the
service declares (`-c services/pyjobby/jobs.toml`) and by the front. Each
key has a `JOBS_<KEY>` environment variable that overrides it; the jobs
database is not in the file but the platform setting `JOB_ENGINE_DATABASE_URL`
(`HYPER_JOB_ENGINE_DATABASE_URL`), else the front's own database. Every key,
variable and setting: [Jobs configuration reference](../../docs/jobs-configuration.md).

## Install it permanently

```bash
uv run hyper service install pyjobby --dry-run              # print every unit; writes nothing
sudo uv run hyper service install pyjobby --enable --start  # install, enable, start
sudo uv run hyper service uninstall pyjobby
```

One unit for the front (`hyperdjango-pyjobby.service`) and one per process
(`hyperdjango-pyjobby-worker.service`, `-scheduler`, `-monitor`), each
`PartOf=` the front's unit. More queues, containers and Kubernetes:
[Jobs: deployment](docs/deployment-guide.md); the units and what install
refuses: [Running the bundled services](../../docs/running-services.md).

## Alerts

`alerts/jobs.rules.yml` is a Prometheus rule file for the engine's series;
each alert links its runbook in
[Jobs: operations § Runbooks](docs/OPERATIONS.md#runbooks).
`scripts/test_jobs_alert_rules.py` holds every series it names to the code.

## Tests

```bash
uv run hyper-test pyjobby                     # every engine test file
uv run hyper-test pytest:pyjobby:test_client  # one file
uv run hyper-test e2e_pyjobby                 # the service end to end
```

How the suite is laid out, and how to test your own jobs:
[Jobs: testing](docs/TESTING.md).

## The engine's reference

| Read                                              | For                                                     |
| ------------------------------------------------- | ------------------------------------------------------- |
| [docs/README.md](docs/README.md)                  | the index of the engine's documents                     |
| [docs/writing-jobs.md](docs/writing-jobs.md)      | what goes inside a job                                  |
| [docs/CLIENT_LIBRARY.md](docs/CLIENT_LIBRARY.md)  | every enqueue option                                    |
| [docs/DXE.md](docs/DXE.md)                        | durable execution: steps, transactions, sleep, events   |
| [docs/OPERATIONS.md](docs/OPERATIONS.md)          | running and watching it; the runbooks                   |
| [docs/ADMIN_TOOLS.md](docs/ADMIN_TOOLS.md)        | every `hyper jobs` command and the web admin            |
| [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md) | the symptom index                                      |
