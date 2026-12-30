"""Test harness: the container runtime a unit needs, stood in for locally.

A unit runs in a container. The suite cannot start containers, so it substitutes a stand-in:
the same script, the same directory, the same timeout, run as a subprocess. The production code
has no such path - `run_python` raises when neither a queue nor a launcher socket is configured
- and this module is the only thing that sets the harness flag.
"""

from .local_runtime import install

install()
