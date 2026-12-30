"""The stand-in a test run uses in place of a container runtime."""

from __future__ import annotations


def install() -> None:
    from orchestra import execution

    execution._HARNESS = True
