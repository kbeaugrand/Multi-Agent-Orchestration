# Operations

## Commands

| Command | What it does |
| --- | --- |
| `make demo` | Run the demo in the container, offline: it is the only way a run happens (`demo` is an alias of `docker-demo`) |
| `make test` | The full suite, end-to-end runs included |
| `make lint` / `make typecheck` | ruff and mypy |
| `python3 -m orchestra isolation-check` | Sandbox assertions on the host, no Docker |
| `make docker-build` | Build the hardened image |
| `make docker-demo` | Run the demo in the container (`--profile demo`; `docker compose up` runs no task) |
| `make docker-check` | Prove the container isolation from inside |
| `make docker-llm` | Run against the model configured in `.env` (LM Studio profile) |
| `docker compose --profile llm run --rm orchestra-llm-cli netcheck` | Show what the container can actually reach |
| `python3 -m orchestra netcheck` | The same probe as above, on the host and without Docker |
| `docker compose --profile demo run --rm orchestra-cli catalog` | Sessions, agents, skills and the chain head |
| `make docker-up` | The stack, with the console on http://127.0.0.1:8080 |
| `orchestra serve` | Start the stack the way `chat --start` does, print the console URL, and return with the services still up |
| `orchestra serve --local [--workspace PATH]` | The console over a directory on this machine, in the foreground (`ORCH_WORKSPACE`, `/workspace` by default) |
| `orchestra stack status` | Which stack services are running, and what to run when one is not |
| `orchestra stack rebuild [--no-cache]` | Rebuild every image, including the ones behind a profile, then start the stack |
| `docker compose --profile demo run --rm orchestra-cli export --out /workspace/console` | The console as static HTML, written by the isolated container |
| `python -m orchestra report --run-id <id>` | Print a finished run's report |
| `python -m orchestra skills` | List generated skills and rejected candidates |
| `python -m orchestra reindex-memory [--force] [--dry-run]` | Embed into the vector index the graph nodes it lacks (semantic memory) |
| `python -m orchestra recall "<task>"` | Show what semantic recall would give a task, with its sources |

### Every command, and which ones are yours

`orchestra --help` lists 33 commands and the table above is the handful a person actually types. The
rest are not a second interface: a container never runs `orchestra <command>`. Each image stage
runs `python -m orchestra.entrypoints.<name>`, a module that does exactly one thing, and the agent
image's own command is `orchestra run`. The commands below exist so that a person can do, by hand,
what a container does on its own - which is what you want at 2 a.m. when one of them misbehaves.

**Run and talk**

| Command | What it does |
| --- | --- |
| `orchestra run` | Plan and execute the demo task (the agent image's default command) |
| `orchestra demo` | The canned demo task, one command, nothing to configure |
| `orchestra chat` | Attach to the session that is running |
| `orchestra session` | Start a run and talk to it, in this process |
| `orchestra assistant` | Talk to a running orchestrator without starting one |
| `orchestra serve` | The console, in the foreground (`--local` for a directory on this machine) |
| `orchestra stack status` / `rebuild` | Is the stack up; rebuild every image and start it |

**Look at what happened**

| Command | What it does |
| --- | --- |
| `orchestra report` | A finished run's report |
| `orchestra skills` | Generated skills and the candidates that were rejected |
| `orchestra catalog` | Sessions, agents, skills and the chain head |
| `orchestra export` | The console as static HTML |
| `orchestra memory` | List, add, trace or verify long-term memory |
| `orchestra recall` | What semantic memory finds for a task |
| `orchestra reindex-memory` | Embed what the vector index lacks, discard what it should not hold |
| `orchestra schedule` | Manage scheduled requests |
| `orchestra mcp` | Search, install and call MCP servers |
| `orchestra vault` | List secret names, or check for leaks |

**Check the guarantees**

| Command | What it does |
| --- | --- |
| `orchestra netcheck` | What the container can reach, and what it cannot |
| `orchestra isolation-check` | Assert the sandbox and container guarantees |
| `orchestra roles` | What each container role mounts and may join |
| `orchestra exec` | Run a script the way an agent would, with the same limits |
| `orchestra web` | Open a page through the browser sidecar, the way a unit does |
| `orchestra publish` | Render a run's page and put it in the store |
| `orchestra store-identities` | Write the store's identities file from `.env` |

**What a container runs, which you can run too**

Each of these reproduces one step of the stack by hand. "Started by" is what does the same thing on
its own, so that a failure has somewhere to be compared against.

| Command | What it does | Started by |
| --- | --- | --- |
| `orchestra lead` | Run the lead of one existing run, in its own container | the `trigger` service, as a container from the `orchestra` image |
| `orchestra skill` | Propose a skill for one run | the trigger, after a run ends |
| `orchestra agent` | Propose an agent for one run | the trigger, after a run ends |
| `orchestra curation` | Review one run's memory links | the trigger, when memory review is on |
| `orchestra trigger` | The trigger loop: queue in, containers out | the `trigger` service |
| `orchestra scheduler` | The scheduler loop: a clock, a queue | the `scheduler` service |
| `orchestra launcher` | Serve the socket a container uses to start another container | the `run-supervisor` service, which opens it in process |
| `orchestra webproxy` | The allowlist proxy every browser request goes through | the `webproxy` service |
| `orchestra model-relay` | Relay the internal model network to `ORCH_BASE_URL` | the `modelrelay` service, in the `llm` profile |

## Configuration

Everything comes from the environment. There is no config file to drift.

| Variable | Default | Meaning |
| --- | --- | --- |
| `ORCH_WORKSPACE` | `/workspace` | The only writable root |
| `ORCH_INPUTS` | `/data` | Read-only corpus (`sample_repo/`, `evals/cases/`) |
| `ORCH_PROVIDER` | `mock` | `mock` (offline), `lmstudio` or `openai` |
| `ORCH_BASE_URL` | per provider | OpenAI-compatible endpoint; `http://host.docker.internal:1234/v1` for LM Studio |
| `ORCH_API_KEY` | none | Required for `openai`, not for `lmstudio`; never written to disk |
| `ORCH_MODEL_LEAD` | `mock-lead` | Model for planning (required for a real provider) |
| `ORCH_MODEL_WORKER` | `mock-worker` | Model for classification and review (falls back to the lead model) |
| `ORCH_LLM_TEMPERATURE` | `0` | Sampling temperature |
| `ORCH_LLM_MAX_TOKENS` | `4096` | Max tokens per call |
| `ORCH_HTTP_TIMEOUT_S` | `180` | Per-call HTTP timeout |
| `ORCH_ALLOWED_HOSTS` | host of `ORCH_BASE_URL` | The only host the client may call |
| `ORCH_MAX_WORKERS` | `4` | Units in parallel per wave |
| `ORCH_MAX_UNITS` | `24` | Hard cap on planned units |
| `ORCH_MAX_ATTEMPTS` | `2` | Attempts before a unit fails |
| `ORCH_TOKEN_BUDGET` | `200000` | Token cap for the whole run |
| `ORCH_WALLCLOCK_BUDGET_S` | `900` offline, `3600` with a model | Wall-clock cap for the lead |
| `ORCH_MAX_CONTAINER_TIMEOUT_S` | `7200` | The most one container may be asked to run; a budget above it is refused |
| `ORCH_WRITE_QUOTA_MB` | `64` | Bytes a run may write |
| `ORCH_UNIT_TIMEOUT_S` | `180` | Kill a unit after this |
| `ORCH_RUN_ID` | random | Run identifier, `^[a-z0-9][a-z0-9-]{5,40}$` |
| `ORCH_DEMO_INJECT_FAULT` | `1` | Drop one real finding on the first attempt of `mod_04_runner.py` |
| `ORCH_GENERATE_SKILL` | `1` | Run the skill writer at the end |
| `ORCH_GENERATE_AGENT` | `1` | Queue an agent proposal at the end of a run whose units were accepted |
| `ORCH_PLAN_SKILL_WAIT_S` | `0` | Seconds a plan may wait for a skill proposed for its own run; `0` never waits |
| `ORCH_LOG_LEVEL` | `info` | `debug`, `info`, `warn`, `error` |
| `ORCH_UID` / `ORCH_GID` | `1000` | Requested host owner for run artifacts, not the orchestrator's uid/gid |

### Semantic memory

Off unless `ORCH_EMBED_MODEL` is set. Use the `llm` profile with Neo4j and SeaweedFS.
Load `text-embedding-qwen3-embedding-8b` with an **8,192** token context and
`qwen3-reranker-8b` with **40,960** in LM Studio. Verify the loaded windows, not just
the model maximums. Compose uses the chat model relay (`ORCH_BASE_URL`) for both.

| Variable | Default | Meaning |
| --- | --- | --- |
| `ORCH_EMBED_MODEL` | none | Embedding model id, e.g. `text-embedding-qwen3-embedding-8b`. The switch: empty, memory is unchanged |
| `ORCH_RERANK_MODEL` | none | Reranking model id, e.g. `qwen3-reranker-8b`. Without it, recall is vector order alone |
| `ORCH_EMBED_URL` | `ORCH_BASE_URL` | Override outside Compose; must respect `ORCH_ALLOWED_HOSTS` |
| `ORCH_EMBED_DIM` | `4096` | Dimension the model returns; a different value is another index |
| `ORCH_EMBED_MAX_CHARS` | `12000` | Per-text character cap, with a warning for clipped nodes. After changing it, use `reindex-memory --force` to refresh existing vectors |
| `ORCH_VECTOR_URL` | `ORCH_S3_URL` (`http://seaweedfs:8333` in Compose) | The store's vector API |
| `ORCH_VECTOR_ACCESS_KEY` / `ORCH_VECTOR_SECRET_KEY` | `ORCH_S3_*` | Memory's own credential; in Compose it is `ORCH_S3_MEMORY_ACCESS_KEY` / `ORCH_S3_MEMORY_SECRET_KEY`, a third pair distinct from the other two |
| `ORCH_VECTOR_BUCKET` / `ORCH_VECTOR_INDEX` | `orchestra-memory` / `memory` | Vector bucket and index prefix; the index name also carries a digest of model and dimension |
| `ORCH_RECALL_CANDIDATES` | `24` | Nearest nodes asked of the index (at most 100) |
| `ORCH_RERANK_CANDIDATES` | `12` | How many of them the reranker judges |
| `ORCH_RERANK_KEEP` | `1` | Nearest nodes a reranker refusal cannot remove; `0` makes it a pure filter |
| `ORCH_RECALL_MAX_DISTANCE` | `0` (off) | Cosine distance above which a hit is dropped before reranking |
| `ORCH_EMBED_TIMEOUT_S` / `ORCH_RERANK_TIMEOUT_S` / `ORCH_RERANK_BUDGET_S` / `ORCH_VECTOR_TIMEOUT_S` | `120` / `30` / `20` / `15` | Per-call timeouts, and the total time one recall may spend reranking |

Embedding inputs are split at UTF-8 boundaries (at most 8,190 bytes per chunk, a
conservative limit for Qwen's byte-level tokenizer). The length-weighted average of a
long text's chunk vectors keeps one key per node. The reranker reads up to 4,000
characters of the task and 2,000 of each document, and answers with one token.

Set both model IDs and a separate memory key pair in `.env`. Rebuild the identity writer
and restart SeaweedFS so it loads the new identity. Keep the existing volumes:

```sh
docker compose --profile llm build store-identities orchestra-llm
docker compose up -d --force-recreate store-identities seaweedfs
docker compose up -d neo4j
docker compose --profile llm run --rm orchestra-llm-cli reindex-memory --dry-run  # only counts
docker compose --profile llm run --rm orchestra-llm-cli reindex-memory            # embeds what the index lacks
docker compose --profile llm run --rm orchestra-llm-cli recall "what the task says"
```

The supervisor (`orchestra-llm`) hands these settings to the lead container by name
(`LEAD_FORWARDED_ENV` in `src/orchestra/config.py`), and the memory key pair through the
launcher's secret channel, so it never reaches argv or a request file. The store's
run-wide credential replaces the admin pair when `ORCH_SHARED_STORE` is on, but not the
memory pair: it holds no page grant.

With semantic memory enabled, `memory add` uses the configured graph and updates the
index; an explicit `--dir` selects the file backend. The hooks cover application writes,
not external Cypher edits. Run `reindex-memory` after importing data, changing model or
dimension, or recovering from an outage. It skips matching digests, clears superseded
and excluded keys and reports failures. `--force` re-embeds all eligible nodes.
`recall` previews just the semantic part, not the named and recent supplements.
Check the `semantic_recalled` event for candidate, judged, rejected and expanded counts.

### Everything else the code reads

The tables above are what a person sets to change a run. These are the rest of the settings
`src/orchestra` reads: the console, the services, and the paths `compose.yaml` fills in. A row
that says "set by Compose" is a value the stack owns - changing it in `.env` is how a deployment
moves it, not how a run is tuned.

#### The console and the conversation

| Variable | Default | Meaning |
| --- | --- | --- |
| `ORCH_CONSOLE` | `0` | `1` opens a console for the run; the chat client sets it, a plain run does not |
| `ORCH_CHAT_SESSION` | none | Every request of one conversation carries the same value, so the run sees one thread rather than several |
| `ORCH_CONSOLE_SOCKET` | none | The console's socket path, set by the launcher inside a container |
| `ORCH_CONSOLE_TIMEOUT_S` | `300` | How long a client waits for the console to answer before giving up |
| `ORCH_CONSOLE_PORT` | `8080` | The host port the console is published on, loopback only |
| `ORCH_CLI_RUN_TIMEOUT_S` | `3600` | Wall clock of one `chat` conversation before it is stopped; a value under 60 s is refused |
| `ORCH_SCHEDULE_DIR` | none | Where the console writes a scheduled request, set by Compose |
| `ORCH_SCHEDULE_FIRED_DIR` | none | Where the scheduler records what it already fired, set by Compose |

#### Memory and Neo4j

| Variable | Default | Meaning |
| --- | --- | --- |
| `ORCH_MEMORY` | `1` | `0` turns memory off entirely: no graph, no recall, and the run says so when asked |
| `ORCH_MEMORY_DIR` | none | Directory the file-backed memory uses when there is no graph |
| `ORCH_NEO4J_URL` | none | Neo4j's HTTP endpoint; without it and `ORCH_NEO4J_PASSWORD`, memory commands say there is nothing to index |
| `ORCH_NEO4J_USER` | `neo4j` | Neo4j user |
| `ORCH_NEO4J_PASSWORD` | none | Neo4j password; in Compose it comes from `.env` and the service is not reachable without it |
| `ORCH_NEO4J_DATABASE` | `neo4j` | Database name |
| `ORCH_NEO4J_TIMEOUT` | `10` | Seconds one Neo4j call may take |
| `ORCH_SKILL_MATCH_MIN` | `0.35` | How close a stored skill has to be to the task before it is offered to a plan |

#### Object storage: pages, the shared area, the registry

| Variable | Default | Meaning |
| --- | --- | --- |
| `ORCH_S3_ACCESS_KEY` / `ORCH_S3_SECRET_KEY` | none | The orchestrator's own identity; Compose refuses to start without them |
| `ORCH_S3_CONSOLE_ACCESS_KEY` / `ORCH_S3_CONSOLE_SECRET_KEY` | none | The console's identity: read-only, and a different pair on purpose |
| `ORCH_S3_BUCKET` | `pages` | Bucket published run pages are written to |
| `ORCH_S3_ATTACHMENTS_BUCKET` | `attachments` | Bucket a file shared in a chat is stored in. Pointing it at `pages` is refused at start-up |
| `ORCH_S3_ATTACHMENTS_ACCESS_KEY` / `ORCH_S3_ATTACHMENTS_SECRET_KEY` | none | The orchestrator's identity on the attachments bucket: read-only, so a run cannot change a file on its way in |
| `ORCH_S3_ATTACHMENTS_CONSOLE_ACCESS_KEY` / `ORCH_S3_ATTACHMENTS_CONSOLE_SECRET_KEY` | none | The console's identity on that bucket: write and read, and no action on `pages` |

### A file a person shares in a chat (#372)

**Where it lives.** In the `attachments` bucket, under `<run id>/<attachment id>-<clean name>`.
The console writes it with its own credential; the orchestrator reads it with a credential that
cannot write. The run id first means everything a run was given can be listed and deleted
together.

**What it costs.** At most 10 MB per file, several files per message (the composer takes a
multiple selection and sends them one after another, each as its own turn), and only these types:
PNG, JPEG, GIF, WebP, PDF, plain text, Markdown, CSV, JSON. A refusal stops the rest and names the
file, and the words stay in the box: sending them would attach a set the person did not mean to
send. The file is stored **twice** once a run takes it: once in the
bucket (the record, and what the conversation serves) and once in
`<workspace>/runs/<run>/inputs/`, where the units read it through the mount they already have.
That copy is the price of the isolation story: a unit never talks to the store, so the bytes have
to be local to it.

**When the run ends.** Nothing is deleted automatically. The object stays in the bucket and the
copy stays in the run directory, so an old conversation still shows its image and still serves
it. To remove a run's files, delete the run's prefix in the bucket (`<run id>/`) and its
directory under `<workspace>/runs/`. There is no retention policy and no garbage collector yet;
that is a gap, not a behaviour to rely on.

### What the lead knows about its workspace (#419)

Before it plans, at every wave boundary, and before its final answer, the lead lists
`<workspace>/runs/<run>/` from the filesystem. The listing goes into its prompt, so a file a unit
wrote is visible even when the unit's report does not mention it, and a file that was there at the
previous look and is not any more is named as gone.

**What it lists.** The person's files (`inputs/`) first, then the run's own, each with its path
relative to the run, its size and its age. Never contents: a listing that carried contents would
spend the run's budget on files nobody asked about.

**What it never lists.** The run's own machinery - the event log, the registry and its sidecars,
the control file, the result, the broker socket, the console transcript - because a lead that was
told about its own plumbing on every prompt would learn nothing and pay for it.

**What it costs.** At most 200 files and about 8 KB of prompt. Past that, the newest files are
kept and the listing says how many were left out, so a long listing is short rather than wrong.
The run's `report.md` carries the same listing, under "Files in the run", when the run had units.

**What it does not do.** It does not read, summarise or classify. Deciding what a file says is the
lead's job, with the tools it already has.

**Who can read it.** The console serves the bytes on `GET /chat/<run>/attachment/<name>` only
when a turn of that conversation names the key, so knowing the bucket is not enough. A unit reads
the local copy and nothing else. The page credentials cannot touch this bucket, and the
attachments credentials cannot touch `pages`.

### A file a person attaches to the first message (#415)

The `+` on the start page attaches files to the message that starts a run, before any run exists
to key them under.

**Where it waits.** In the `attachments` bucket under `pending/<attachment id>-<clean name>`. The
console writes it there with its own credential and answers the page with the key, which the page
puts in a hidden field. The task in the queue then carries references only: a key, a name, a size
and a type.

**What the console accepts.** A key is kept only when it starts with `pending/`. A form that
named `<run id>/...` would make the lead fetch a file that belongs to another run, which is what
the per-run prefixes exist to prevent, so such a key is dropped before the task is written.

**When the run starts.** The supervisor mints the run id and writes `control.json` with those
references. The lead takes each file into `<workspace>/runs/<run>/inputs/` before its first
prompt - the same destination, and the same rules, as a file shared during a run - and tells its
model the path inside the run, never the bucket key. A file that cannot be taken is recorded in
the run's log and skipped: the task can still be done without it.

**What it costs.** Several files per message (up to ten), the same 10 MB each and the same types
as a file shared in a chat. They are attached one after another, and nothing is kept when one of
them is refused: a half-attached set would leave the person unable to see which files made it. A file attached to a request that never starts stays under `pending/`: there is no
retention policy here either, which is the same gap as above, not a behaviour to rely on.
| `ORCH_S3_REGION` | `us-east-1` | Region the client signs with; SeaweedFS does not care, the signature does |
| `ORCH_S3_TIMEOUT` | `10` | Seconds one store call may take |
| `ORCH_S3_DEBUG` | unset | Set to anything to log the store client's requests |
| `ORCH_SHARED_PREFIX` | per run | The run's prefix in the shared area, set by the supervisor |
| `ORCH_SHARED_WRITE_PREFIX` | per unit | The prefix a unit may write, set by the supervisor; a sibling's prefix is refused |
| `ORCH_SHARED_QUOTA_BYTES` | `ORCH_WRITE_QUOTA_MB` | Bytes the shared area accepts for a run; the run's write quota is the default |

#### The vault

| Variable | Default | Meaning |
| --- | --- | --- |
| `ORCH_VAULT_URL` | none | OpenBao's address; without it and `ORCH_VAULT_TOKEN`, vault commands say there is no vault |
| `ORCH_VAULT_TOKEN` | none | The token the orchestrator reads with. Never written to a run's artifacts |
| `ORCH_VAULT_FILE` | none | A file of `NAME=value` secrets, for a deployment with no OpenBao |
| `ORCH_VAULT_MOUNT` | `secret` | The KV mount secrets are read from |
| `ORCH_VAULT_POLICY` | `/openbao/config/openbao-policy.hcl` | The policy file `vault setup` applies |
| `ORCH_VAULT_ROOT_TOKEN` | none | The root token `vault setup` uses for its two calls; never stored |
| `ORCH_VAULT_REQUEST_URL` | `http://127.0.0.1:8099` | Where a person fills a credential request (#312) |

#### The web, the browser, and what a model may see

| Variable | Default | Meaning |
| --- | --- | --- |
| `ORCH_WEB_ENDPOINT` | none | The browser sidecar's `host:port`; without it a browser action says to start the sidecar |
| `ORCH_WEB_PROXY` | none | The proxy every browser request goes through |
| `ORCH_WEB_ALLOWED_HOSTS` | none | The proxy's allowlist; empty means every host is refused |
| `ORCH_WEB_FALLBACK` | `browser` | `off` turns the browser fallback off, so a refused API stays refused instead of opening a page |
| `ORCH_NET_PROTOCOLS` | `web` | Which protocols this deployment enables (`web`, `imap`, `smtp`); an upgrade never opens a mailbox port by itself |
| `ORCH_VISION_IMAGES` | `0` | `1` sends screenshots to the model; off by default because they cost tokens |
| `ORCH_VISION_MAX_IMAGES` | `2` | How many screenshots go with one call |

#### Execution and the sandbox

| Variable | Default | Meaning |
| --- | --- | --- |
| `ORCH_EXEC_TIMEOUT_S` | `30` | How long `code.run` may take, enforced by the parent and by `RLIMIT_CPU` |
| `ORCH_UNIT_DIR` | none | The unit's own directory inside its container, set by the supervisor |
| `ORCH_AGENT_UID` / `ORCH_AGENT_GID` | `10001` | The uid and gid agent code runs as |

#### Containers and the launcher

| Variable | Default | Meaning |
| --- | --- | --- |
| `ORCH_QUEUE_DIR` | none | The trigger queue; a run without a container runtime refuses rather than running in process |
| `ORCH_BROKER_DIR` | `ORCH_QUEUE_DIR/broker` | Where a container's requests to the launcher are written |
| `ORCH_LAUNCHER_SOCKET` | none | The launcher's socket, when it is the thing starting containers |
| `ORCH_LAUNCHER_IMAGE` | `orchestra-demo:local` | The image a unit runs in |
| `ORCH_LEAD_NETWORKS` | `memory,secrets,storage` | The networks the lead may join; empty means it cannot start |
| `ORCH_QUEUE_VOLUME` | `multi-agent-orchestration_queue` | Compose's volume for the queue |
| `ORCH_WORKSPACE_VOLUME` | `multi-agent-orchestration_workspace` | Compose's volume for the workspace |
| `ORCH_NETWORK_PREFIX` | `multi-agent-orchestration` | Prefix of the networks the launcher creates |
| `ORCH_HOST_INPUTS` | none | The host path of the read-only inputs, for a deployment whose paths differ from the container's |

#### Models, agents and approvals

| Variable | Default | Meaning |
| --- | --- | --- |
| `ORCH_REASONING_LEAD` | `high` | Reasoning effort for the lead, where the provider supports it |
| `ORCH_REASONING_WORKER` | `medium` | For a worker |
| `ORCH_REASONING_VERIFIER` | `high` | For the verifier |
| `ORCH_REASONING_SKILL` | `low` | For the skill writer |
| `ORCH_PICK_AGENTS` | `1` | `0` stops the lead from choosing a stored specialist agent |
| `ORCH_MCP_REQUIRE_APPROVAL` | on | `0` installs an MCP server without asking; the registry still only holds what was approved |
| `ORCH_CREDENTIAL_WAIT_S` | `300` | How long a plan waits for a person to fill a credential request; `0` never waits, which is what an unattended deployment wants |
| `ORCH_REGISTRY_TOKEN_FILE` | `/verdaccio/storage/publish-token` | Where the publisher's own credential is written |

## What a run leaves behind

```
workspace/
  runs/<run-id>/
    plan.md              the contracts, rendered for a human
    report.md            the run report (status, units, verdicts, skill)
    metrics.json         tokens, wall clock, waves, attempts
    manifest.json        configuration snapshot of the run
    registry.sqlite      the shared task registry
    registry.json        the same, as a portable snapshot
    events.jsonl         every scheduling event, with timings
    contracts/           one JSON file per unit
    results/             worker output per attempt
    verdicts/            verifier output per attempt
    logs/                worker and verifier stdout, per unit
    artifacts/           the deliverables
  skills/<name>/         accepted skills
  skills/_rejected/      refused skills, with the reason
  state/catalog.sqlite   the append-only log every run appends to
  console/               static export of the console (orchestra-cli export)
```

Nothing above is in git: `workspace/runs/` and `workspace/skills/` are ignored, so a
clone starts clean.

## Running against a local model

Two services share the image and the hardening:

- `orchestra` (default): `network_mode: none`, mock provider, no key, no cost.
- `orchestra-llm` (profile `llm`): same container, one Docker network declared
  `internal: true`. On that network `host.docker.internal` is the `modelrelay`
  container, which forwards to the host and port in `ORCH_BASE_URL` and nowhere
  else. `docker compose run` starts it; `docker compose --profile llm down` stops it.

```sh
cp .env.example .env     # set the model id LM Studio shows
make docker-llm
docker compose --profile llm run --rm orchestra-llm-cli netcheck   # endpoints
```

`ORCH_ALLOWED_HOSTS` defaults to the host of `ORCH_BASE_URL`; the client refuses any
other host, so a wrong `.env` fails at start-up instead of at the first call.

Local models are slower and chattier than hosted ones. Two settings matter:
`ORCH_HTTP_TIMEOUT_S` (a 35B model can take a minute per call) and
`ORCH_UNIT_TIMEOUT_S` (the whole unit, including retries). The plan parser is
tolerant of prose and fences around the JSON, but a model that never emits a valid
plan will fail the run at the planning step - which is the correct outcome, and the
repair round gives it one second chance.

## The catalog and the console

Every run appends to `workspace/state/catalog.sqlite`: prompts, responses, session
boundaries, agent prompt versions and skill versions, chained by hash. `orchestra-cli catalog`
prints the summary and the chain head; `make docker-up` opens Orchestra; `orchestra-cli export`
writes it as static files, which needs no port at all. What the chain
guarantees, and what it does not, is spelled out in [registry.md](registry.md).

The interface is called **Orchestra**. It is not the `orchestra catalog` command: the command
prints the same numbers in a terminal, Orchestra is the pages. They are server-rendered HTML with
no build step: the flight deck (`/`), the runs table (`/runs`, every filter a query parameter), the
analytics page (`/analytics`), the catalog (`/catalog`), the conversation (`/chat`) and the
drill-down (`/runs/<id>`). The numbers are also served as JSON (`/api/overview`, `/api/runs`,
`/api/analytics`, `/api/catalog`, `/api/chat`), so a test asserts them against a fixture catalogue
instead of scraping a page.

Orchestra runs as the agent uid (10001), the same uid the catalogue belongs to. That is not a
detail: a reader that does not own the catalogue has to open a snapshot, and a snapshot of a WAL
database is what is on disk - a run that is still going keeps every row in the `-wal`, so a
non-owner reader shows a session only once the run has ended (#249). The owner reads it read-only
*with* the WAL and sees the run as it happens.

A host with no uid - Windows - always reads it live: there is no other writer's uid to keep out of
the `-shm`, and the platform's own permissions decide who may open the file (#273). If the
catalogue cannot be read at all, the flight deck still renders with every card at zero rather
than failing the page. That is deliberate, a viewer must not take the console down, but it also
means a page of zeros is a read failure rather than an empty history: `orchestra catalog` reads
the same file and reports the error instead of the zeroes.

### What a person sees while a run is going

Two things arrive before the run ends, and both are recorded, so a page opened afterwards can
replay them.

**The answer as it is written.** The lead streams its two long model calls - the plan, and an
answer written from a procedure - and each piece is a `token` event in the run's
`registry.sqlite`. A terminal attached with `orchestra chat` prints the pieces as they arrive and
prints the finished sentence once; a run page that is still going shows them under *Writing now*.
A stream that stops halfway keeps what arrived and says why it stopped, and a plan stream that
stops is asked again without one rather than failing the run.

**Where the run is, in words.** One short sentence, written by the non-reasoning model, saying
what is happening now and what is left. Two settings decide when it is written:

| variable | default | meaning |
| --- | --- | --- |
| `ORCH_MODEL_STATUS` | `ORCH_MODEL_WORKER` | the model that writes the line. Point it at a small, fast model: it describes work already done, so thinking hard about it buys nothing |
| `ORCH_STATUS_EVERY_S` | `60` | seconds between two lines when nothing critical happens. `0` turns them off entirely |

A critical step is worth a line whatever the budget says - the plan is accepted, the first units
go out, a wave ends, a unit fails, the report is written - but two lines are never closer than
15 seconds, so a fast run does not spend its budget talking about itself. A line that cannot be
written is not an error: the run carries on, and a `status_missing` event records that it was
asked for and why it is not there.

### The CLI and the stack

Three commands, three intents, and the CLI looks at the stack itself instead of telling you to run
`make` first (#277):

- **`orchestra serve`** brings the stack up the way `chat --start` does - build unless
  `--no-build`, then `docker compose up -d` - prints the console URL, and returns. The services
  keep running: this is a start-and-detach, not a foreground server, and the stack's own console
  is what it started. Stop it with `docker compose down`.
- **`orchestra chat`** attaches to a listening run. When nothing is listening it asks the stack
  whether the services it needs are up; if they are not, it starts them **without rebuilding** (a
  chat that rebuilt would spend minutes on a Chromium image because a container was down) and
  looks again. `--start` is still the full path: build, start, and run a one-off session.
- **`orchestra stack rebuild`** is the command for "make it all new again": it builds every
  profile (`demo`, `llm`, `web` - a plain `docker compose build` leaves those images stale) and
  then starts the stack. `--no-cache` when the cache itself is the suspect. `orchestra stack
  status` says which services are up, because that is the question the other two raise.

Docker missing, or a daemon that is not answering, is a sentence a person can act on: the
commands say which command to run instead (`serve --local` for a workspace without Docker) and
`status` names the services that are down.

Two consoles exist, and they read two different workspaces. `make docker-up` and `orchestra
serve` serve the stack's, whose workspace is the `multi-agent-orchestration_workspace` docker
volume - that is where a run started with `make docker-demo` writes. `orchestra serve --local`
runs on the host and reads a directory on it (`ORCH_WORKSPACE`, or `--workspace PATH`), which is
the right console for a run you started on the host (`make demo`, `orchestra demo`). It prints
the directory it reads, and when that directory holds no catalogue it says so instead of showing
an empty page that looks broken.

Cost is the one number Orchestra will not invent. Set `ORCH_MODEL_PRICES` to a JSON object of
model to its price per million tokens in and out, and `/analytics` computes it:

```sh
ORCH_MODEL_PRICES='{"gpt-4o": {"in": 2.5, "out": 10}, "claude-sonnet": [3, 15]}'
```

A model with no price is left out of the total and named next to it, and a table that cannot be
parsed shows no cost at all with the reason, because a total computed from half a price table
looks authoritative and is wrong.

### What is installed at startup, and what an approval is still for

The index in `data/mcp/index.json` is what this deployment ships, and choosing it is the decision:
a one-shot `mcp-seed` installs every entry it lists when the stack starts, and each record says
`approved_by: deployment (shipped index)` (#294). Nothing else changes - a server the index does
not list still goes the long way, a lead asks and a person approves, and an entry that names a
`package` is still published by the publisher against a request signed with the operator's key,
never by the lead.

Adding a server to the stack is adding it to that file and restarting:

```sh
# data/mcp/index.json: name, version, transport, command, args, and the image when it needs one
docker compose up -d mcp-seed          # or just: docker compose up -d
docker compose logs mcp-seed           # what was installed, and what was already there
```

The seed is idempotent: an entry already installed at the same manifest digest is skipped, and one
whose digest changed is reinstalled, because an old version is not what the stack was deployed
with. `orchestra mcp search "<words>"` still searches the index, and `orchestra mcp install
--name <name>` still asks.

## MCP servers, and what the console shows

The MCP page answers two questions, and it used to answer only the second: **Available** is the
index this repository ships, **Installed** is what has been installed with a decision.

The index offers three servers, and the list is a product decision rather than a catalogue of
everything that could exist:

| Server | What it is for | What it can reach |
| --- | --- | --- |
| `filesystem-readonly` | read the corpus a run may read | `/data`, mounted read-only |
| `filesystem-workspace` | read **and write** files for the task | `/unit` only - the run's own unit directory |
| `playwright` | drive a headless Chromium | the proxy's network, its own image |

A server that is not on this list is not offered by default: a demo echo server, a GitHub client
that needs a token nobody configured, and a SQLite client that is `code.run` with a narrower
door. `docker/mcp/echo_server.py` stays in the repository as the stdio server the session and
isolation tests hold a real conversation with; it is a test double, not a capability.

The read-write filesystem server is confined by the container, not by the server: an MCP server
runs as the `unit` role, which mounts exactly one writable directory at `/unit`
(`runs/<unit>/exec/<name>`), with no socket and no network. Another run's directory, the corpus,
the queue and the state directory are not mounted at all, so pointing the server at `/unit` is
the whole of "read-write in an isolated workspace". Nothing is installed in a fresh deployment, so a page built from the installed
list alone says "none installed" while five servers sit one decision away - which reads as a
broken feature, not as an empty one.

The console reads both halves from the environment, and needs both:

| Variable | Meaning |
| --- | --- |
| `ORCH_MCP_DIR` | where the installed servers are (`/workspace/mcp`) |
| `ORCH_MCP_INDEX` | the index of servers that could be installed (`/data/mcp/index.json`) |

Unset `ORCH_MCP_INDEX`, and the page says the console was not told where the index is instead
of looking empty. The `needs` column carries what installing a server would take: the network
(`playwright` is the only one that reaches the proxy), an image, or a secret by name.

### The internal registry

`registry` is a Verdaccio service the stack owns (`docker/verdaccio/config.yaml`), and it is the
only place a worker installs an MCP package from. It runs the current stable (7.2.1) built with the maintained S3 storage plugin (12.1.3), and its
packages live in the stack's own object store (SeaweedFS), not on a disk:

- `ORCH_REGISTRY_BUCKET` (default `mcp`), `ORCH_REGISTRY_KEY_PREFIX` and the store credentials
  are the deployment's, and the plugin reads them by name, so nothing secret is in the config file;
- `s3ForcePathStyle: true` is what a SeaweedFS endpoint needs - a virtual-host bucket would
  resolve to a DNS name that does not exist inside the stack;
- `dynamoTableName: none` keeps the registry's own state in S3 as well, because there is no
  DynamoDB in this stack and a registry that needed one could not run here at all;
- the Docker volume that remains holds only the htpasswd file.

- **It has no uplink.** There is nothing for it to proxy from, so a package nobody approved cannot
  be installed: it is not there. The approval is what fetches the tarball from outside and
  publishes it into this registry - the one moment anything leaves the system.
- **Nobody signs up.** Publishing needs the deployment's token (`ORCH_REGISTRY_TOKEN`), so a
  worker cannot put code in front of another worker.
- **Workers reach it on `registry`, an internal network with no gateway.** The registry's own way
  out is `registryegress`, a separate bridge only the registry joins, so an install cannot become
  a way out of the stack.
- **The worker image carries node and npm, not the servers.** npm is configured with
  `NPM_CONFIG_REGISTRY=http://registry:4873`, so an install has exactly one source, and the image
  does not need rebuilding when the approved list changes.

An MCP server still runs with `network: none`: the package is installed before its container
starts, into the unit's own directory, so the server needs no network to be there.

### What the lead may read, and what it may not

The lead cannot know a version or a hash by itself: it knows a capability a task needs. So it reads
**metadata only** from the public registry (`metadata_from_upstream`) - the published versions and
the integrity the registry reports for one of them - and proposes exactly that. A proposal naming
a version nobody published, or a version without a sha512 hash, is refused before a person is
asked to approve it.

It does **not** download packages. The tarball is fetched by `publish_into_registry`, which only
the approval path calls. That separation is the guarantee, and it is a code-path guarantee: the
lead reaches the web through the proxy, which decides per host and cannot tell "metadata for this
package" from "the tarball for this package". A network-level rule is possible - allow
`GET /{package}` and deny `GET /{package}/-/*.tgz` for the lead's identity - and it is not what
this repository does today.

If the registry's answer changes between the proposal and the approval, the integrity check fails
and the install is refused: the artifact is no longer the one the person saw, and that is the
right outcome.

### Who is allowed to publish, and why it is not the lead

A lead that could read npm and publish into the registry could install a server without anyone
approving it: the approval would be a step it can skip, and the registry would afterwards look
like the package had been approved. So the two powers are split, and the split is the guarantee.

| Component | Reads metadata | Fetches the tarball | Publishes | Holds `ORCH_REGISTRY_TOKEN` |
| --- | --- | --- | --- | --- |
| lead | yes | no | no | no |
| console | no | no | no | no (it signs the request, it cannot publish) |
| `mcp-publisher` | yes | yes | yes | yes, its own |
| operator CLI | no | no | no | no |

The lead asks; the publisher acts:

1. the lead reads metadata and asks the person, naming the package, version and integrity it read;
2. the approval writes a **request** (`ORCH_MCP_REQUESTS`, default `/requests`): package, version,
   manifest hash, run, who approved - and no credential of any kind. The component that received
   the person's answer writes it: the **web console** when they click, **`orchestra chat`** when
   they type `y` at the terminal. Both sign it with `ORCH_MCP_REQUESTS_KEY`; the publisher refuses
   a request without a valid signature, and the lead mounts the mailbox read-only, so a lead cannot
   write one for itself. A run on the host uses the same mailbox, at `<workspace>/requests` unless
   `ORCH_MCP_REQUESTS` says otherwise;
3. **`mcp-publisher`** reads it, fetches that version, checks the bytes against the integrity the
   upstream reports, publishes into the internal registry, and writes an **outcome**
   (`ORCH_MCP_OUTCOMES`, default `/outcomes`);
4. the lead reads the outcome and continues - it installs from the registry with anonymous read,
   or carries on without the server and records the alternative.

A refusal and silence both refuse the install: `await_publish` raises with the publisher's reason,
or says nothing was published within the timeout, so nothing was installed. A lead that lies about
a hash gets a refusal from the publisher, not an installation.

### Where a server's package comes from

A server that ships in the image (`echo-local`) is nothing to fetch. A server that comes from npm
names its package in the manifest (`package`), and the package is **fetched from outside and
published into the internal registry at the moment a person approves the install** - not at image
build, and not when a run starts:

- `ORCH_MCP_UPSTREAM` (default `https://registry.npmjs.org`) is where the tarball comes from, and
  `ORCH_MCP_REGISTRY` (default `http://registry:4873`) is the internal registry it is published
  into. The internal registry has no uplink of its own, so this publish is the only way a package
  gets there - which is what makes "a server nobody approved cannot be installed" a fact.
- The approval asks for the **exact version** the manifest names. A registry that answers another
  version refuses the install: a server that is not the one the person chose is not installed
  quietly in its place.
- The tarball is checked against the **sha512 integrity** the upstream reported before it is
  published. Bytes that are not what the registry described never reach a worker.
- Publishing needs `ORCH_REGISTRY_TOKEN`. Without it the approval refuses, because an approval
  that leaves nothing behind is worse than one that says why.
- What was published (package, version, integrity, registry) is recorded in the manifest record,
  so an installed server traces back to what was approved.
- A fetch or publish that fails refuses the install with its reason, and writes no record.

Installing stays a decision: it runs code this repository did not write. A run asks a person
through the console before it uses a server. `orchestra mcp install --name NAME` is the operator's
own approval - the person who typed the command is the person deciding - so it signs its request
and waits for the publisher like any other approval, rather than installing into a directory of its
own. It needs `ORCH_MCP_REQUESTS_KEY` and refuses without it, because an unsigned request would be
refused by the publisher anyway and a record nothing published is worse than a refusal that says
why. It also needs the two mailboxes mounted: `ORCH_MCP_REQUESTS` (default `/requests`) and
`ORCH_MCP_OUTCOMES` (default `/outcomes`), the same volumes the console and the publisher share.

## Starting a run from Orchestra

Orchestra can ask for a run: the form on the flight deck sends a task, and nothing else. The page
never names an image or a command line - a request that describes a container is more power than
"start a session" needs - so it writes `{"task": "..."}` into the `tasks` inbox volume, and
`run-supervisor` turns that task into a run with the same `supervise()` call `orchestra demo`
uses, one task at a time. `ORCH_CONSOLE_TASKS` names that directory for both sides (in Compose,
`/tasks`), so the console can write the inbox and nothing else in the queue.

Two guards make the write route safe to have: every form carries a token this server issued at
start-up, and a POST whose `Origin` is not the console's own is refused. Both are tested, and so is
the refusal of a form without the token.

The outcome of each task is written to `tasks/done/<id>.json` - the run id and the exit code, or
the reason it was refused - so a task that did not run says why rather than disappearing.

## A catalogue another uid owns

`sqlite3.OperationalError: unable to open database file`, raised from
`open_catalog` the moment a run starts, means the catalogue exists but the uid that runs the
lead (10001) may not open it. The file is owned by root, almost always because something running
as root opened it first: the console used to create it just by rendering a page (#245), and a CLI
command that writes can still leave root-owned `-wal` and `-shm` files next to it.

The console no longer opens the catalogue for writing, so the cause is gone there. For a
workspace that is already in that state, `workspace-init` repairs a root-owned catalogue at every
`docker compose up` (`chmod 0666`, the one lever available without `CAP_CHOWN`). To repair one
without restarting the stack:

```sh
docker compose --profile demo run --rm --no-deps --entrypoint sh orchestra -c \
  'chmod 0666 /workspace/state/catalog.sqlite*'
```

Repair the modes, do not delete the files: the catalogue is the run history, and removing a `-wal`
throws away whatever the last writer had not checkpointed yet.

## What GitHub checks, and what to do when one fires

The `security` workflow watches the repository itself; the main CI proves the stack works. Four
jobs, each its own failure (#263):

| Job | What it answers | When it fails |
| --- | --- | --- |
| `dependencies (pip-audit)` | does a tool the suite runs on have a known CVE? | update it in `pyproject.toml`; the project itself has no runtime dependency |
| `static analysis (bandit)` | is there a pattern in `src/` that is a vulnerability waiting for a caller? | fix it, or add a skip to `.github/bandit.yaml` **with the reason it is safe here** - a skip without a reason is a hole |
| `secret scan (gitleaks)` | did a credential ever enter the history? | rotate the credential first, then clean up; the scan redacts what it finds |
| `coverage` | how much of `src/orchestra` the suite exercises? | it does not fail: it posts the number on the pull request, so a change that adds a module and no test is visible in review |

**Dependabot** opens grouped update pull requests weekly: Python, the GitHub Actions, and the
Docker images (the base images in `docker/`, and the services `compose.yaml` names by tag). A
dependency pull request is a normal pull request: it runs every gate, and one that moves a pinned
digest is read before it merges, because a digest change is a different image rather than a patch.

**CodeQL** (`.github/workflows/codeql.yml`) runs the `security-and-quality` query pack on every
push to `main`, on every pull request, and weekly: it finds the patterns bandit does not model and
a reviewer does not see. It runs on the free plan because this repository is public; on a private
one, code scanning needs GitHub Advanced Security, and the job fails with that message rather than
passing silently - a check that quietly stops checking is worse than no check.

A CodeQL finding is triaged like a bandit skip: fix it, or dismiss it in the Security tab **with
the reason it is safe here**. The scan itself is not configurable to ignore a file: an ignored file
is a file nobody scans.

## Reading a failure

The process says more than the report does: a run ends with an exit code, and a caller - a CI
job, a `make` target, a scheduler - reads that, not the Markdown. The supervisor sets it
(`src/orchestra/supervisor.py`), and when the lead itself exits with one of these codes the
supervisor passes it through rather than translating it.

| Code | Name | What it means | What a caller should do |
| --- | --- | --- | --- |
| `0` | `EXIT_ACCEPTED` | The run happened and every unit was accepted | Nothing; the report is the evidence |
| `1` | `EXIT_FAILED` | The run happened and failed - a unit failed, or the lead stopped on its budget | Read the report; retrying the same task may hit the same wall |
| `2` | `EXIT_REFUSED` | The run **never started**: a configuration problem the supervisor found first (a run directory it cannot create, a contract that does not validate) | Fix the configuration; this is not a transient failure, and retrying it unchanged wastes a run |
| `3` | `EXIT_STOPPED` | The run was stopped from outside (a signal, a person detaching) | Nothing failed; start it again when you want it to run |

Treating `2` as "try again" is the mistake this table exists to prevent: nothing ran, so there is
nothing to retry until the configuration changes.


- **`status: incomplete`** - at least one unit failed. Open `report.md`, look at the
  units table, then the verdict for that unit in `verdicts/`.
- **`status: blocked`** - a dependency failed, so a later wave could not start. The
  registry marks those units `blocked` with the reason.
- **A unit that always revises** - read its verdict: the deterministic checks list
  what was missing, with rule id and line. That is the verifier doing its job, not a
  bug.
- **`timeout after Ns`** - the unit was killed at `ORCH_UNIT_TIMEOUT_S`; its partial
  log is in `logs/worker-<unit>.log`.
- **`Operation not permitted` on `/workspace/state/catalog.sqlite`** - the orchestrator
  runs as root but cannot `chmod` another uid's file. Stop writers and back up
  `workspace/catalog*` first. Older isolation checks could replace the live
  catalog on a writable mount. If the regular file belongs to the agent (uid
  10001), repair just its ownership once, then check the history:

  ```sh
  docker compose --profile demo run --rm --no-deps --cap-add CHOWN --entrypoint chown orchestra --no-dereference --from=10001 0:0 /workspace/state/catalog.sqlite
  docker compose --profile demo run --rm --no-deps orchestra catalog
  ```

  Opening the catalog sets mode `0600`. If the chain is **BROKEN**, restore a
  matching catalog and anchor from backup before appending more history. Changing
  ownership cannot recover deleted rows. The agent must not have write permission
  on the workspace directory itself, or it can replace files regardless of mode.
- **`connection refused` to the model** - LM Studio's server is not started, or it
  is bound to `127.0.0.1` only. Start it in the Developer tab and allow local
  network access, then run the `netcheck` command.
- **`Network is unreachable` to the model** - the container is on the internal
  network without the relay in front of it (an old `compose.yaml`, or `run
  --no-deps`). `docker compose --profile llm logs modelrelay` shows each relayed
  connection.
- **`HTTP 401` / `invalid_api_key`** - LM Studio has authentication enabled. Put
  its API token in `ORCH_API_KEY` in `.env`.
- **`no JSON object found`** - the model answered in prose. Lower the temperature,
  raise `ORCH_LLM_MAX_TOKENS`, or pick a model with better instruction following;
  the unit fails rather than inventing a plan.

## Cost with a real provider

The demo makes one planning call, one classification call per audit unit, one
verification call per unit and one skill call. On the six-module corpus that is
around a dozen calls. Set `ORCH_TOKEN_BUDGET` before pointing it at a paid endpoint:
the budget is checked on every charge and stops the run instead of overspending.

## Upgrading the demo task

The task is intentionally one plug-in: `src/orchestra/demo/audit.py` holds the rules
and their verifier. Most requests need no plug-in at all: the lead plans `generic`
units, which a model works with the granted tools. A task that needs deterministic
ground truth, as the audit does, adds a worker handler for its `kind` and a
deterministic check in the verifier. Nothing in the scheduler, the registry, the
sandbox or the skill gate has to change.

## Reading a prompt in full

The console is a view of the catalogue, not a second copy: the prompt it shows is the text
the catalogue recorded, which is the text the model was handed. Every prompt, response and
report is rendered whole in a scrolling block with its size in characters and estimated
tokens - nothing is cut silently. If a local server reports far fewer prompt tokens than we
sent, the call is marked as truncated: that is the model's context window, not our prompt.
