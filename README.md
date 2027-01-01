# Multi-Agent-Orchestration

A runnable demo of a multi-agent orchestration stack: one lead agent decomposes a
task into independent units, spawns workers that each execute one contract, has the
result verified by an agent that did not write it, and turns what worked into a
skill that has to pass a validation gate before it is kept.

Everything runs inside a hardened Docker container: read-only root filesystem, a
single writable volume, no network, no capabilities beyond SETUID/SETGID, and
agent-run code in its own uid. The demo is
offline by default - no API key, no cost, deterministic output - and the same code
path accepts any OpenAI-compatible endpoint.

```sh
docker compose --profile demo run --rm orchestra demo
```

## The principle

The point of the repo is not "many agents". It is that a team of agents is only
worth its cost when the work can be **decomposed into units that are verifiable on
their own**. Six rules carry that idea, and each one is enforced in code here:

1. **One contract per unit.** Objective, deliverable, acceptance criteria, out of
   scope. A unit missing one of the four is rejected before anything is spawned.
2. **Independent units, scheduled in waves.** A unit declares its dependencies; the
   registry hands it out only when they are accepted. No message passing, no
   "phone game" between agents.
3. **Results travel through files, not context.** Workers write artifacts; the lead
   sees a path, a summary and a verdict. That is what keeps one lead able to drive a
   large team.
4. **Verification is separate and fresh.** The verifier gets the deliverable and the
   criteria, never the author's reasoning, and it recomputes the ground truth where
   it can. An agent that grades its own homework always passes.
5. **Budgets are hard.** Tokens, wall clock, unit count. A run that cannot stop on
   cost is not production ready.
6. **Skills are generated, then gated.** A skill is kept only if it passes held-out
   cases without regressing an existing one. Writing a skill is not the same as
   having one.

The counterpoint is part of the design: on current models a single well-tuned agent
often beats a multi-agent system, and multi-agent pays off mainly when the work
really does split into independent, checkable pieces. This repo is the shape of the
system for the cases where it does - not an argument for spawning agents everywhere.

## What one run looks like

`orchestra demo` audits the six Python modules in `data/sample_repo/` against six
static rules (bare except, mutable default argument, eval/exec, print in a library,
hardcoded credential, `shell=True`) and merges the findings into one report.

```
[   0.18s] plan             7 units planned
[   0.18s] wave             wave 1: 4 units
[   0.91s] ok               audit-mod_01_config: accepted
[   0.91s] ok               audit-mod_02_loader: accepted
[   0.91s] ok               audit-mod_03_rules: accepted
[   0.92s] warn             audit-mod_04_runner: revised, requeued
[   0.92s] wave             wave 2: 3 units
[   1.18s] ok               audit-mod_04_runner: accepted
[   1.19s] ok               audit-mod_06_utils: accepted
[   1.19s] wave             wave 3: 1 units
[   1.32s] ok               synthesis-report: accepted
[   1.84s] skill            skill repository-static-audit: passed
[   1.85s] done             run accepted: accepted=7
```

That `revised, requeued` line is the demo's most important output. On its first
attempt the worker for `mod_04_runner.py` drops one real finding - a deliberate,
documented fault injection (`ORCH_DEMO_INJECT_FAULT=1`) - and the verifier catches
it, because it recomputes the six rules from the source instead of trusting the
deliverable:

```
- `audit-mod_04_runner` attempt 1: REVISE (deterministic checks: 1/2 passed)
  - [blocking] R006 at line 8 was not reported
- `audit-mod_04_runner` attempt 2: ACCEPT (deterministic checks: 2/2 passed)
```

Set `ORCH_DEMO_INJECT_FAULT=0` for a clean run; the verifier still runs, it just has
nothing to catch.

Every run writes its own evidence under `workspace/runs/<run-id>/`: `plan.md`,
`report.md`, `metrics.json`, `registry.json`, `events.jsonl`, the per-attempt worker
results and verifier verdicts, and the artifacts themselves.

`workspace` is a Docker named volume, not a folder in this checkout (#184): the stack owns
it, and the trigger names it instead of a host path. Three ways to read what a run left:

```sh
docker compose --profile demo up -d console   # http://127.0.0.1:8080, every run
make docker-fetch RUN=<run-id> DEST=./out     # one run, copied to ./out/<run-id>
```

A `workspace/` directory from before this change is no longer read: the volume starts empty,
and that is deliberate. Nothing is migrated for you.

## Layout

```
src/orchestra/
  cli.py              run | report | skills | netcheck | isolation-check
  config.py           environment only, no config file
  jsonio.py           tolerant JSON extraction (local models answer in prose)
  contracts.py        the four-field contract and its validation
  registry.py         SQLite task registry, the only shared state
  catalog.py          append-only session/agent/skill log with a hash chain
  web.py              the console: it shows a run, and can start or answer one
  sandbox.py          path jail, write quota, atomic writes
  budget.py           tokens / wallclock / units
  artifacts.py        content-addressed references
  observability.py    JSONL events, the human report
  agents/lead.py      plan, waves, retries, stop conditions
  agents/worker.py    one process, one contract, one deliverable
  agents/verifier.py  fresh context, deterministic checks, verdict
  agents/skill_writer.py  traces -> skill folder -> gate
  prompts/            the four prompts, as files, not strings in code
  demo/audit.py       the demo task: rules R001-R006 and their verifier
  skills/             skill store and acceptance gate
data/sample_repo/     the audited corpus (read-only at run time)
data/evals/cases/     held-out cases for the skill gate
tests/                116 test modules, over 1,600 tests, including end-to-end runs
docs/                 the ten documents, listed below
docker/               Dockerfile, isolation check
compose.yaml          the hardened runtime (offline service + optional llm profile)
.env.example          model connection and run limits, no secret
```

## The docs, by the question they answer

The README is the argument; these are the detail, and none of them repeats another.

| Document | The question it answers |
| --- | --- |
| [architecture.md](docs/architecture.md) | which part does what, and in which direction the work flows |
| [task-contracts.md](docs/task-contracts.md) | what a unit is told, what the four mandatory fields are, and what validation rejects |
| [execution.md](docs/execution.md) | how an agent runs code here, what limits it, and what that does not protect against |
| [skills.md](docs/skills.md) | what a generated skill is, and the gate it has to pass to be kept |
| [agents.md](docs/agents.md) | how a specialist agent is proposed, versioned and summoned again |
| [registry.md](docs/registry.md) | the append-only catalog, sessions, and what the console reads from it |
| [scheduler.md](docs/scheduler.md) | how a request gets a clock, and the mount that keeps the orchestrator the only writer |
| [vault.md](docs/vault.md) | where a secret lives, how it is used, and what the vault never does |
| [security-model.md](docs/security-model.md) | what is being defended against, and which job checks each claim |
| [operations.md](docs/operations.md) | every configuration variable, what GitHub checks, and what a maintainer does when one fires |

## The person's files: profile, soul, identity

Three small Markdown files in `workspace/profile/`, sent with the lead's prompt on every run
(#179):

| file | what it holds | budget |
| --- | --- | --- |
| `USER.md` | stable facts and preferences about the person, one directive per line, each starting `Always`, `Never` or `Prefer` | 4,000 characters |
| `SOUL.md` | how the agent sounds and what it will not do in a conversation | 2,000 characters |
| `IDENTITY.md` | the name the person gave it, and one line of self-description | 400 characters |

The lead keeps them current itself: a direct reply may carry `"profile": {"identity": ...,
"soul": ..., "user": ...}`, the runtime writes each file under its budget and records the
change in the registry and the catalogue with its digest. A file over its budget is **refused
with the reason**, never truncated, and the refusal is appended to the reply so a person is not
told their preference was taken when it was not. The first run of a workspace with no profile
gets a one-time ritual: the lead asks what to call it and how to sound, and writes what it was
told. Only the lead mounts this directory; a unit sees nothing of it.

## Registry, sessions and the console

Every run writes to one append-only catalog, `workspace/state/catalog.sqlite`:

- **exchanges** - the authoritative log. Every prompt and every response, from the
  lead's plan to each worker's classification, each verifier's verdict and the skill
  writer's output, plus session boundaries and registrations. Each row stores the
  hash of the row before it.
- **sessions, agents, skills** - projections rebuilt from the log: what ran, which
  agent prompt version (by digest) and model it used, which skill version it reused
  or produced.
- **inflight** - the call that has not answered yet: the role, the kind, the model, the
  prompt and when it started. The lead writes it in the catalog; a unit cannot (it mounts only
  its own directory), so it writes one `call.json` there and the console reads both. It is written before the request is sent and removed when
  the answer arrives, so the console can say what the system is doing right now instead of
  showing a run that looks stuck. It is not part of the chain: an exchange row is written
  once, complete, and the table that holds it refuses UPDATE on purpose.

```sh
docker compose --profile demo run --rm orchestra-cli catalog    # sessions, agents, skills, chain status and head hash
docker compose --profile demo up -d console      # Orchestra on http://127.0.0.1:8080: read, start and answer a run
make docker-up  # the whole stack, console included, on http://127.0.0.1:8080 (no run)
docker compose --profile demo run --rm orchestra-cli export --out /workspace/console     # the same pages as static HTML, for a machine with no port
```

`make docker-up` starts the scheduler, the trigger and a `console`
service that serves the `workspace` volume. That service is the only container in this repo
that publishes a port, and the port is bound to `127.0.0.1`: nothing off the machine
can reach it. It holds no Docker socket, joins no agent network, and opens the catalog
read-only: it never appends to it. Its workspace mount is read-write because SQLite's WAL
needs a shared-memory file next to the database, and because it writes exactly two things -
a task file in `queue/tasks/` when a person starts a run, and a turn when they answer one.
Every write route carries a CSRF token and an origin check, and the page never names an
image or a command line: the console asks for work, it does not describe a container.
A published port
needs an ordinary bridge network, so the container does have a route in principle;
nothing in it needs one, and `docs/security-model.md` states the trade-off instead
of claiming "no container publishes a port".

### Talking to a running orchestrator

```sh
orchestra chat              # attach to the live session, no run id to remember
orchestra chat --list       # what it can see: run id, live or stale, age
orchestra chat --run <id>   # the explicit form, same as `orchestra assistant --run <id>`
```

A run has to have been started with `ORCH_CONSOLE=1` for its console socket to exist.
`chat` looks under `workspace/runs/<id>/console.sock`, newest first, and connects
before believing a socket file: a dead run leaves the file behind, so presence proves
nothing.

`orchestra chat --start` is the one command that does the rest: it brings the stack up
(`docker compose up -d trigger scheduler console`), then opens the conversation **in one
container** (`orchestra session`), so the console socket is a local file and never has to
cross a bind mount - which is what makes it work on Docker Desktop as well as Linux.
`--local` runs `orchestra session` on the host instead, for someone without Docker:

```sh
orchestra chat --start           # stack, then a prompt: type what you want done
orchestra chat --start --llm     # the same with the llm profile (a real model)
orchestra chat --start --mock    # force the deterministic mock model
orchestra chat --start --local   # same, without Docker
orchestra session                # the conversation alone, in this process
orchestra session --task "..."   # one request, then exit (scripts and CI)
```

**Nothing runs until you ask.** `--start` starts the containers and then waits at a
`>` prompt. With a real model, the lead can answer directly in your language, ask
one clarifying question, or delegate work. For example, `Bonjour` should get a
greeting, not an audit menu. A direct reply is saved as the run report without
starting workers or generating a skill. Delegated work runs in `generic` units: a
model-driven worker reads its contract, calls only the tools it was granted (one
JSON action per turn, at most 12 turns), and returns the complete deliverable,
which the runtime writes and the verifier judges. When the run ends, the lead
answers in the chat with the accepted deliverable; `orchestra run` prints the same
text in the `answer` field.

**A run that could not finish says so in words a person can act on.** Instead of
the unit table (`failed (timeout after 900s)`), the answer names what stopped the
run and the setting that bounds it, with the value in force and one worth trying:
`a unit hit its own time limit (diagnostic-voies): ORCH_UNIT_TIMEOUT_S is 900, try
1800`. The same reasons go into a `failure` block of the run manifest and the
report's *Why the run stopped* section, and the per-unit detail stays in
`report.md`. A reason that no setting bounds - a dependency on a failed unit, a
verification refusal - says what happened and invents no knob. The console never
reports the exit code alone.

The lead answers "what can you do?" as a general assistant, not with an
inventory of the example files. It offers the demo's `audit` and `synthesis`
units only when `sample_repo` is available and the **current** request or
clarification names the repository, a module or a rule (R001-R006). An earlier
audit stays in the chat history so you can refer to its report without running
it again. The offline mock runs the demo for explicit commands such as
`Audit sample_repo` or `Audite sample_repo` and plans one generic unit otherwise.

Progress and questions come back on the same prompt. When a run finishes you
get the prompt again for the next request. An empty line or Ctrl-D ends
the session; Ctrl-D during a run detaches and the run keeps going.

Each request is its own run, and the session remembers them: `workspace/chats/<session>.jsonl`
holds what each request asked and what came of it (status, report path), and the lead reads
the last eight into its planning prompt, so "now summarise it" knows what "it" is. `--session`
resumes a session by name. A run started outside a chat gets no history and plans exactly as
before.

The conversation is written to `workspace/runs/<run>/console.log`, one JSON object per
line, both directions. Detach with Ctrl-D, come back with `orchestra chat --run <id>`, and
the earlier exchange is printed before the live one continues. A transcript that cannot be
written is skipped silently: it is never the reason a run stops talking.

The demo is a separate command, on purpose - it was never something to launch by
accident:

```sh
orchestra demo                   # the canned audit demo, locally
make docker-demo                 # the same, in the container
make docker-llm                  # the demo against the model in .env (LM Studio)
```

`--start` builds the images first (`docker compose --profile <demo|llm> build`, so the
container never runs the previous code: the service the session runs in carries a profile,
and a build without it skips that image), then brings the stack up, then runs `session` in
`orchestra` or, with the `llm` profile, in `orchestra-llm`. It hands compose the host path
of the read-only inputs, `ORCH_HOST_INPUTS` (`./data`), relative to where you run it, unless
your shell or `.env` already names it. The workspace needs nothing from the host: it is a
named volume, and the trigger mounts it by name (#184). Without `--llm` or `--mock` it reads
`ORCH_PROVIDER` from `.env`: a person who configured LM Studio gets their model, not the
mock one. `--no-build` skips the build when you know the image is current.

Re-consumption is real, not decorative: a session looks for a skill whose gate
passed, records `skill_reused`, passes its path into every audit contract, and the
worker loads that skill's `scripts/scan.py` instead of the built-in engine. A run
that produces the same skill text again records `skill_confirmed` instead of minting
a duplicate version. When nothing matches, a plan can ask for a skill of its own
(`ORCH_PLAN_SKILL_WAIT_S`): the proposal runs in its own container, and the units
carry it if it is ready inside that budget. The plan never waits forever, and the
report says whether they carried it or started without it. Agents are registered by role with a prompt digest, so a changed
prompt is a new version rather than an invisible edit.

Agents are capital too (#198). A unit may name a stored agent - a folder under
`workspace/agents/<name>/` with a description that acts as a trigger, a charter and an
optional method - and the lead hands that unit the charter of the registered version. The
plan shows which agent runs each unit before the units start, the lead finds a specialist by
intent through the agents' own index, the catalogue records one version per charter, a
finished run proposes the specialist it proved, and `report.md` names the agent behind every
deliverable. A charter is
text, not permission: tools, scope, budget and the verifier still come from the contract, and
`SOUL.md`/`IDENTITY.md` stay with the person's own assistant. See
[docs/agents.md](docs/agents.md).

On immutability, precisely: `UPDATE` and `DELETE` on the log are refused by SQLite
triggers, only the orchestrator holds a write connection (workers return their
exchanges, the lead appends them), and the hash chain makes any edit detectable. It
does **not** stop a process with write access to the workspace file from rewriting
the whole log and recomputing the chain - that needs an external anchor for the head
hash, which this repo exposes but does not do for you. The console shows the head
hash for that reason. Details and the full list of limits:
[docs/registry.md](docs/registry.md).

## Long-term memory: a graph that is curated, not only appended

Memory is not a list of facts with a timestamp. It is a graph: an entry is a `:Memory`
node, the things it talks about are `:Entity` nodes (a person, a service, a file, a
decision, a concept), subjects are `:Theme` nodes, and a relation is a node of its own,
joined to its two ends as `(:Entity)-[:SUBJECT]->(:Relation)-[:OBJECT]->(:Entity)`, so
the edge itself carries a predicate, a one-sentence statement, its source, its timestamp
and its digest. A relation can therefore be sourced, corrected and verified exactly like
an entry, which is the whole reason it is a node rather than an arrow.

Three rules apply to the graph as they apply to memory, and none of them is optional: a
node without a source is refused before the write, a value the vault recognises is
refused before the write, and a correction supersedes instead of overwriting, so the
previous statement stays readable.

Agents propose, the lead decides. A worker puts `memory_proposals`, `entity_proposals`
and `relation_proposals` in its final answer (a curator may also put its proposals in the
`proposals` object of a JSON deliverable); the runtime hands them to the lead in the
unit's result, and the lead reads them only once the verifier has accepted the unit - a
rejected attempt rests on a deliverable nobody vouched for, and its retry proposes again.
The lead accepts or rejects each one, the decision is recorded (`entity_accepted`,
`relation_rejected`, ...) with its reason, and only an accepted proposal is written, with
the unit that proposed it as its source. A model never writes the graph on its own: an
agent-run model that could plant a fact would be a fact later runs believe.

The lead is the one agent that writes memory itself. When someone asks it to keep
something ("remember that I am Kevin"), its reply or its plan carries
`"remember": [{"scope": "person", "text": "..."}]` - at most eight entries, each one
sentence of at most 500 characters, the same bound as a worker's proposal - and the
runtime writes each entry with `lead:<run-id>` as its source, through the same source and
vault checks. An entry that is not written (memory off, a secret, a store that did not
answer) is recorded as `memory_refused` and said in the answer, with its scope and reason
but never its text, so a reply cannot say "noted" while nothing was kept. A malformed
`remember` gets the same repair round as a malformed plan.

An entry also says what it is about, so the graph links what it keeps. Each entry (and a
worker's `memory_proposals`) may carry `"about": [{"name": "Kevin", "kind": "person"}]`,
up to four entities, and `"relations": [{"subject": "Kevin", "predicate": "uses",
"object": "French"}]`, up to four, whose statement is the entry's own sentence. Once the
entry is kept, the lead joins it to each entity with a `MENTIONS` edge sourced like the
entry, and writes the relations. A name the graph already holds - case aside, or as an
alias a merge absorbed - is that entity, not a new one, so two entries about the same
person meet at one node. A sentence memory already holds - case and scope aside - is not
written twice: said again with its `about`, the existing entry is linked
(`memory_exists`), which is how an entry kept before it had links gets them; asking the
lead to link what it knows makes it restate what it recalls. Every link is recorded (`entity_written`,
`memory_linked`, `relation_written`), and one that cannot be written - no database, a
secret in a name - is recorded as `knowledge_rejected` (`relation_rejected` for a
relation) and leaves the entry kept: the fact matters more than its place in the graph.
What the registry and the event log keep of a proposal, a link or a refusal goes through
the vault first, so a secret value in it is recorded as `secret://NAME` - even when that
value is the very thing refused. A proposal the lead cannot decide - a malformed field, a
graph that fails mid-decision - is recorded as rejected and the run goes on: the unit's
work was already accepted.

Facts and their direct links are saved before the reply. **Automatic curation runs
asynchronously after each run** that added a graph-backed memory, a mention or a
relation on an entry, not when the person leaves the chat. A read, an identical
replay and a run's own bookkeeping summary do not trigger it. One job carries the
changed entry IDs and remaining token budget, not the conversation. The lead writes
that job into its own run directory and asks the trigger for a **curator container**:
one more role in the table, with that run's directory, the memory, the catalog and
nothing else, removed with the job. No profile keeps a curator waiting - a review that
finds no container runtime is recorded as `curation not queued` and the run goes on -
and none of this waits for the model before accepting the next request. The outcome is
`curation.status.json` in the run, shown by the report and the console.

The review looks for gaps: if a fact names A and B and a different current statement
connects A to C, a missing link between C and B is a **candidate**, not a conclusion.
Only when there are candidates does the lead ask its model for a second reading
(one budgeted call, at most 24 pairs per run).
It can abstain or choose an offered pair, direction and allowed predicate, with a reason.
For example, `collection -> has_member -> member` can connect a collection to each
member named in a later fact. A shared
neighbour alone is not evidence. The runtime uses the original sentence and existing
entities, checks again for corrections before writing, records both evidence IDs in
`knowledge_reorganised`, and never replaces a direct link. The offline mock abstains.

To review existing facts, ask the lead to connect what it knows, naming the subject
to focus the recall. Adding missing links to the original sentences runs the same
review without duplicating the entries. A `curate` unit also receives bounded, sourced
context and upstream deliverables and can propose missing links via `memory_proposals`.

The graph is curated too. Duplicates merge into one entity that names the others as
aliases, an entity is re-filed under the theme that describes it, and a relation whose
end changed is re-pointed - each as a new sourced node that supersedes the previous one,
never as an edit in place. A `curate` unit is an ordinary agent with a curator brief: it
proposes merges, re-filings and re-points with a reason, and the lead decides them like
any other proposal. Every structural change is recorded as `knowledge_reorganised` with
what changed, by whom and why. Nothing is deleted, ever: the graph only grows, and the
current view is what the supersession chains leave standing.

What the lead reads back is bounded. Before it plans, the lead recalls the eight newest
entries that are not a run's own summary - `run:<id>` is bookkeeping, counted but not
recalled, or a few runs would push every kept fact out - so what someone asked it to keep
reaches the next conversation, with or without a database. With one, recall also goes by
the themes and entities the request mentions, capped at eight entries and six relations.
Every line carries its source and is given as context, not instruction - an unbounded
graph in a prompt is how a context window dies, and a line without a source is a claim
nobody can check. A database that is configured but unreachable is a
recorded warning (`memory_refused`), never a failed run: the work someone asked for does
not stop because a store did not answer.

### Recalling by meaning

Names and recency find what a request spells out; they do not find a fact worded
differently from the question, and a graph that grows past eight entries would show the
newest, not the relevant. With an embedding model configured, memory is also searched
**by meaning**:

- **On graph writes.** A fact, an entity (name, kind, aliases) and a relation (as the
  sentence `subject predicate object: statement`) are embedded and stored in SeaweedFS's
  vector API (S3 Vectors), keyed by the node's own id. A correction, a merge or a re-point
  drops the vector of what it superseded. The index holds the vector, the node's kind and
  scope and a digest of the text it came from - never the text: Neo4j stays the source of
  truth, and a vector whose node was superseded in the meantime is dropped when it is
  resolved. Run summaries (`run:`) are not indexed. Indexing is synchronous, after
  Neo4j commits. If it fails, the graph write stands, a warning is logged and subsequent
  calls back off for 30 seconds. Run `reindex-memory` to repair missed writes.
- **On recall.** The task is embedded and SeaweedFS returns up to 24 nearest IDs by
  cosine distance. Neo4j resolves current nodes before the reranker judges the first
  12. The lead follows one hop to related entries and relations. Semantic results,
  explicit names and up to three recent facts share **eight entry and six relation
  slots** in that order. Text is capped at 1,000 characters per line, plus the source.
  Without a working index the original recent and named recall still runs.
- **The reranker is a filter, not a score.** The tested LM Studio server exposes
  `qwen3-reranker-8b` through `/v1/completions`, not a rerank endpoint with scores.
  It answers `yes` or `no` per candidate. Confirmed matches come first, unjudged
  candidates keep vector order and rejected IDs cannot return through another source.
  To retain indirectly useful facts, the closest hit survives a refusal by default
  (`ORCH_RERANK_KEEP=1`; use `0` for strict filtering).
- **The index follows the model.** Its name carries a digest of the embedding model and
  dimension, so switching either creates a new index instead of mixing two vector spaces.
  `orchestra reindex-memory` then fills it from Neo4j; it embeds only what is missing or
  changed (`--force` redoes everything, `--dry-run` only counts), skips any node that holds a
  value the configured file vault knows, and removes superseded vectors.
  `orchestra recall "<task>"` shows the semantic results and sources without running a task.

Embedding and reranking use local compute but are not charged to the chat token budget.
The retrieved text counts when the lead sends it to the chat model.

Set `ORCH_EMBED_MODEL`, optionally `ORCH_RERANK_MODEL`, and the store's memory credential
in the `llm` profile. See [setup and backfill](docs/operations.md#semantic-memory).

Secrets live in a vault, not in the environment. OpenBao runs as a service of its own on
an internal `secrets` network whose only other members are the orchestrator and the
console; a secret is read by name, at the moment of use, through a small HTTP client with
no added dependency. A value the vault handed out is redacted like a value from the file,
and a vault that does not answer fails the one operation that needed it, with a named
reason, instead of the run.

The console shows all of it on `/memory`: themes as groups, entities with their kind,
relations as labelled arrows whose statement, source and state sit under the graph and
in the arrow's `<title>`, and the entries with the entities they mention - an `about`
column in the table, and dashed arrows from each entry to its entities in the drawing,
where two entries about one entity meet. Inline SVG, no
script, no external asset, read-only, with a `verify` that re-hashes every node and
reports a hand-edited one.

## Publishing a run's page

A run can publish its result as one self-contained page in a local S3 store (SeaweedFS),
and the console serves it on the loopback port:

```sh
orchestra publish <run-id>          # renders runs/<run-id>/index.html into the store
# then open http://127.0.0.1:8080/pages/<run-id>/
```

The page carries the report, the metrics and the artifact list, with inline CSS, no script
and no external asset: it opens offline. `ORCH_S3_URL`, `ORCH_S3_ACCESS_KEY` and
`ORCH_S3_SECRET_KEY` in `.env` point at the store; compose refuses to start without the
credentials, and the store publishes no host port.


## The vault: one token in .env, nothing to initialise

Secrets live in OpenBao, on PebbleDB storage in a Docker volume, so a restart keeps them. The
container initialises and unseals itself on start, so the only thing you fill in is `.env`:

```sh
# in .env, once: a long random value you choose
ORCH_VAULT_TOKEN=<a long random string>
```

```sh
docker compose up -d openbao      # initialises on first start, unseals on every start
```

On the first start the container generates an unseal key and a root token and keeps them in
`openbao-keys`, a Docker volume **no other service mounts**. It then registers the token from
your `.env` with a policy that can read and write `secret/data/ORCH_*` and nothing else, and
starts. Nothing is printed, nothing is copied, and the root token never reaches your `.env`,
a log or a command line.

**Optional, and worth understanding before you run it.** You can copy the memory password into
the vault once, with the token from `.env`:

```sh
docker compose --profile demo run --rm -T orchestra-cli vault put ORCH_NEO4J_PASSWORD --from-env
docker compose --profile demo run --rm -T orchestra-cli vault ls      # names only, never values
```

Skip it and the stack still works: the memory client reads `ORCH_NEO4J_PASSWORD` from the vault
when it is there, and otherwise from `.env`, printing `vault: could not read
ORCH_NEO4J_PASSWORD: ...` once so you know which one it used. A vault that is sealed, absent or
missing the secret never fails a run.

What the vault does **not** do today is remove the plain-file copy: `compose.yaml` configures
the database container itself with `NEO4J_AUTH: "neo4j/${ORCH_NEO4J_PASSWORD:...}"`, so the
value has to stay in `.env` and it is also in the orchestrator's environment as that fallback.
Copying it into the vault changes where the orchestrator reads it, and nothing more, until the
fallback itself is removed.

`--from-env` reads the value from the variable of the same name, so the same command works in
PowerShell, `cmd`, bash and CI - no pipe, no `printf`, no quoting. A pipe works too
(`$env:ORCH_NEO4J_PASSWORD | ...` in PowerShell, `%ORCH_NEO4J_PASSWORD%|` in `cmd`), and the
value is stored without a trailing carriage return either way. There is deliberately no
`vault get`.

**What this costs, plainly**: the vault opens itself from a key on the same machine, so anyone
who can read the `openbao-keys` volume - or root on the host - can open it. That is weaker than
unsealing by hand, and it is the trade-off chosen here so that a restart needs no human. If you
change `ORCH_VAULT_TOKEN`, the new value is registered on the next start of the container.

## Quickstart

Docker (the intended way). **Six** values are required in `.env`, and compose refuses to
start without any of them - it names the missing one instead of starting something half
configured:

```sh
cp .env.example .env
# ORCH_NEO4J_PASSWORD:  the password of the database that holds long-term memory
# ORCH_VAULT_TOKEN:     a long random value you choose. The vault container registers it with
#                       the application policy on start; it is not a root token
# ORCH_S3_ACCESS_KEY:   the store's access key (the page store, SeaweedFS)
# ORCH_REGISTRY_TOKEN:   the MCP publisher's own credential, distinct from every other key
# ORCH_S3_SECRET_KEY:   the store's secret key
# ORCH_S3_CONSOLE_ACCESS_KEY:  the console's own store key, read-only, and a different value
# ORCH_S3_CONSOLE_SECRET_KEY:  the console's own store secret
# ORCH_S3_ATTACHMENTS_ACCESS_KEY / ORCH_S3_ATTACHMENTS_SECRET_KEY:
#                             the orchestrator's key on the attachments bucket, read-only
# ORCH_S3_ATTACHMENTS_CONSOLE_ACCESS_KEY / ORCH_S3_ATTACHMENTS_CONSOLE_SECRET_KEY:
#                             the console's key on that bucket: write and read
# ORCH_VAULT_REQUEST_TOKEN:    a second random value, for the page that writes the vault. It
#                              can create `ORCH_CREDENTIAL_*` and read nothing at all; leave
#                              it empty and that page is simply not started (#229)
```

**The MCP registry** comes with the stack, whatever profile you start: Verdaccio with its bucket,
the `mcp-publisher` that is the only thing allowed to put a package in it, and the one account the
publisher publishes with. It needs `ORCH_REGISTRY_TOKEN`; without it the stack still starts, but
nothing can be published and the publisher says so on every request. Check it with
`docker compose ps registry mcp-publisher`, and read what it did with
`docker compose logs mcp-publisher`.

The page that writes the vault is published on `127.0.0.1:8099` (`ORCH_VAULT_REQUEST_PORT`).
When a run needs a password it cannot get any other way, it writes a request, shows you a link
on the console, and waits; you fill the form, the value goes into the vault and never through
the assistant, and the run carries on.

The two pairs are not decoration: the store starts from an identities file that
`store-identities` writes from these values before the store itself starts, so the
orchestrator can publish and the console can only read. With one pair for both, a page served
to a browser would be served by the process that could also replace it.

The attachments bucket works the same way, in the other direction: a file you share in a chat
is written there by the console, with a credential that reaches that bucket and no page, and
the run's lead reads it back with a credential that can only read. `ORCH_S3_ATTACHMENTS_BUCKET`
names the bucket and defaults to `attachments`; pointing it at `pages` is refused at start-up,
because one bucket for both would give the console a way to overwrite a page.

Nothing else changes on Windows: every value is read from `.env`, not exported by a shell.


```sh
make docker-build
make docker-demo          # the demo, in the container
make docker-check         # build + prove the isolation from inside
make docker-llm           # the demo against the model in .env (LM Studio)

# the make targets export ORCH_UID/ORCH_GID so the container can write to the volumes,
# and ORCH_HOST_INPUTS so the trigger can mount your read-only inputs into the container
# it starts; with plain docker compose, do the same:
ORCH_UID=$(id -u) ORCH_GID=$(id -g) ORCH_HOST_INPUTS=$PWD/data \
  docker compose --profile demo run --rm orchestra demo
# (on Windows they are skipped: Docker Desktop mounts ignore Unix ownership)
```

### What a run is

A run is three kinds of container, and each one gets only the files it needs:

| Container | Started by | Mounts | Gone when |
| --- | --- | --- | --- |
| supervisor (`orchestra`) | you | the run tree (to create and hand over the lead's directories), the queue | the run ends |
| lead | the supervisor, through the trigger | its own run directory, chat history, skills, memory, `state/catalog.sqlite`, the queue, the read-only inputs | the run ends |
| one per unit | the trigger, at the lead's request | its own unit directory | the unit ends |

The list is in `src/orchestra/roles.py` and nowhere else; the launcher builds the container
from it, and `python -m orchestra roles` prints it. The supervisor is the one role that sees
the whole workspace, and for ownership rather than work: it creates the directories the lead
will mount and hands them to the uid that writes them, because a bind source Docker creates
instead is a root-owned empty directory the lead cannot use. `runs/<run-id>/supervisor.json` records
the containers a run actually used, and the report has the same table at the bottom.

Commands that are not runs - `catalog`, `skills`, `vault`, `schedule`, `export`, `report`,
`mcp`, `isolation-check`, `netcheck` - run in the operator container, which is the one with
the whole workspace mounted:

```sh
docker compose --profile demo run --rm orchestra-cli catalog
```

Local checks, no Docker:

```sh
python3 --version                            # 3.10+
make test                                    # the full suite, offline
make lint                                    # ruff
make typecheck                               # mypy
```

A **run** needs containers. There is no in-process mode: a unit runs in its own container or the
run fails and says which variable is missing (`ORCH_QUEUE_DIR` with the trigger, or
`ORCH_LAUNCHER_SOCKET`). That is the point of the stack - the isolation a person sees in
`docker ps` is the isolation the run has - so `make demo` starts the demo in containers.

Then read the run's report: `make docker-fetch RUN=<run-id>` copies it to `./out/<run-id>/`,
and the console at http://127.0.0.1:8080 shows the same run in a browser.

## Isolation

The claim is enforced at run time, and proved by a command rather than a paragraph:

| Layer | Setting | Stops |
| --- | --- | --- |
| Root filesystem | `read_only: true` | Writing anywhere in the image |
| Writable | only the `workspace` volume | Results landing outside the run directory |
| Inputs | `./data:/data:ro` | An agent editing the corpus it audits |
| Network | `network_mode: none` | Exfiltration, downloads, callbacks |
| Capabilities | `cap_drop: ALL`, `no-new-privileges` | Privilege escalation |
| Identity and limits | non-root (uid 10001, or yours on the bind mount), `pids_limit`, `mem_limit`, `cpus` | Fork bombs, memory or CPU exhaustion |

The default service has no network at all. The optional `llm` profile opens exactly
one route, to a model server on your machine, and nothing else - see
[Using your own model](#using-your-own-model-lm-studio).

### The one profile that weakens the guarantee

The `web` profile gives the stack a browser, and a browser needs the internet. Said
plainly: **with the `web` profile the headline guarantee is no longer "no network".
It becomes "no network, except the hosts you declare".**

What stays true, and how:

| Container | Network | What it can reach |
| --- | --- | --- |
| `orchestra` (default) | `network_mode: none` | nothing, unchanged |
| `orchestra-web` | `weblan`, `internal: true` | the browser and the proxy, on that network only |
| `browser` | `weblan`, `internal: true` | the proxy, and nothing else: no route off the host |
| `webproxy` | `weblan` + `webnet` | the internet, per host, from `ORCH_WEB_ALLOWED_HOSTS` |

The browser has no route out except the proxy container, because the only network it
joins is `internal: true`. The proxy is the only container on `webnet`, the only one
with a route to the internet, and it refuses every host that is not in the list
before it opens a connection. An empty `ORCH_WEB_ALLOWED_HOSTS` refuses everything,
so a forgotten setting closes the door instead of opening it. The default profile
keeps the zero-egress assertion, and `docker/check-isolation.sh` still proves it.

```sh
ORCH_WEB_ALLOWED_HOSTS=example.com,docs.example.com \
  docker compose --profile web run --rm orchestra-web run
```

Every navigation and refusal is recorded as a `web_step` row: host, port, method,
allowed, reason.

#### The same door for the agents

A unit used to have no web tool and no route, so a run that needed a source could not
get one. `web.fetch` gives it one, and the route is the proxy:

- the lead and the units join `weblan` - the proxy's network - and never `webnet`;
- `ORCH_WEB_PROXY` and `ORCH_WEB_ALLOWED_HOSTS` reach their containers, so the tool
  asks the same allowlist the proxy will, before it dials, and a refusal comes back as
  an observation the unit can act on instead of a failed run;
- every method is sent, which makes the allowlist the boundary for writes as well;
- the model host is excluded from the proxy (`NO_PROXY`), so a model call never
  depends on the allowlist;
- a contract may narrow the list with `payload.web_hosts`, and can never widen it;
- the default stack wires the route: `orchestra chat --start` starts the proxy and points
  the lead at it, so `ORCH_WEB_ALLOWED_HOSTS` is the only setting a person fills. An empty
  allowlist is a closed door, not a broken one (#210).

```sh
# The allowlist is the only thing to set: the proxy comes up with the stack.
ORCH_WEB_ALLOWED_HOSTS=arxiv.org,.arxiv.org,github.com,.github.com \
  orchestra chat --start
```

#### A browser for the workers (Playwright MCP)

`web.fetch` reads a page. A browser does more: it clicks, fills a field, and reads what is
on screen. The Playwright MCP server gives a worker that, and it is the only MCP server
allowed a network - the proxy's, never the one with a route out.

```sh
docker build --target mcp-playwright -t orchestra-mcp-playwright:local .
# Approve it once, from the console's MCP page or with `orchestra mcp install --name playwright`.
# Either way the request is signed where the person answered, and `mcp-publisher` is what records
# the server: the command holds no credential that can publish on its own.
```

Then a contract grants it as a tool:

```yaml
allowed_tools: ["inputs.read", "mcp:playwright", "workspace.write"]
```

The server runs in its own container, on `weblan`, with the proxy's address in its
environment, so every page it opens passes the same allowlist as `web.fetch`. A manifest
may ask for `network: web` and nothing else; `mcp.py` refuses any other value.

Inside that container, `sandbox.py` refuses absolute paths, `..`, NUL bytes, symlink
escapes and writes over `ORCH_WRITE_QUOTA_MB`, and a worker can only call the tools
its contract granted. Details, including what is deliberately out of scope:
[docs/security-model.md](docs/security-model.md).

## Using your own model (LM Studio)

The demo runs offline against a deterministic mock. To run the same stack against a
model served by LM Studio on your machine:

```sh
cp .env.example .env     # set ORCH_MODEL_LEAD to the model id LM Studio shows
make docker-llm          # docker compose --profile llm run --rm orchestra-llm run
docker compose --profile llm run --rm orchestra-llm-cli netcheck     # what the container can actually reach
```

The model connection is entirely environment variables - endpoint, model id,
optional key, sampling, timeout, and the host allowlist:

| Variable | Example | Meaning |
| --- | --- | --- |
| `ORCH_PROVIDER` | `lmstudio` | `mock`, `lmstudio` or `openai` |
| `ORCH_BASE_URL` | `http://host.docker.internal:1234/v1` | OpenAI-compatible endpoint |
| `ORCH_MODEL_LEAD` / `ORCH_MODEL_WORKER` | `qwen/qwen4-35b-a3b` | Model id, not a file name |
| `ORCH_API_KEY` | empty | Not needed for LM Studio |
| `ORCH_LLM_TEMPERATURE` / `ORCH_LLM_MAX_TOKENS` | `0` / `32768` | Sampling, and the reply cap |
| `ORCH_HTTP_TIMEOUT_S` | `600` | Per-call timeout |
| `ORCH_ALLOWED_HOSTS` | `host.docker.internal` | The only host the client may call |
| `ORCH_REASONING_LEAD` / `_WORKER` / `_VERIFIER` / `_SKILL` | `high` / `medium` / `high` / `low` | Per-role `reasoning_effort` (`none`, `minimal`, `low`, `medium`, `high`, `xhigh` or empty), sent only when the server supports it |

What changes, said plainly: `orchestra-llm` is not `network_mode: none`. It joins
the internal memory, vault and storage networks and an internal model network, on which
`host.docker.internal` is a small relay container that forwards to the one host and
port in `ORCH_BASE_URL` - that is how it reaches your model server, Docker Desktop
included.
The relay itself does have general egress: only its code keeps it to the model server,
by reading the destination from `ORCH_BASE_URL` once at start-up. That is a property of
the relay, not of the network. What `orchestra-llm` can reach beyond the relay depends
on your Docker version and firewall, not on a promise in this file - which is exactly why `orchestra netcheck` exists: it probes
the model endpoint (expected reachable) and three external endpoints (expected
refused), and exits non-zero if the answer contradicts the design. The CI job `llm profile` runs that check against a stub upstream behind the relay, so
the path is proven on Linux Docker Engine too, not only by hand. The filesystem
isolation is identical in both services; the default service has no model relay.

Local models also answer in prose around their JSON. The plan, classification and
verdict parsers extract the first JSON document tolerantly, and a malformed answer
fails the unit instead of being guessed.

## Verification, in two halves

The verifier does not just "review". It first recomputes the truth:

- **deterministic**: re-scan the source, compare rule id and line sets, check that
  every `evidence` string is the exact source line, check the schema and the
  severities;
- **review**: for each acceptance criterion, pass or fail with evidence, then
  defects by severity, then ACCEPT or REVISE.

A deliverable is accepted only if both halves agree. The verifier cannot rewrite the
deliverable, and it never sees the worker's reasoning - which is exactly why it
finds what the author missed.

## Configuration

Everything is an environment variable; there is no config file to drift. The ones
that matter: `ORCH_PROVIDER` (`mock` or `openai`), `ORCH_MAX_WORKERS`,
`ORCH_MAX_ATTEMPTS`, `ORCH_TOKEN_BUDGET`, `ORCH_WALLCLOCK_BUDGET_S`,
`ORCH_WRITE_QUOTA_MB`, `ORCH_DEMO_INJECT_FAULT`. Full table:
[docs/operations.md](docs/operations.md).

## Tests and CI

`make test` runs the full suite: contract validation, path jail (including a symlink
escape), registry dependencies and retries, budgets, every audit rule, the skill
gate (including a deliberately regressed skill that must be rejected), and an
end-to-end run in real subprocesses that asserts the injected fault is caught, the
retry is bounded, the merged totals are right and the skill passes its gate. The
catalog tests prove the log refuses UPDATE and DELETE, that a rewritten row breaks
the chain, that projections rebuild from the log, and that a second session reuses
the registered skill; the console tests cover every page, HTML escaping, the JSON API
and the static export.

CI is not one job. `tests (python 3.11)` and `tests (python 3.12)` run ruff, mypy, the
full suite and the coverage number, and check that no fixture secret reached the workspace.
Then one job per service, each against the real thing rather than a stub: `llm profile` (the
orchestrator reaches a model through the relay and nothing else), `web profile` (a page on an
allowlisted host loads and is captured, a host outside it is refused and recorded, the browser
has no route out but the proxy), `memory (neo4j)`, `vault (openbao)`, `registry (verdaccio)`,
`pages (seaweedfs)`, `shared (seaweedfs)`, and `container isolation`, which checks the isolation
claims from inside the container. `windows transport` runs the console link where there is no
Unix socket and no peer credentials.

`security.yml` answers the other question - is the repository itself clean: `dependencies
(pip-audit)`, `static analysis (bandit)`, `secret scan (gitleaks)`, and the coverage number on
every pull request. `codeql.yml` runs the `security-and-quality` pack on every push to `main`, on
every pull request, and weekly. [docs/operations.md](docs/operations.md) says what a maintainer
does when one of them fires.

## What this demo does not claim

- **The mock provider is not a model.** It produces deterministic answers so the
  stack can be run and tested with no network and no key. It exercises the protocol,
  not model quality. Point `ORCH_PROVIDER=lmstudio` (or `openai`) at a real endpoint
  to see the prompts do real work - quality, and the failure rate of the JSON,
  become the model's problem then, not the demo's.
- **The task is small on purpose.** Six modules, seven units. The timings in the
  report are auditability, not a scaling claim: at this size process startup
  dominates.
- **The rules are simple on purpose.** They are a pretext for a task with a
  checkable answer. The value demonstrated is the protocol around the work, not the
  audit.
- **Docker's isolation is Docker's.** If the runtime is compromised, everything above
  it is too.

## Where the design comes from

The rules above follow the published evidence on multi-agent systems, not taste:

- Anthropic, *How we built our multi-agent research system* (June 2025): orchestrator
  plus workers, heavy results passed as files, explicit boundaries per sub-agent,
  roughly 15x the tokens of a chat.
- Anthropic, *Evidence from scaling agents at Anthropic* (December 2026): team
  scaling factor below 1, and a fixed start-up cost that more agents do not remove.
- *Why do multi-agent LLM systems fail?* (MAST, NeurIPS 2025): 14 failure modes, and
  the two cheapest interventions - clearer roles, and a final-objective check.
- arXiv 2612.28759 (December 2026) and Cognition's *Don't build multi-agents*: the
  counterpoint that keeps this honest.
- Voyager, Agent Workflow Memory, AFlow, MUSE, GRASP, Skill∞: skills as executable,
  validated procedures rather than prose, with an acceptance gate and a regression
  budget.

## The one privileged piece

Agents and code run in throwaway sibling containers, so one process must talk to the
Docker daemon - and a process with that socket can own the host. It is the `trigger`
service: its own container, no network, read-only root, no capabilities, no API at
all - it polls a directory of validated JSON requests, builds each container itself,
and is the only thing that mounts the socket. The orchestrator has no socket and no
network route to it, and agent containers see neither.

The risk is reduced, not removed: run this on a VM or a machine you are willing to
lose. The arrangement, the residual risk and the alternatives (socket proxy, rootless
Docker, sysbox/gVisor) are in [docs/security-model.md](docs/security-model.md).

### Running with agent code in sibling containers

`make docker-demo` and `make docker-llm` run the orchestrator as a one-off container:
agent code runs inside it, under the uid barrier and the sandbox, but not in a
throwaway sibling. The `queue`, `schedule` and `fired` volumes are mounted there and
nothing drains them, because neither the `trigger` nor the `scheduler` is started.

The sibling-container mode is three commands, and the Makefile wraps them:

```sh
make docker-demo        # demo, agent code in throwaway sibling containers
make docker-llm    # same, with the llm profile and a real model
docker compose --profile llm down   # stop the trigger and the scheduler
```

What the mode buys: each unit runs in its own container with one mount, no
capabilities, a read-only root and a timeout, so a unit cannot see the store, the
vault or another unit's files. What it costs: the `trigger` container holds the
Docker socket, and a process with that socket can own the host - the risk
[docs/security-model.md](docs/security-model.md) describes and nothing here removes.

Two things worth knowing: the workspace is a named volume, so a trigger in a container
refuses the lead when no volume is named (`ORCH_WORKSPACE_VOLUME`) and `ORCH_HOST_INPUTS`
must be the host path of `data`, because the daemon resolves that bind source on the host;
and the `llm` + sibling combination is not exercised in CI - the `container isolation` job
proves the mock stack, not the model one.

## Contributing

Every change goes through the same loop: an issue carrying the specification and its
acceptance criteria, a branch, a pull request, a green CI, a review, and a merge
commit. History is never rewritten and the gates are not advisory. The details, the
gate table and what the gates do not prove are in [CONTRIBUTING.md](CONTRIBUTING.md).

## License

MIT - see [LICENSE](LICENSE).
