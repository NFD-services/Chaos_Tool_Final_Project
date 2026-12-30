# chaos-tool

Automated **security chaos engineering** for microservice systems.

The tool maps a system's dependencies (statically from configuration and
dynamically from live traffic), uses graph analysis and an LLM to guess where
weaknesses may hide, injects targeted network and timing faults under a
controlled blast radius, and reports how the system behaved.

The first target is the [Docker Example Voting App](https://github.com/dockersamples/example-voting-app).

## Pipeline

| Stage | What it does | Status |
|---|---|---|
| **Discover - static** | Read `docker-compose.yml` (+ hints from source code) into a dependency graph | in progress |
| Discover - dynamic | Observe real traffic (Docker SDK, Jaeger) | planned |
| Hypothesize | LLM proposes chaos experiments from static/dynamic gaps | planned |
| Execute | Inject faults (startup delay, network block) | first slice: network block |
| Judge | Compare behavior to baseline, write findings | first slice: leaks, debugger, availability, recovery |

## Install

Requires Python 3.10+.

```bash
git clone https://github.com/NFD-services/Chaos_Tool_Final_Project.git chaos-tool
cd chaos-tool
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

## Run

```bash
chaos-tool static --compose ../example-voting-app/docker-compose.yml --out out/
```

Outputs:

* `out/static_map.json` - the dependency map (format: [docs/schema.md](docs/schema.md))
* `out/static_map.html` - interactive report, open it in a browser

Run `chaos-tool static --help` for all options.

### Run an experiment (needs Docker)

Start the target first (`docker compose up -d` in `~/example-voting-app`), and
install the optional load generator once: `pip install -e ".[dev,load]"`.

```bash
chaos-tool experiment experiments/block-redis-from-vote.json   # ~2 minutes
chaos-tool cleanup        # only if a run was killed hard: removes leftover blocks
```

It measures a baseline, blocks vote -> redis, measures again (probe + Locust),
removes the block, checks recovery and prints a verdict per request. The full
result goes to `out/experiment-<id>/result.json` (format:
[docs/schema.md](docs/schema.md#experiment-result)).

## Develop

```bash
ruff check .          # lint
ruff format .         # format
pytest                # tests (no Docker needed)
pytest -m docker      # the real experiment against the running voting app
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for the branch / PR workflow and
[docs/decisions.md](docs/decisions.md) for design decisions.

## Layout

```
src/chaos_tool/
  model.py              shared graph model (Node, Edge, Finding, SystemMap)
  cli.py                command-line entry point
  parsers/compose.py    docker-compose.yml -> SystemMap
  hints/source_hints.py text search for service references in source code
  analyzers/            graph metrics and suspicion rules
  report/               JSON and HTML output
  experiments/          run one chaos experiment: docker_ops, inject, traffic,
                        judge, runner
experiments/            experiment definitions (JSON)
tests/
  fixtures/voting/      snapshot of the voting app compose file + expected result
  fixtures/http/        a normal vote page and a (trimmed) Werkzeug debugger page
docs/
  schema.md             the static_map.json and experiment result formats
  decisions.md          why things are the way they are
```
