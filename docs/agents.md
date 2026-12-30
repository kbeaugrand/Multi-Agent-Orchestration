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

## What is not here yet

The self-improving loop - a run proposing a new agent or a revised one asynchronously, the
lead accepting or refusing it with recorded evidence, curation over agents, and the lead
picking an agent by intent through the agent index - is the second half of #198. This half
gives it the ground: a store, a version per charter, an index entry under its own `agent`
kind (kept apart from `skill`: a procedure must not outrank a specialist for the same query),
and a contract that names one.
