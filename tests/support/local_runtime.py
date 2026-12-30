"""The stand-in a test run uses in place of a container runtime.

POSIX only: the stand-in runs the unit's script as a subprocess with a uid barrier and a
`resource` limit, and Windows has neither. The Windows job runs the console transport tests,
which never start a unit, so it does not need the stand-in - and importing `orchestra.execution`
there would fail on `import resource`.
"""

from __future__ import annotations

import os


def install() -> None:
    if os.name != "posix":
        return
    from orchestra import execution

    execution._HARNESS = True
