# Agents

An agent is capital, not scaffolding (#198). A run must not write a good specialist and throw
it away: an agent is a named, versioned entry a later run can summon again, the way a skill is
a named procedure a later run can reuse.

```
workspace/agents/epidemiologist/
  AGENT.md          front matter (name, description) + "## Charter" + optional "## Method"
```

The `description` is a trigger, not a summary: "compare two populations without confusing
incidence with prevalence" is an agent a later run can find; "an epidemiologist" is a label
nothing can match. The charter says who the agent is, the method says how it works when that
differs from the default method.

## How a unit runs as an agent

A contract may name one:

```json
{
  "id": "epi-1",
  "objective": "compare incidence between two populations over one year",
  "deliverable": "runs/run-01/artifacts/epi-1.md",
  "acceptance": ["the denominator is stated for each population"],
  "allowed_tools": ["inputs.list", "workspace.write"],
  "out_of_scope": ["clinical advice"],
  "agent": {"name": "epidemiologist"}
}
```

`agent.version` is optional: `0`, the default, means the newest version the catalogue holds.
The lead resolves the name against the store, registers the version (the same charter keeps
its version; changed words get the next one), and hands the unit the charter and method of
that version. The plan shows `- **Agent**: `epidemiologist` (newest)` before the units start,
so a person can see who will do the work and correct it. It is shown, not waited on.

A unit that names an agent the store does not hold runs as a plain worker and the run records
`unit_agent_missing` with the reason, rather than quietly running it as something else.

## What a charter cannot do

A charter is text, not permission. The composition is the base worker prompt, then the
run's constraints, then the contract, then the charter - and the base prompt is the floor:

- tools still come from `allowed_tools`; a tool call outside the contract is still
  `ToolDenied`, and the granted-tools list in the prompt is built from the contract alone;
- the write scope, the budget, the sandbox and the verifier are unchanged;
- the verifier judges the deliverable against `acceptance`, never against the charter, so a
  charter that asks for more than the contract is out of scope by construction;
- `SOUL.md` and `IDENTITY.md` belong to the person's own assistant and never reach a unit
  agent: a specialist is not the person's assistant and has no relationship with them.

The contract's `agent` block accepts only `name` and `version`. Anything else - tools, a
charter, a budget - is refused with a message saying where it belongs.

## The catalogue

Each agent version is one `agent_registered` row: the name as `role`, the version, the digest
of the charter, the model, and no tools (the contract decides what each unit may use). The
selection is recorded per unit as `unit_agent_selected`, and `report.md` names the agent
version behind every deliverable.

The same words re-registered keep their version because the version is keyed by the digest,
not by the act of registering. A specialist that improves is a new version, and the previous
one stays in the catalogue.

## Adding one by hand

Write `workspace/agents/<name>/AGENT.md`, or use the store:

```python
from orchestra.agents import store
store.write(store.agents_root(workspace), name="epidemiologist",
            description="compare two populations without confusing incidence with prevalence",
            charter="You are an epidemiologist. You separate incidence from prevalence ...",
            method="Always state the denominator, then the period.")
```

The next run that names it finds it. A folder that does not read is reported by name and
skipped, never silently ignored.

## The loop

A finished run proposes the specialist it proved, in a container of its own
(`agents/job.py`, the same shape as the skill proposal): the job carries the evidence, the
container writes the folder and the catalogue row, and `agent.status.json` next to the run
says what happened. A run that ends before its proposal does reports `queued`, not nothing.

Three rules make "self-improving" mean something:

- **Proof, not opinion.** A proposal is kept only when a unit was accepted and the run
  recorded its metrics; otherwise it is refused with the reason kept. Without that rule a
  system that rewrites itself every run cannot say whether it got better.
- **A proposal is data.** It writes a charter and a method. A charter that tries to grant
  itself tools, scope or access is refused, not trimmed, and an agent version always records
  `tools: []`: the contract decides what each unit may use.
- **A version is pinned.** Every version lives in its own folder,
  `agents/<name>/versions/v<N>/AGENT.md`, so a revision writes a new one and the previous
  version stays readable. Rollback is a catalogue read, not a restore.

`ORCH_GENERATE_AGENT=0` turns the proposal off.

## The lead picks by intent

The index holds every version under its own `agent` kind, and the lead asks it for each unit
that does not name an agent: the unit's objective is the query, the best version above the
threshold is offered, and the catalogue confirms the version is still the one it holds. A
match the catalogue no longer has is not offered, and the run records why. A unit whose
contract names an agent is never overruled, a `curate` unit keeps its own prompt, and
`ORCH_PICK_AGENTS=0` turns the picking off. The report says what the index offered and which
unit got which agent.

## Curation

The same container that reviews memory and skills at the end of a run reviews the agents
(#198). It sees the active versions - name, version, description and charter - and may propose
retiring one: a duplicate specialist, or a version a newer one replaced.

- **A retirement never deletes anything.** The catalogue row and the words stay; the version
  gets `gate='retired'`, leaves the agent index, and is no longer offered to a plan.
- **The newest version of a name cannot be retired.** That would empty the shelf rather than
  curate it, and the review refuses it with that reason.
- **A proposal that names nothing the catalogue holds is refused** with its reason recorded,
  like every other curation decision.
- **Roles are not curated.** The five fixed definitions live in the same table; only the rows
  whose words live in the agent store are specialists.

## What is not here yet

Nothing that #198 asked for. The store's per-unit credentials are the supervisor's to mint
(see `docs/security-model.md`), which is a decision about the store, not about agents.

## MCP servers: what the lead may and may not do

The lead does not install MCP servers and cannot name one in a plan. What it does, at the start
of a run, is `_acquire_mcp()`: search the index (`ORCH_MCP_INDEX`) for the words of its task,
then for each candidate in order ask the person through the console - the request carries the
server's name, its manifest hash and the exact argv it would run - and install only the ones
that are accepted. With `ORCH_MCP_REQUIRE_APPROVAL=0` the install happens without a question,
and the record says the approval was bypassed.

Three behaviours are deliberate:

- **Every candidate is tried, not just the first.** A person refusing `playwright` has answered
  a question about that server, not about the task, so the next matching server is still worth
  asking about.
- **A refusal is recorded, with what the run does instead** (`mcp_alternative`): the tools the
  plan already has. Otherwise a capability the task needed simply disappears from the run and
  looks like it was never wanted.
- **An absent console is asked once.** If nobody is attached to answer, the next question
  cannot be answered either, and the run continues with what it has.

Only an installed server reaches a contract, as `mcp:<name>` in `allowed_tools`; a worker
refuses any server its contract does not name. The lead's prompt tells it the same thing, so a
plan that invents an `mcp:` name is a prompt failure rather than a runtime surprise.

