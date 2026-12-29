## What this changes

<!-- One paragraph. What the change does, and why now. -->

Closes #

## Acceptance criteria

<!-- Copy the issue's criteria here, tick the ones this pull request meets, and say
how for each. An unticked box needs a sentence explaining why it is not met yet. -->

- [ ] ...
- [ ] ...

## Gates

<!-- Paste the checks you actually saw finish, not the ones you expect. -->

- [ ] every job on the Checks tab started and succeeded (list them)
- [ ] `make lint typecheck test isolation` green locally
- [ ] `docker compose build` and `make docker-check` green locally (when the change touches the image, the sandbox or the network)

## Review

<!-- Who reviewed it. An agent review says so and is never presented as a person's.
A review states what was checked, how, and what remains a known limit. -->

## Known limits

<!-- What this change deliberately does not fix. "None" is a valid answer, silence is not. -->
