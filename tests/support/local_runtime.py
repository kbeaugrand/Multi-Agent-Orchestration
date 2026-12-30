"""The stand-ins a test run uses in place of a container runtime.

A run is a supervisor container that starts a lead container, which starts one container per
unit (#166). The suite can start none of them, so both ends are stood in for:

* the lead runs as a subprocess with the same argv, environment and exit code;
* a unit's script runs as a subprocess with a uid barrier and a `resource` limit.

POSIX only, for the second one: Windows has neither, and importing `orchestra.execution`
there would fail on `import resource`. The Windows job runs the console transport tests,
which never start a unit, so it does not need either stand-in.
"""

from __future__ import annotations

import os


def install() -> None:
    if os.name != "posix":
        return
    from orchestra import execution, supervisor

    execution._HARNESS = True
    supervisor._HARNESS = True
