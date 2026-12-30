# Design decisions

Short records of decisions and why we made them. Newest at the bottom.

## D1 - Separate repository for the tool

The tool lives in its own repo; the target system (voting app, later Online
Boutique) lives in its own. The target is an input to the tool, not part of it.

## D2 - Analyze the architecture, plus light source hints

Static analysis reads the declared architecture (`docker-compose.yml`), which
is language-independent. On top of it, a plain text search over source code
finds references to other services. We do not parse source code properly:
that would need a parser per language (3 in voting, 5+ in Online Boutique).
Deep code understanding is left to the LLM in the Hypothesize stage.

## D3 - Three layers: parsers -> model -> analyzers

Only parsers know input formats. Analyzers and reporters only use
`chaos_tool.model`. Moving to Online Boutique (Kubernetes manifests) means
writing one new parser, not rewriting the analysis. We do not build a fully
generic system up front.

## D4 - No hard dependency on Docker

The compose parser reads the YAML itself (PyYAML) and handles the different
compose spellings. `docker compose config` is an optional fallback
(`--use-docker`). Bonus: reading the YAML ourselves gives line numbers for
evidence.

## D5 - Edges point client -> server

`worker -> redis` means worker relies on redis. This matches what tracing
(Jaeger) shows, so static and dynamic maps can be compared directly. Note that
the voting app's diagram draws data flow, so some of its arrows point the
other way.

## D6 - Networks are nodes, not pairwise edges

A service joins a network with a `member_of` edge. "Who can reach whom" is
computed when needed. Pairwise edges would add n*(n-1)/2 edges per network
and clutter the graph.

## D7 - Node ids carry their kind

Ids look like `service:vote`, `network:back-tier`. This keeps ids unique when
a service and a volume share a name. `Node.name` keeps the bare compose
service name (`vote`) for matching with Jaeger and the dynamic map.

## D8 - Suspicion rules are separate from facts

Facts (nodes, edges) and suspicions (findings) are stored separately. Each
rule is one small function in its own file, with an id, a severity
(low / medium / high) and a suggested experiment. No rule config file for
now - we'll add one if we need to turn rules on and off.

## D9 - dataclasses, deterministic JSON, Python 3.10+

`dataclasses` (standard library) over pydantic: fewer dependencies, simpler
to explain. JSON is sorted and has no timestamp, so two runs on the same
input are identical and diffs are meaningful. Python 3.10 for compatibility
with the university HPC. (The HPC is dropped - see D21 - but 3.10 stays the
minimum.)

## D10 - Self-contained HTML report

The report is a single HTML file with Cytoscape.js and the data inlined, so it
opens offline. Cytoscape.js (MIT license) is vendored in
`src/chaos_tool/report/vendor/`.

## D11 - `seed` is an optional node

The voting app's `seed` service only runs with `--profile seed`. It appears in
the map with `optional: true`, so it is visible but not mistaken for an
always-running service.

## D12 - `exposes` edges hold a list of ports

A service can publish several ports (`result` publishes 8081 and 9229), but
there is one `exposes` edge per (host, service) pair. The edge stores all of
them in `attrs.ports` as a list of `{published, target, host_ip, protocol}`.
One edge per port would clutter the graph. Changing this attr bumped
`SCHEMA_VERSION` to 0.2.0.

## D13 - `env_reference` uses whole-token matching

An `env_reference` edge is added when another service's name appears in an
environment value as a whole token. Values are split on characters that are
not letters, digits, `_` or `-` (e.g. `:/@.=`), so `db` matches
`postgres://db:5432` but not `mongodb`. A service never references itself.

## D14 - Broken references in compose are errors

`depends_on` pointing to an unknown service, a service joining a network
that is not declared at the top level (other than `default`), or a service
mounting a named volume that is not declared at the top level raises
`ComposeError` with the file and line. This matches what Docker does: such a
file would not start, so the map would be wrong anyway.

## D15 - Unset variables become empty strings

`${VAR}` with no value and no default is replaced by an empty string and a
warning is logged, like Docker Compose. Values come from `.env` next to the
compose file, overridden by the process environment (or the `env=` argument,
used by the tests). `${VAR:?message}` raises `ComposeError` when unset.

## D16 - `--use-docker` is not implemented yet (TODO)

The flag exists in the CLI, but `parse_compose(use_docker=True)` raises
`NotImplementedError`. Our own YAML parser is enough for the voting app.
**Still to do later:** run `docker compose config --format json` and feed the
result through the same normalization and graph-building code (no line
numbers on that path).

## D17 - Voting app only; Kubernetes / Online Boutique dropped for now

We focus on the Docker Example Voting App and will most likely not use
Kubernetes. Online Boutique support is out of scope. The compose parser also
does not handle `docker-compose.override.yml` merging, `extends`, `include`
or several `-f` files - the voting app uses none of them. The three-layer
design (D3) still allows adding a new parser later if that changes.

## D18 - `startup_order` is a level, and levels are barriers

`startup_order` is a level computed from `depends_on`: services that depend
on nothing are level 0, every other service is 1 + its deepest dependency's
level (voting: db, redis = 0; vote, result, worker = 1; seed = 2). Several
services share a level, which is honest - they really can start together.
When our Execute stage starts containers, it must treat levels as barriers:
level N+1 does not start until every level-N service is up. Docker Compose
itself does not do this (it only waits for each service's own
dependencies). A `depends_on` cycle is an error, as in Compose.

## D19 - `blast_radius` follows every "relies on" edge

`blast_radius` uses `depends_on`, `env_reference` and `code_reference`
edges, not only `depends_on`: a service that reads `DB_HOST=db` breaks when
db goes down even if it never declared the dependency.

## D20 - `fan_in` / `fan_out` metrics

`fan_in` counts the services that rely on a service directly (a hub, e.g.
redis and db = 2); `fan_out` counts the services it relies on directly (a
fragile service, e.g. worker = 2). Several edges between the same two
services count once. Adding them bumped `SCHEMA_VERSION` to 0.3.0.
Optional services are included in all metrics; Stage 5 rules may skip them.

## D21 - No HPC; the tool runs on our own machines

We dropped the plan to run on the university HPC (Apptainer + SLURM). The
tool runs in our normal Windows environment: WSL 2 with Docker. HPC clusters
usually have no Docker daemon and no root, so iptables rules and Docker
networks - which the Execute stage needs - would probably not work there.
Python 3.10 stays the minimum version (D9): CI already tests 3.10 and 3.12,
and raising it buys us nothing. Still to check for Execute: what Docker on
Windows / WSL allows (e.g. `NET_ADMIN` inside containers for iptables).

## D22 - `code_reference` confidence: high, low, or no match

Source hints are plain text matching (D2), so each hit is rated by how much
the surrounding text looks like a network connection. Names are matched
case-insensitively and only as whole host names.

| confidence | text | example |
|---|---|---|
| `high` | URL host: `scheme://[user:pass@]NAME` | `postgres://postgres:postgres@db/postgres`, `http://vote/` |
| `high` | `host` / `hostname` / `server` / `address` / `addr` `=` or `:` NAME | `host="redis"`, `Server=db;` |
| `high` | quoted `NAME:port` | `"db:5432"` |
| `low` | a string literal that is exactly the name | `OpenRedisConnection("redis")` |
| no match | the name inside a longer string, or a variable name | `"SELECT vote, ..."`, `"Waiting for db"` |

Matching the name inside longer strings was rejected: SQL like
`"INSERT INTO votes (id, vote)"` would create false edges worker -> vote and
result -> vote. One edge per (service, other service) keeps every hit as
evidence; its confidence is the strongest hit. `blast_radius` counts both
high and low edges (D19) - a false "might break" beats a missed dependency.

## D23 - What source hints scan

Only services with a `build` context are scanned (image-only services like
redis and db have no code of ours); the context is resolved against
`--source-root` (default: the compose file's folder). File types: `.py`,
`.js`, `.cs` and `.sh` (seed's only reference to vote is in
`generate-votes.sh`). Skipped: `.git`, `.venv`, `node_modules`, `bin`, `obj`,
... folders, `*.min.js`, files over 500 KB and lines over 1000 characters
(vendored / minified browser libraries such as `angular.min.js`), and test
code: `tests/`, `test/`, `__tests__/` folders and `test_*.py`, `*_test.*`,
`*.test.js`, `*.spec.js` files. Test code runs in its own container, not in
the service - `result/tests/tests.sh` calls `http://vote` and would otherwise
create a false edge result -> vote. Port
numbers are only used as part of `NAME:port`; bare numbers like `5432` are
not matched, since they can't be tied to a service reliably.

## D24 - Env-var hints postponed (TODO)

**Still to do later.** Idea: also find environment variables that the code
reads (`os.getenv("X", default)`, `process.env.X || default`,
`Environment.GetEnvironmentVariable("X")`) but that the compose file does not
set. Such code silently falls back to a default - a "fails open" candidate
for Hypothesize / Judge (e.g. a password that falls back to `"postgres"`).
Postponed because:

1. It needs Dockerfile `ENV` parsing too, or it gives wrong answers:
   `result/Dockerfile` sets `ENV PORT=80`, so `PORT` *is* set, just not in
   compose.
2. It is a different kind of data (not a service-to-service edge): a new
   service attr such as `code_env_vars` and a schema bump.
3. For the voting app it only finds `OPTION_A` / `OPTION_B` (vote labels)
   and `PORT` (a false alarm without Dockerfile parsing).

Pick this up for the end-to-end slice or the Hypothesize stage. Related:
hardcoded credentials in source code (`Password=postgres` in worker,
`postgres:postgres@db` in result) belong in Stage 5 as an extension of
`plaintext_secret`, not here.

## D25 - A thin end-to-end slice before Stages 5 and 6

Before finishing the static rules and the HTML report we built one hard-coded
experiment end to end: block vote -> redis, baseline vs fault, rollback,
verdict (`chaos-tool experiment`). It tests the riskiest parts (Execute and
Judge on real Docker) early. The experiment is **data**
(`experiments/block-redis-from-vote.json`), so the Hypothesize stage can
later produce the same structure. The tool assumes the target is already
running (`docker compose up -d`) and finds containers by Compose labels.

## D26 - Network block = iptables in a helper container

A short-lived helper container (`nicolaka/netshoot`, pinned) joins the
*client's* network namespace (`--network container:<vote> --cap-add
NET_ADMIN`) and adds `iptables -I OUTPUT -d <redis ip> -j DROP`. Only
client -> server is cut (worker still reaches redis) and the client image is
not changed. Rejected: `docker network disconnect` (cuts everyone off) and
`docker pause` (a different fault). `mode: reject` gives "connection
refused" instead of silent drops.

## D27 - Talk to Docker through the `docker` CLI

`docker_ops.py` runs `docker ...` with `subprocess`: no new dependency, and
every command is logged (and saved in the result) in a form you can copy into
a terminal. It is the only module that talks to Docker, so switching to the
Docker SDK later (e.g. for dynamic discovery) changes one file.

## D28 - Traffic: a probe plus Locust

* **Probe:** our fixed requests (5 x `GET /`, 5 x `POST /`), sent with the
  standard library. It keeps response bodies, which the judge needs. The
  requests are sent **in parallel**: with redis blocked, one vote POST takes
  ~60 s (vote's redis client retries 5 s timeouts) before failing.
* **Load:** Locust headless in the background (30 users, the voting app's
  `locustfile.py`) for realistic traffic and failure-rate / latency stats.
  Optional extra `pip install -e ".[load]"`; without it: probe only.

## D29 - The judge: checks, verdicts, severity

The judge compares the baseline, fault and recovery phases and only reports
changes against the baseline. Checks (a list `CHECKS`, one function each -
add more by appending a function):

| check | finds | severity |
|---|---|---|
| `info_leak` | stack trace, file paths, exception names, private IPs, passwords in error responses | high |
| `debug_console` | an interactive debugger page (Werkzeug) | high |
| `availability` | fewer successes, or 5x slower (and > 1 s) | medium |
| `recovery` | still failing after rollback | medium |

Verdict per request: `fails_open` (broke and exposed internals),
`fails_closed` (broke cleanly), `no_effect`. Later checks: silent data loss
(vote counts before/after - the redis queue means accepted votes can be
lost), secrets in container logs, version headers.

## D30 - Guaranteed rollback, in layers

The iptables rule lives in the client's network namespace, so removing the
helper container does not remove it. Therefore: every rule is tagged
`-m comment --comment chaos-tool`; the block is removed in `finally`
(success, error, Ctrl-C, and SIGTERM, which is turned into Ctrl-C); the fault
phase has a hard limit (`max_fault_s`); after removal the rules are listed
again and any tagged leftover is removed; the run refuses to start if tagged
rules exist; `chaos-tool cleanup` removes leftovers after a hard kill (last
resort: restart the container, which empties its rules).

## D31 - Experiment tests without Docker

Unit tests replace Docker (`FakeDocker`, which simulates iptables), HTTP
(a trimmed real Werkzeug debugger page as fixture) and Locust (its CSV). CI
stays Docker-free. The real run is a test marked `docker`, skipped by
default (`addopts = -m 'not docker'`); run it with `pytest -m docker`.
