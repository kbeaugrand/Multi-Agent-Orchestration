# Security model

The request was blunt: the system must be totally isolated and run in Docker with a
restricted filesystem only. This document says exactly what that means here, what is
enforced where, and what is deliberately out of scope.

## The one exception, stated up front

Everything below describes the default profile, which reaches one thing and nothing
else: the `memory` network, whose only other member is the Neo4j database that holds
long-term memory. No gateway, no route out, no DNS, one reachable peer - the table
further down says so in the same words as the rest. The
optional `web` profile gives the stack a browser, and a browser without the internet
is a screenshot of an error page. So that profile weakens the headline guarantee on
purpose, and only for one container:

| Container | Network | Reaches |
| --- | --- | --- |
| `orchestra` (default) | `memory` + `secrets` + `storage` (`internal: true`) | the Neo4j database, the vault and the page store, and nothing else |
| the lead container of a run | `memory` + `secrets` + `storage` | the same three, one container, started by the supervisor and gone when the run ends |
| `neo4j` | `memory` (`internal: true`) | nothing - no route out, and no host port is bound to it |
| `orchestra-web` | `weblan` (`internal: true`) | the browser and the proxy |
| `browser` | `weblan` (`internal: true`) | the proxy only - no route off the host |
| `webproxy` | `weblan` + `webnet` (normal bridge) | the internet, host by host |

Three things make that defensible rather than decorative:

1. the browser's only network is `internal: true`, so its one reachable host is the
   proxy container. It cannot resolve or dial anything else, proxy or not;
2. the proxy decides per host from `ORCH_WEB_ALLOWED_HOSTS` before opening any
   connection, and an empty list refuses everything (fails closed);
3. the orchestrator's client refuses a sidecar that does not report itself behind
   that proxy, so a browser started without it cannot be used at all.

What this does not buy: the proxy sees plain HTTP in full and TLS only as a
`CONNECT` tunnel, so the allowlist is per host, not per path. And if someone runs the
browser container with `--network bridge` by hand, the guarantee is gone - the
enforcement lives in `compose.yaml`, and the isolation check only proves the default
profile.

**The same door for the agents (#200).** A unit used to have no web tool and no route.
`web.fetch` gives it one, and the lead and the units join `weblan` - the proxy's network -
never `webnet`. Two consequences are worth stating rather than discovering:

- **The allowlist is the boundary for writes too.** Every method is sent, as the owner
  asked: GET, HEAD, POST, PUT, PATCH, DELETE, OPTIONS. A host on `ORCH_WEB_ALLOWED_HOSTS`
  can therefore be written to, so the list must only hold hosts where that is acceptable,
  and the method is recorded with every decision. What stands between a unit and a `DELETE`
  on an allowlisted host is the contract's `allowed_tools` plus that list - not a
  read-only guarantee.
- **A browser server runs with `--no-sandbox`.** The Playwright MCP server needs Chromium,
  and a container has no user namespaces to give it, so the manifest's arguments disable
  the browser's own sandbox. That is the standard way to run Chromium in a container, and
  it is still a sandbox that has been switched off: what protects the host is the
  container around it, the proxy in front of it and the allowlist, not Chromium.

## Six layers, all enforced at run time

| Layer | Enforced by | What it stops |
| --- | --- | --- |
| Read-only root filesystem | `read_only: true` in `compose.yaml` | Writing anywhere in the image: no dropped payload, no modified code |
| One writable volume | the `workspace` named volume (#184), and only the trigger mounts its root | Results cannot land outside the run directory, and no other container can write another run, the profile files or the catalog (#186) |
| Read-only inputs | `./data:/data:ro` | An agent editing the corpus it is auditing |
| No network | `network_mode: none` | Exfiltration, downloads, callbacks, DNS |
| No capabilities | `cap_drop: [ALL]` + `no-new-privileges:true` | Privilege escalation, mounts, raw sockets |
| Non-root, capped | `user: 10001:10001`, `pids_limit`, `mem_limit`, `cpus` | Fork bombs, memory exhaustion, CPU theft |

`docker/check-isolation.sh` runs the assertions from inside the container instead of
trusting the file:

```sh
docker/check-isolation.sh
```

It fails if the root filesystem is writable, if an outbound connection succeeds, if
the uid is 0, or if any of the sandbox checks below stops holding.

## What stays on local disk, and why

Most of what a run produces can live in the object store (see the shared area in
[#116](https://github.com/kbeaugrand/Multi-Agent-Orchestration/issues/116)). Five things
cannot, and each for a reason of its own rather than by omission:

| Stays local | Why |
| --- | --- |
| the console socket, `runs/<run-id>/console.sock` | a Unix socket cannot live in an object store: it is a kernel endpoint, not bytes |
| the catalog and the registry (SQLite) | WAL needs a real filesystem with shared memory next to the database file |
| the vault's storage | it is the vault's own volume, and secrets must not sit in the artefact store |
| the entrypoint scripts and prompts baked into the image | they are code, not data, and a run must not be able to change them |
| the sandbox's `tmpfs` scratch | it must die with the container, and it must be fast |

That list is the boundary of the claim above: what the store holds is artefacts, and the five
rows are everything a run still needs from a real filesystem.

## The in-process sandbox

Docker restricts the filesystem; `sandbox.py` restricts the paths. Every path an
agent handles goes through it, and it refuses:

- absolute paths (`/etc/passwd`);
- traversal (`../`, `a/../../b`);
- NUL bytes and paths longer than 240 characters;
- symlink escapes: the path is resolved and must stay under its root, so a symlink
  pointing at `/etc` cannot be walked through;
- writes that exceed `ORCH_WRITE_QUOTA_MB` for the run;
- reads above 1 MB per file, so a unit cannot pull a huge input into its context.

Writes are atomic: the payload goes to `<name>.tmp` and is renamed, so a reader
never sees a half-written artifact.

## What a worker cannot do

A worker gets one contract and a toolbox built from it. Calling a tool the contract
did not grant raises `ToolDenied` before the tool runs; naming a tool that does not
exist in the closed list is rejected at contract validation, before the process
starts. There is no shell tool in the list at all.

## The console link, and what replaces the peer check on Windows

The person's console is a Unix socket in the run directory, mode 0600, and the server
compares the peer's uid with its own (`SO_PEERCRED` on Linux, `getpeereid` on macOS).
Windows has neither: no peer credentials, and a Unix socket inside a Docker bind mount
is not reliable. So the console falls back to a second transport there:

- a loopback TCP port, bound to `127.0.0.1` with an ephemeral number;
- a 32-byte random token in `console.token`, next to the socket path, mode 0600;
- the client must present the token in its first line, or the server refuses it.

Said without softening: **a token in a user-only file is weaker than a kernel-verified
peer uid.** Any process running as the user can read the file; the peer check cannot be
spoofed at all. The transport is chosen by the platform (`unix` where Unix sockets
exist, `tcp` otherwise) and can be forced with `transport=` for tests. Both paths are
exercised on Linux in `tests/test_console_transport.py`, and a `windows transport` CI
job runs them on Windows, so the fallback is proven where it is used rather than
assumed.

## Serving the console, and the one published port

`make docker-up` starts a `console` service that serves the `workspace` volume read-only on
`http://127.0.0.1:8080`. It is the only container in this repository that publishes a
port, and this page used to claim there were none - so here is exactly what changed.

Kept: no Docker socket, no agent network, a read-only root, `cap_drop: ALL`, and a
server that opens the catalog read-only and never appends to it.

**What it can write, since #243.** Two routes, and each answers a question a person asked
from the page: `POST /runs/new` writes a task file, and `POST /chat/<id>` writes a turn.
Both carry a CSRF token issued at server start and embedded in the form, and both check the
`Origin` header against the `Host` the request arrived on, so a page on another origin
cannot post to the loopback port even if it guesses the token. A refusal writes nothing.

**What it still cannot do.** It cannot name a container: the form carries the task and
nothing else, and the written file holds `task`, `source` and `created_at` - no image, no
argv, no role, no environment. It cannot start one either: the task file is the queue's
inbox, and the trigger is the only thing that turns a task into a container. It cannot
write the catalog. It holds no vault credential: it shows the link a run asked for, and
the one page that writes the vault is the vault's own.

**Why the mount is read-write.** The catalog is a WAL database and needs a shared-memory
file next to it; and the two routes above write a task and a turn. The narrowness is in the
process, not in the mount: `orchestra.web` imports neither `subprocess`, nor `docker`, nor
`orchestra.queue`, nor `orchestra.vault`, and `tests/test_console_limits.py` asserts that,
the three-field task file, the two write routes, and that a page and a POST leave the
catalog byte-identical.

Not kept: the workspace mount is read-write. The catalog is a WAL database, so SQLite
needs a shared-memory file next to it, and a read-only mount answers "unable to open
database file" - the first version of this service failed exactly that way in CI. The
write access exists for that file; the process opens the catalog read-only. Saying
"read-only mount" would have been a nicer sentence and a false one.

Changed: the port binding is `127.0.0.1:8080`, so only the machine can reach it, and
`ORCH_CONSOLE_PORT` moves it. What is **not** a guarantee: a published port needs an
ordinary bridge network, so this container does have a route off the host in
principle. Nothing in it needs one, and nothing stops it from using one except that
its process is a static file server. Anyone who wants the old posture - no published
port at all - should keep using the console service or `orchestra-cli export`, which
write the same pages without a port.

One capability is granted for a specific reason: `DAC_OVERRIDE`, because the catalog
is written `0600` by the orchestrator, which runs as root, and on a bind mount its
owner is whatever the host says. The console needs to read it and never writes it.

## The web, and why the proxy is not behind a profile

The proxy is in the default stack. It used to carry `profiles: ["web"]`, which meant a
plain `docker compose up` - and `orchestra chat --start`, the one command a person types -
started everything except the one container that gives the web a route. `web.fetch` then
refused with "no proxy is configured", which is a feature that does not work dressed as a
security setting (#210).

What the default now exposes, stated plainly:

- `webproxy` runs, joins `weblan` (internal) and `webnet` (the only network with a route
  out), and refuses every host outside `ORCH_WEB_ALLOWED_HOSTS` before it dials;
- the lead container joins `weblan` and is told `ORCH_WEB_PROXY=webproxy:3128`, so the
  web it reaches is the proxy and nothing else;
- the model host is excluded from the proxy, so a model call never depends on the list;
- with `ORCH_WEB_ALLOWED_HOSTS` empty, everything is refused: the door still fails closed.

The egress claim does not change: the only container with a route to the internet is the
proxy, and the only thing that decides what it may reach is the allowlist.

## Protocols besides the web

The proxy tunnels the web, as before, and nothing else unless `ORCH_NET_PROTOCOLS` names a
declared protocol (`imap`, `smtp`) **and** the allowlist holds a `scheme://host:port` entry for
it. The clients in `netclients.py` reach their server only through that tunnel, require TLS, and
can only perform the operations their declaration lists. No unit can call them yet (#236).

`webfetch` asks `Protocols.decide` too, so a unit's HTTP door and the proxy's tunnel take their
decision from the same function and the same allowlist: an entry written for a mailbox does not
open the web, and an entry written for the web does not open a mailbox.

A unit reaches a mailbox only through a grant in its contract: the protocol, the host, the port,
the operations and - for a sender - the recipients. The tool name decides the operation, so a
unit cannot ask for `store` by passing a different argument, and it cannot choose a host the
grant did not name. Every attempt is written to the run's trace with the six columns the web
steps use, so a mailbox connection sits next to a page fetch without a second table.

A client's login comes from the vault, by the credential request id the person answered on the
page that writes it (#229). The declaration says which fields a protocol needs, the client reads
them at the moment of the login and keeps them for that login only: never on the object, never in
a record, a reason, a log or a prompt. A missing field is a refusal that names it and costs no
connection, because the credential is read before anything is dialled. A vault that cannot be read
gives the error's type, not its text - the text is the vault's, and it may quote what it holds.

The proxy sees a host and a port, not the bytes: once a tunnel is open it does not know which
protocol runs inside it. The closed list of operations is enforced by the client. Note also that
a bare `host` entry with no port has always let the proxy tunnel to any port of that host; write
`host:443` to keep a web entry to the web.

## Opening exactly one route

The default service reaches the memory database and nothing else. Running against a
model on the host requires one more route out, so the `llm` profile adds one and keeps
everything else:

| Kept | Changed |
| --- | --- |
| Read-only root filesystem | `memory` is joined by a second internal bridge, `model` |
| One writable volume | That network is declared `internal: true`: no route off the host |
| Read-only inputs | `host.docker.internal` resolves to the `modelrelay` container on that network |
| No capabilities beyond SETUID/SETGID, limits | The client refuses any host outside `ORCH_ALLOWED_HOSTS` |

The relay is the only member of the internal network with a way out (a second,
ordinary bridge, `modelegress`). It relays bytes to the one host and port named in
`ORCH_BASE_URL`; the destination is fixed when it starts, so nothing the
orchestrator sends can point it elsewhere. It runs non-root, read-only, with no
capabilities. This is also what makes the profile work on Docker Desktop, where
`host-gateway` is an address off the internal network and so has no route from it.

Said without softening it: **the relay has general egress.** What keeps it to the
model server is its code - the destination is read once from `ORCH_BASE_URL` and the
relay dials nothing else - not a network rule. If `ORCH_BASE_URL` named a public host,
the relay would reach it. Anyone who wants a network-level guarantee has to add an
egress rule on `modelegress`, or point `ORCH_BASE_URL` at a host they control.

What that honestly means: the container can reach your model server, and it is not
supposed to reach anything else. Whether it can is a property of your Docker version
and firewall, so the claim is tested instead of asserted:

```sh
docker compose --profile llm run --rm orchestra-llm-cli netcheck
```

It probes the model endpoint (must be reachable) and three external endpoints (must
be refused) and exits non-zero if the answer contradicts this page. If your setup
lets an external endpoint through, the output says so and you can decide: restrict
the host firewall, or accept that the model route also carries general egress.

The same check runs in CI, so the profile is proven on Linux Docker Engine and not
only on the machine where it was first made to work: the `llm profile` job starts the
relay with a stub upstream behind it (`compose.llm-ci.yaml`, a file the runtime never
loads), runs `netcheck` inside `orchestra-llm`, sends a real request through the relay
to the stub, and asserts that the orchestrator cannot reach the stub directly. The
stub exists because a real provider would make the build depend on someone else's
uptime and on a credential.

The sandbox (`sandbox.py`) is unchanged in both services, and so is everything a
worker is allowed to do.

## Threat model

In scope:

- an agent that goes off-scope, duplicates work or invents findings;
- an agent that tries to write outside its run directory;
- an agent that hangs, crashes or floods the disk;
- a run that would cost more than its budget;
- a prompt or an input that asks the system to do something else.

Out of scope, and stated plainly:

- **Model-level prompt injection inside the audited corpus.** The demo's inputs are
  Python source, and the deterministic scanner parses them as data. A real corpus of
  prose would need an explicit input-sanitisation policy; this repo does not claim
  one.
- **A hostile model endpoint.** With `lmstudio` or `openai` the model is a trust
  boundary: its answers are parsed, validated against the contract, and verified
  deterministically, but a compromised endpoint still sees your prompts.
- **Kernel or container-runtime escapes.** The isolation here is Docker's. If the
  runtime is compromised, so is everything above it.
- **Multi-tenant isolation.** One run, one workspace. Two runs on the same volume
  share it by design.
- **A root orchestrator.** The orchestrator runs as root, holding only `CAP_SETUID`,
  `CAP_SETGID` and `CAP_DAC_OVERRIDE`, because dropping agent-run code to another uid
  requires it, and because root without `DAC_OVERRIDE` cannot write into a workspace
  owned by another user. The
  guarantee that buys is the one that matters: a script an agent wrote cannot write,
  replace or delete `state/catalog.sqlite` or `registry.sqlite`. The guarantee it costs is
  "nothing runs as root": that is no longer true, and the isolation gate asserts the
  capability set instead of the uid. A root process inside the container can still
  destroy everything.
- **uid separation on Docker Desktop for macOS.** The bind mount's ownership is
  virtualised there, so the uid barrier may not hold. The attack test in
  `isolation-check --container` is what tells you, on your machine, which case you
  are in.
- **Secrets.** The demo needs none. If you switch to a real provider, `ORCH_API_KEY`
  is passed to child processes only when the provider needs it, and it is never
  written to an artifact or a log.

## The trigger holds the Docker socket

Agent code, and later MCP servers, run in throwaway sibling containers. Something has
to talk to the Docker daemon, and that something holds the host: a process with the
socket can start a privileged container, mount `/`, and own the machine. There is no
clever way around this - it is the shape of the Docker API. Kevin's constraint fixed
the rest of the shape: the whole stack must start with `docker compose`, the
orchestrator must be its own container, and it must not be reachable from the
containers that run agent code.

How it is arranged:

- **`trigger`** - its own container, `network_mode: none`, read-only root,
  `cap_drop: ALL`, `no-new-privileges`, pids and memory caps. It is the only process
  that mounts `/var/run/docker.sock`. It has no API: it polls a directory.
- **The queue** - a shared volume with `requests/` and `results/`. The orchestrator
  writes one JSON file per request (atomically, via rename); the trigger validates
  every field against the schema, builds the container itself, and writes the answer.
  A request is data that must match a schema, never a command.
- **A credential in the queue** - never inside the request file: each value is written
  to its own file under `secrets/`, mode `0600`, and the request carries the path. The
  trigger reads it, hands it to the container as one `--env NAME`, and deletes the file
  when the container is gone. The directory itself is `01733`: more than one uid writes
  to that volume, so write-and-execute without read lets another uid create its own file
  while listing nothing, and the sticky bit keeps it from removing a file it does not
  own. A file that grants group or other access is refused by the launcher before any
  container is created.
- **`orchestra`, the supervisor** - what a person starts. It creates the run, writes the
  control file the lead reads, creates and hands over the directories the lead will mount,
  asks the trigger for the lead container, waits, records the exit code and exits with it.
  It mounts the workspace and the queue volume, and the workspace is there for ownership
  rather than work: it plans nothing and runs no agent code. It cannot reach the trigger
  over any network because there is no network between them: the only channel is the queue
  directory.
- **The lead container** - the orchestrator itself, started by the supervisor through the
  trigger, gone when the run ends. It mounts its own run directory, the chat history,
  the skills, the memory directory, the MCP manifests, `state/catalog.sqlite`, the queue and
  the read-only inputs, and joins the three internal networks above. It holds no socket.
- **Unit containers** - created by the trigger on the lead's request, with one bind
  mount (their unit directory), no socket, no queue, no store, no network unless the
  request declares the store network. Nothing in them points at the lead, so "the
  orchestrator is not reachable from an agent" is a topology fact, not a policy.
- **The store and the history** - `state/catalog.sqlite` and `registry.sqlite` live in the
  workspace: the catalog is one file mounted into the lead, the registry is inside the
  run directory. No unit container ever sees either.
- **One place decides all of it** - the mounts and networks of every role are in
  `src/orchestra/roles.py`, the launcher builds the container from that table, and a
  test asserts it. `python -m orchestra roles` prints the same table, so what a
  container gets can be read without starting one.

What this reduces, and what it does not:

- **Reduced:** the socket is out of the orchestrator and out of every agent container;
  the trigger's surface is a directory of files rather than an API; every field is
  validated; the container is built from an allowlist, so `--privileged`, a host
  network, a device or an arbitrary mount cannot be requested at all.
- **Not removed:** the trigger can still create a container, and that is a host-level
  power. A bug in its validation is a host compromise. The queue is a write surface -
  anything that can write to `requests/` can ask for work, so the volume must not be
  mounted anywhere that runs agent code (it is not), and the trigger must keep
  validating rather than trusting.
- **Alternatives not implemented:** a socket proxy (narrower API, same trust
  boundary), rootless Docker (no root daemon, weaker isolation guarantees), or a
  runtime like sysbox/gVisor (a real boundary, a host dependency). Naming them is not
  the same as doing them. Run this on a VM or a machine you are willing to lose.

## One image per role

Every container used to run the same image and the same `orchestra` command, so the console
carried the agent runtime, the pages server carried the orchestrator, and the isolation
story rested on what each service was *configured* to do rather than on what it *could* do
(#165). Each role now has its own stage in `docker/Dockerfile`, built from one shared base,
and its own entry point under `src/orchestra/entrypoints/`.

| image | what it runs | what it therefore cannot do |
| --- | --- | --- |
| `orchestra-demo:local` | the agent runtime: the lead, the workers, the verifier, the memory review, the MCP client, the vault and store clients | nothing about the console or the proxy; it holds no socket |
| `orchestra-trigger:local` | the trigger, plus the Docker client | plan, remember or read a run: it has no agent code, no vault client and no memory |
| `orchestra-scheduler:local` | the schedule loop | plan a task, or start a container: no agent code, no socket |
| `orchestra-console:local` | the console: it shows runs, and starts or answers one | import `orchestra.agents`: the package is not in the image |
| `orchestra-relay:local` | the model relay | anything but forward one target: one module, standard library only |
| `orchestra-proxy:local` | the allowlist proxy | anything but apply its rules: one module, no store, no vault |
| `orchestra-identities:local` | writing the store's identities file | run anything else: it writes one document and exits |
| `orchestra-pages:local` | a static file server | run any code of this project: no `src/` at all |

The module list of each stage is the import closure of its entry point, and
`tests/test_images.py` recomputes that closure from the source: a module a stage forgets is
a test failure, not a container that dies on an import error in production. The same file
asserts that only the trigger stage downloads the Docker client, that the console stage
copies no agent module, and that the agent stage is the last one, so a plain
`docker build` still produces the image the trigger starts containers from.

Three services - `orchestra`, `orchestra-llm`, `orchestra-cli` - share the agent image on
purpose: they are the same role, and the trigger's allowlist names that image.

## The scheduler

A fourth container, with no socket and no network. It reads `schedule/` **read-only**
and writes `fired/` and the queue. "Only the orchestrator can create or change a
schedule" is therefore a mount fact: the scheduler's write fails with `EROFS`. The
details are in [scheduler.md](scheduler.md).

## The run supervisor, in the default stack

`run-supervisor` is what turns a task the console wrote into a run: it polls the task
inbox and calls `supervise()`, one task at a time. It used to carry
`profiles: ["demo"]`, so a plain `docker compose up` gave a console whose composer
wrote tasks nobody consumed - the page looked alive and nothing happened (#395). It is
now in the default stack, and that changes what a default deployment contains, so it is
stated here rather than only in `compose.yaml`.

What it holds, and what it therefore cannot do:

- **No Docker socket.** It never creates a container itself: a run reaches the trigger
  through the queue, and the trigger is still the only process holding the socket.
- **The workspace and the queue, and nothing else.** It mounts `runs/`, `state/` and
  `console/` (the same directories the supervisor always needed) plus the task inbox.
- **One task at a time, from the inbox only.** Its input is the JSON the console writes
  after a token and an `Origin` check, so "start a run" stays the console's one write,
  and a second person cannot start a run the page did not ask for.
- **The environment a run needs** (`vault`, `graph`, `store`, `proxy`), because it is the
  process that starts one. Without it a run would start and fail on its first unit, which
  reads exactly like "the run never started" - the failure this section exists to make
  impossible to reintroduce quietly.

`tests/test_compose_supervisor.py` asserts both facts: no profile, and the shared
environment.

## What a person says during a run

The console can hand the lead what a person says while the units are working (#385). That
text arrives from outside the run and is inserted into a prompt the lead reads as
instructions, so it is treated as data: flattened to one line, stripped of control
characters, bounded in length, and never presented as a block the lead could mistake for
its own instructions. A shared file contributes its name, its size, its type and its path
inside the run - never its contents, and never the bucket key.

## Switching to a real provider

`ORCH_PROVIDER=openai` or `lmstudio` removes the offline guarantee: the container
needs one route to the model. That is a deliberate trade-off and it must be made
explicitly - use the `llm` profile rather than deleting `network_mode: none` from the
default service, keep the read-only root filesystem, and expect every unit to cost
tokens. The mock provider exists so that the isolation claims above can be tested
with no network at all.

## Long-term memory: the database is a peer, not an opening

Long-term memory lives in Neo4j, so the orchestrator is no longer on `network_mode:
none`. The guarantee is narrower and exact:

- the `memory` network is `internal: true`: it has no gateway, so no container on it
  can reach the host, the LAN, or the internet, and DNS for anything outside it does
  not resolve;
- its members are `orchestra` (in either profile), `memory-curator`, `console` and `neo4j`; the worker,
  the browser, the proxy and the relay are not on it. The console joins it to read the
  graph for its memory page, and reads only:
- `neo4j` binds no host port, so it is reachable from the compose network and from
  nothing else - not from the host, not from another stack;
- the password comes from `ORCH_NEO4J_PASSWORD` in `.env`; compose refuses to start
  without it, and a test asserts that no literal password appears in `compose.yaml`. The
  orchestrator prefers the vault copy of that secret when one is there and falls back to this
  value, naming the failure on stderr - so the vault copy does not remove the `.env` copy, and
  the value is also in the database container's own environment by necessity.

The orchestrator can open sockets to its peers. Its other internal networks provide
access to the vault, storage and, in the `llm` profile, the model relay.

## Pages: a local store, and a page that cannot call out

A run can publish its result as one page, so a person has something to look at that is not
a file path. The page lives in a store of its own, SeaweedFS with its S3 gateway:

- the `storage` network is `internal: true`, and its members are `orchestra`, `console` and
  `seaweedfs`, plus `orchestra-llm` and `memory-curator` for semantic memory (below): no
  gateway, no route out, and the store binds no host port;
- a run publishes with a signed S3 request (AWS Signature V4 over `urllib`), so the project
  still installs no client library; two credential pairs come from `.env` -
  `ORCH_S3_ACCESS_KEY`/`ORCH_S3_SECRET_KEY` for the orchestrator, which publishes and creates
  the bucket, and `ORCH_S3_CONSOLE_ACCESS_KEY`/`ORCH_S3_CONSOLE_SECRET_KEY` for the console,
  which only reads - and compose refuses to start without all four. The store authorises from
  an identities file, `store-identities` writes it from those values before the store starts,
  and the same key in both slots is refused: the console serves pages to a browser, so the one
  thing it must not be able to do is replace one;
- a file a person shares in a chat goes to a **separate** bucket, `attachments`
  (`ORCH_S3_ATTACHMENTS_BUCKET`), with its own two pairs: the console's writes and reads it and
  carries no action on `pages`, the orchestrator's reads it and cannot write. Folding either
  into the page pair would undo the sentence above: the console would hold a write again, or
  the process that publishes pages would hold a bucket a person fills. One bucket for both is
  refused at start-up, and so is one key in two slots;
- the page is self-contained by construction: inline CSS, no `<script>`, no external `href`
  or `src`. It opens offline and has nowhere to call out to, which is also what makes it
  safe to hand to someone;
- a value the vault knows is refused before the page is rendered, and the refusal names the
  secret. A published page is **not** secret: it is a rendering of what the run already
  wrote into the workspace;
- the store is never exposed. The console fetches a page from it on demand and serves it on
  the loopback port, so the person opens one URL and the store stays reachable only from
  the compose network.

What this does not claim: anyone who can reach the console can read a published page, and
the page carries whatever the run put in its report. The isolation here is about where the
page can call and who can reach the store, not about redacting a report a person chose to
publish.

## Semantic memory: a third credential, a wider network

Semantic memory stores the vectors of graph nodes in the same store as the pages, through its
vector API (S3 Vectors, the same port). What that changes, and what it does not:

- `orchestra-llm` and `memory-curator` join the `storage` network, which `orchestra` and the
  console already shared with the store. It stays `internal: true`: its members can reach
  each other. `seaweedfs` is a non-required dependency: a store that is down
  leaves memory to Neo4j, with a warning;
- they reach it with a **third** identity, `memory`, whose only action is `s3vectors:*`. It
  grants access to all vector buckets on this server, but no `Admin`, `Read`, `Write`
  or `List` on the page bucket. The
  pair is `ORCH_S3_MEMORY_ACCESS_KEY`/`ORCH_S3_MEMORY_SECRET_KEY`; it is optional (without it
  there is no such identity and semantic memory stays off), half a pair is refused, and so is
  a key shared with another identity. The container holds none of the page credentials;
- the lead container that `orchestra-llm` starts is the one that recalls and writes memory.
  It joins `storage` through `ORCH_LEAD_NETWORKS` and receives the memory pair through the
  launcher's secret channel, never in argv or a request file. When `ORCH_SHARED_STORE` is
  on, the supervisor withholds the admin page pair but still hands over the memory pair,
  since it carries no page grant;
- the index stores node IDs, vectors, kind, scope when present, and a digest, not the
  document body. Treat vectors as sensitive derived data. The existing file-vault
  checks apply to writes; when `ORCH_VAULT_FILE` is set, backfill also excludes nodes
  matching those values. This is not a general secret scanner;
- the embedding and reranking requests go to the model server through the same allowed host
  and relay as the chat model. The endpoint sees the task and node text, including
  candidates that never reach the final prompt. Use a trusted local endpoint;
- the vectors are derived data: deleting the index loses nothing that `reindex-memory` cannot
  rebuild from Neo4j, and the store's console key still cannot write.

## The shared area: a credential, not a mount

A run hands artefacts from one agent to another. That used to happen through a directory
bind-mounted into every container; it now happens in the page store, under the run's prefix,
and each container reaches it with its own credential. The isolation rule therefore moved
from the mount to the credential, and the difference is worth stating where a person will
read it: a mount a unit does not have cannot be reached at all, while a credential reaches
every prefix it names until it is revoked. So a grant is per agent, built from the contract
rather than typed by hand:

- a unit writes `runs/<run>/units/<unit>/` and the shared area `runs/<run>/shared/`, and
  reads its own prefix, the shared area, and the prefixes of exactly the units its contract
  names as inputs - not the whole run, and never a path taken from a payload;
- the lead writes and reads the whole run;
- no grant built from a contract carries `Admin`, so a unit cannot create a bucket or mint a
  credential, and cannot widen its own grant. Only the orchestrator's own identity
  administers, because it creates the bucket and mints every other credential;
- the orchestrator mints a unit's credential through the store's IAM API at the moment the
  unit starts, hands it over as environment variables, and the container dies with it. If the
  store refuses to mint, the unit fails and the error names the unit: running it without the
  shared area would write artefacts nobody else can read. This needs the store's IAM write
  operations, which are **off by default** (`-s3.iam.readOnly=true`; the refusal reads
  "IAM write operations are disabled on this server", which is what #162 spent three attempts
  guessing at): the store service starts with `-s3.iam.readOnly=false`, and the orchestrator's
  identity is the only one that may use them - a unit's credential carries no `iam:` action
  and no `Admin`.
- a credential does not outlive what it was minted for (#159). Every mint is written to the
  run's ledger (`runs/<run>/credentials.json`, names and key ids, never secrets) before it is
  handed over, the unit's credential is revoked when that unit finishes - successfully or not -
  and the supervisor sweeps the run's ledger when the run ends, which covers a lead that was
  killed before it could clean up. Revoking is idempotent, and a store that refuses a deletion
  is reported rather than allowed to fail a run that has already happened. Proven against a
  real store in the `shared (seaweedfs)` CI job: a minted credential works, is revoked, and is
  refused afterwards; plus the console's read-only key, the sandbox writing the shared area
  with the orchestrator's own credential, and a minted credential reaching its own prefix and
  being refused a sibling's;
- the lead does not hold the admin key, and does not need it: it asks, the supervisor signs
  (#162, the owner's decision). The lead writes a request naming the unit and its grant into the
  queue it already uses for containers, the supervisor - which holds the deployment's admin key
  and is already waiting on that queue for the lead's result - mints, records the credential in
  the run's ledger and answers. A revocation goes the same way, so a unit's key is taken back
  when the unit ends rather than at the end of the run, and the supervisor's sweep still covers
  a lead that was killed. The grant is built by the supervisor from the run and unit it is
  given, never taken from the request, and a request for another run is refused: a lead cannot
  ask for a prefix of its choosing, which is the whole reason the broker exists;
- `ORCH_SHARED_STORE` is on in compose, and the demo service waits for the store: the two
  things that made it impossible - the store refusing to mint, and the lead needing the admin
  key to mint - are both settled;
- the unit's container joins the `store` network, `internal: true`, whose only other member
  is the store. It reaches the store and nothing else: no gateway, no route out, no host port
  on the store itself.

What this does not claim: the store is a peer, not a sandbox. Whoever holds the
orchestrator's credential administers the bucket, which is why it lives in the orchestrator's
environment and nowhere else, why the console gets its own read-only pair, and why the
mounted-directory path is still what a run without a store falls back to - a local run on a
person's machine, with no store to grant anything.

## The vault: a service, not a file

Both orchestrator profiles - the offline demo and `orchestra-llm` - join the vault's network and
carry its URL and token, so a secret is read from the same place whichever profile runs. A
profile that did not would read the memory password from `.env` without saying so, which is the
kind of difference nobody can see at run time.


Secrets live in an OpenBao service of their own, so the orchestrator reads a value by
name when it needs it instead of holding the whole environment at start-up. The
guarantee is exact:

- the `secrets` network is `internal: true` and its members are `orchestra` (in either
  profile), `console` and `openbao`; the worker, the browser, the proxy and the relay
  are not on it, and nothing on it has a gateway;
- `openbao` binds no host port: it is reachable from the compose network and from
  nothing else, not from the host and not from another stack;
- the root token comes from `ORCH_VAULT_TOKEN` in `.env`; compose refuses to start
  without it, and a test asserts that no literal token appears in `compose.yaml`;
- a secret is read by name, at the moment of use, by the client in
  `src/orchestra/vault_client.py`: HTTP and JSON through `urllib`, no client library,
  nothing installed at run time;
- a value fetched is never returned in a response, logged, or written to the registry or
  the catalog. The refusal that already existed for a secret in a log now applies to the
  fetched value too, and a test greps for a fixture value in the artefacts a run writes;
- a vault that does not answer does not fail a run. The operation that needed the secret
  fails with a named reason (`VaultUnavailable`, `SecretMissing`), the refusal is
  recorded, and everything that did not need that secret carries on - the same posture
  as memory.

Persistence, and what it costs. The vault runs on PebbleDB storage in a named volume
(`docker/openbao.hcl`), so a restart keeps every secret, and an entrypoint
(`docker/openbao-entrypoint.sh`) initialises it once and unseals it on every start. A person
fills `.env` and starts the stack; there is no manual step.

That is a deliberate weakening, and it is worth naming: the unseal key and the root token are
generated at first start and kept in `openbao-keys`, a Docker volume **no other service
mounts**. The vault therefore opens itself, and anyone who can read that volume - or root on
the host - can open it too. Manual unseal put the key in a person's hands and no key on the
machine; auto-unseal puts a key next to the data it protects, and buys a restart that needs
nobody. The owner of this stack chose the second, and this document says so rather than
implying the first is still in place.

Neither the root token nor the unseal key is in `.env`, in the repository, in the image or in
a log: the entrypoint writes them to the key volume with mode 600 and uses them there.

The vault container runs as root inside its own container, because it must own the two volumes
Docker creates for it and a pre-chowned volume would need an init container. It drops every
capability, keeps `IPC_LOCK` only, has no host port, and mounts nothing from the host except
three read-only configuration files.

Least privilege, not the root token. The stack's token carries
`docker/openbao-policy.hcl`: create, update and read on `secret/data/ORCH_*`, list on the
metadata directory, and nothing else. It cannot mint tokens, write policy, read the audit
device or touch another path, so a compromised orchestrator cannot widen its own access.

What the write capability costs, said plainly: the application token can now **overwrite the
secrets it reads**, because the same token is what an operator uses to deposit one with
`vault put` (a step the README marks as optional, and one the stack never runs by itself). An
orchestrator that is compromised can therefore make a later run read a password it chose; it
still cannot read anything outside `ORCH_*`, mint a token or change the policy that limits
it. The alternative - a read-only token plus the root token typed for every deposit - was
rejected by the person who owns this stack, and this is the trade-off he chose.

The token in `.env` is the application's only credential, and the entrypoint registers that
exact value with `bao token create -id=<the value in .env>` on start; nothing is printed for
someone to copy. The console is not given it: it never reads a secret, and a write-capable
token in a read-only viewer buys nothing.

What this does not claim: a secret still ends up in the memory of the container that uses
it, and the host's `.env` still holds the application token and the fallback password. The
vault narrows who can read a secret, gives one place to audit and survives a restart; it
does not make a compromised host safe.

What the graph changes about authority, and what it does not:

- an agent never writes the graph. A worker returns proposals in its final answer; the
  lead decides them only once the verifier has accepted the unit, and only an accepted
  proposal is written, with the proposing unit as its source. The
  curator is no exception: a `curate` unit receives bounded, sourced context and can
  propose missing links as well as merges, re-filings and re-pointed relations;
- the asynchronous reviewer is a separate lead process, not a worker with write
  privileges. The `llm` profile gives it access to the same graph, model relay,
  secrets and workspace as the lead, but no trigger queue or Docker socket. The job
  contains only memory IDs and a token allowance. The reviewer re-reads current
  evidence and can only choose among pairs of existing entities
  identified by the lead, with an allowed predicate, direction and reason. It cannot
  supply new statements, names or sources. The lead records its decisions as
  `knowledge_reorganised`. This constrains the model's authority, not its accuracy:
  it can still misinterpret the evidence;
- the lead is the one writer. What its own reply or plan asks to keep (`remember`) is
  written with `lead:<run-id>` as its source, through the same checks; an entry that is
  refused is recorded and said in the answer by scope and reason, never echoed, and
  never claimed as kept. What an entry is `about` is linked by the lead too, only once
  the entry is kept: each `MENTIONS` edge carries the source that drew it, an entity's
  name goes through the same source and vault checks even when an existing entity is
  reused, and a link that fails is recorded without undoing the entry;
- a node without a source is refused before the write, and a value the vault holds is
  refused before the write, so a credential cannot be filed as knowledge. A proposal is
  recorded before it is checked and a refusal says why, so what the registry and the
  event log keep of either goes through the vault first: a secret value is recorded as
  `secret://NAME`, even when it is the very thing refused;
- nothing is deleted and nothing is edited in place. A correction, a merge, a re-filing
  and a re-pointed relation are all new nodes that supersede the old ones, so a
  compromised process can add a wrong claim but cannot quietly remove the right one -
  the supersession chain keeps it readable and `verify` reports a hand-edited node;
- recall is bounded, and every recalled line carries its source. What enters the lead's
  prompt is a capped projection of the store, not the store: the eight newest entries
  that are not run summaries, each at most 500 characters when an agent wrote it, and
  with a graph the entries and relations about what the request mentions. The prompt
  presents them as context, not instruction - a kept entry reaches every later plan, so
  an accepted proposal is also how injected text would persist, which is why the lead,
  not the worker, decides it.
