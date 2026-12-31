"""Which layer refused a web call, and what would unblock it (#237).

A trace that says `tool=refused` nine times tells a person nothing: it does not distinguish a host
that is not in the deployment's allowlist from a proxy that would not tunnel from a contract that
never granted the host from a tool that was not handed to the unit. The person reading it has to
open four modules to find out, and the answer they get - "nothing was found" - is a shrug.

Every refusal on the web path therefore carries:

* ``layer`` - which of the five decisions said no;
* ``target`` - the host, or the URL, the decision was about;
* ``fix`` - what a person can do about it, in one sentence, naming the setting.

The vocabulary is the whole point: one line answers "why did nothing work", whoever wrote it.
"""

from __future__ import annotations

from typing import Any

#: The five layers a web call can be refused at, from the outermost to the innermost.
#:
#: * ``protocol`` - the protocol is not declared, not enabled in ``ORCH_NET_PROTOCOLS``, or does
#:   not use that port (#236);
#: * ``allowlist`` - the host is not in ``ORCH_WEB_ALLOWED_HOSTS`` for that port and protocol;
#: * ``proxy`` - the host is allowed, but there is no proxy configured, or the proxy refused to
#:   tunnel;
#: * ``contract`` - the deployment allows the host, but this unit's contract did not grant it;
#: * ``tool`` - the tool itself was not granted to the unit, the sidecar is not configured, or the
#:   request is not one this tool sends;
#: * ``answer`` - the call went through and what came back is not the answer (a 202, a login
#:   page, HTML where JSON was expected).
LAYERS: tuple[str, ...] = ("protocol", "allowlist", "proxy", "contract", "tool", "answer")


class LayerRefused(RuntimeError):
    """A web call that did not happen, and the layer that refused it.

    The message stays what it was - callers and logs already read it - and the layer, the target
    and the fix travel beside it.
    """

    def __init__(
        self,
        message: str,
        *,
        layer: str = "tool",
        fix: str = "",
        target: str = "",
        tool: str = "web",
    ) -> None:
        if layer not in LAYERS:
            raise ValueError(f"unknown web refusal layer {layer!r}; one of {', '.join(LAYERS)}")
        super().__init__(message)
        self.layer = layer
        self.fix = fix
        self.target = target
        self.tool = tool

    def as_dict(self) -> dict[str, Any]:
        """What the trace, the console and the lead's answer all read."""
        return {
            "layer": self.layer,
            "tool": self.tool,
            "target": self.target,
            "reason": str(self),
            "fix": self.fix,
        }

    def line(self) -> str:
        """One line, for a trace that has to answer "why did nothing work" by itself."""
        parts = [f"refused layer={self.layer}", f"tool={self.tool}"]
        if self.target:
            parts.append(f"target={self.target}")
        text = " ".join(parts) + f": {self}"
        if self.fix:
            text += f" (fix: {self.fix})"
        return text
