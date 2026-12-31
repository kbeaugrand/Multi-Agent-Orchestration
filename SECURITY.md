# Security policy

This repository runs a multi-agent stack whose whole subject is isolation: a container with a
restricted filesystem, a credential it cannot read, a registry with no uplink. A report that one
of those boundaries does not hold is the most useful thing anyone can send.

## Reporting a vulnerability

Do **not** open a public issue for a vulnerability.

Use GitHub's private reporting: **Security → Report a vulnerability** on this repository. That
opens a private advisory only the maintainer can see, and it is where the discussion, the fix and
the credit happen.

If that is not available to you, write to the maintainer through their GitHub profile. A report
should say what you did, what happened, and what you expected - a reproduction is worth more than
a severity label.

What to expect:

- an acknowledgement within a few days;
- the fix on `main` through the normal path (issue, branch, pull request, review, green CI), and
  a published advisory when the report is confirmed;
- credit in the advisory unless you ask not to be named.

## What is in scope

- The isolation boundary: a unit reaching a path, a network, a credential or another run's data
  that the design says it cannot reach.
- The approval path for MCP servers: anything that puts a package in the internal registry, or
  installs one, without a person's signed approval.
- The credential flow: a secret read, logged, or handed to a model.
- The published images and the compose stack, as this repository ships them.

Out of scope: a model saying something wrong, a demo task that produces a poor answer, and
anything that requires an already-root shell on the host.

## How an alert is handled

- **Dependabot** opens a pull request per grouped update, weekly. A dependency pull request runs
  the same gates as any other change; nothing merges on the strength of the update alone. One
  that touches a pinned image digest gets read before it merges, because a digest change is a
  different image, not a patch.
- **CodeQL, bandit, pip-audit and the secret scan** run in the `security` workflow, on every pull
  request and weekly on `main`. A finding fails the job that found it: the fix is the change, and
  a waiver is a reviewed line in `.github/bandit.yaml` with the reason it is safe here.
- **A secret in the history** is not fixed by deleting the commit: rotate the credential first,
  then clean up. The scan redacts what it finds, so the log of a failed run does not repeat it.
- **A security advisory** is written for anything that let a unit, a model or an unapproved
  package past a boundary the documentation claims.
