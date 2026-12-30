# Skills

A skill is a folder an agent can find later, when the situation matches, without
carrying its content in the context of every run.

```
workspace/skills/repository-static-audit/
  SKILL.md              front matter (name, description) + procedure + gotchas
  references/rules.md   detail, loaded only when needed
  scripts/scan.py       deterministic code, standalone
  tests/run.sh          replay of representative cases
```

The `description` is not a summary, it is a trigger: "Use when a Python module must
be audited for R001-R006 and the result must list every defect with evidence." A
description that reads like a summary is a skill that never fires.

## How the demo generates one

1. The run finishes and leaves traces: per-unit contracts, deliverables, verdicts
   and defects.
2. `agents/skill_writer.py` sends the module list and the observed defects to the
   model and asks for a `SKILL.md` (procedure, gotchas, scope).
3. It packages the deterministic code that actually did the work - the rule engine -
   as `scripts/scan.py`, so the skill is executable and not just prose.
4. It writes the skill to `workspace/skills/<name>/` and runs the gate.

The proposal is a container job of its own: a model call that writes a procedure is
slow, and the run that just answered a person must not wait for it. A plan with no
matching skill can ask for one of its own instead of waiting for the next run
(`ORCH_PLAN_SKILL_WAIT_S`, `0` by default): it queues the proposal with what the plan
knows - the task, the kinds, what each unit is for - and waits at most that budget.
If the skill is ready in time the units of that same run carry it and the log records
`skill_proposed`; if not, they start without it and the report says so. A plan is
never blocked on a proposal.

## The gate

`skills/validation.py` replays held-out cases from `data/evals/cases/` against the
skill's own script and compares the result with the expected findings:

- the skill must pass **every** held-out case;
- it must not be worse than the baseline (the in-tree rule engine);
- a case that passed before and fails now is a **regression** and is fatal.

A skill that fails the gate is moved to `workspace/skills/_rejected/<name>/` with a
`<name>.reason.txt` next to it. Nothing is deleted silently.

The gate is the point. Writing a skill without validating it is no better than not
having one, and a skill that fixes one case while breaking another is worse than
both.

## Why the demo's skill is a verification skill

The most useful skills are the ones that check work, not the ones that produce it:
a procedure that can be replayed and compared is worth more than a prompt that
sounds expert. That is why the generated skill packages the scanner and its cases
rather than a writing style.

## Adding a skill by hand

```sh
mkdir -p workspace/skills/my-skill
$EDITOR workspace/skills/my-skill/SKILL.md   # must start with --- front matter
python3 -m orchestra skills                  # validates and lists it
```

`SkillStore.validate_markdown` refuses a missing front matter, a name that is not
lowercase-with-dashes, a description under 30 characters that does not contain "use
when", a body under 100 characters, and a body over 500 lines.
