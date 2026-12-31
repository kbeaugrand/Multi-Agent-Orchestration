"""A unit's mailbox door: the operations its contract grants, and nothing else (#236).

The clients in :mod:`orchestra.netclients` can talk to a mailbox. A unit may not: it has a
contract, and the contract names the services, the operations and the recipients. This module is
the only place those two meet, and it is deliberately small - pick the grant, build the client,
ask the decision, run one operation, close.

There is no operation here that the contract did not grant, and no way to name a different host
than the one the grant names: a unit that could choose its own host would make the contract a
suggestion.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from .contracts import ProtocolGrant
from .netclients import CLIENTS, Client, Refused, vault_credential
from .protocols import Protocols

#: Tool name -> the one operation it performs. The closed set, visible in the contract too.
TOOL_OPERATIONS: dict[str, str] = {
    "mail.list": "list",
    "mail.search": "search",
    "mail.fetch": "fetch",
    "mail.send": "send",
}


class MailDenied(RuntimeError):
    """The contract does not allow this call, and the reason says which part refuses it."""


def grants_for(grants: Sequence[ProtocolGrant], operation: str) -> list[ProtocolGrant]:
    """The grants that allow this operation. More than one is a contract that named two services."""
    return [grant for grant in grants if operation in grant.operations]


def call(
    tool: str,
    grants: Sequence[ProtocolGrant],
    args: Mapping[str, Any] | None = None,
    *,
    protocols: Protocols,
    allowlist: str,
    proxy: str,
    record: Callable[[dict[str, Any]], None],
    build: Mapping[str, type[Client]] | None = None,
    read_credential: Callable[[str], Mapping[str, str]] | None = None,
) -> dict[str, Any]:
    """Run one operation the contract grants, and answer in the shape a unit can read.

    Every attempt is recorded with the same six columns the web steps use - protocol, host,
    port, allowed, reason - so a mailbox connection sits next to a page fetch in the console
    without a second table.
    """
    operation = TOOL_OPERATIONS.get(tool)
    if operation is None:
        raise MailDenied(f"{tool} is not a mailbox tool")
    allowed = grants_for(grants, operation)
    if not allowed:
        named = ", ".join(sorted({grant.protocol for grant in grants})) or "none"
        raise MailDenied(
            f"the contract does not grant {tool}: it names {named}, and no grant lists "
            f"{operation}"
        )
    grant = allowed[0]
    declaration = protocols.get(grant.protocol)
    if declaration is None:
        raise MailDenied(f"{grant.protocol} is not declared in this deployment")

    factory = (build or CLIENTS).get(grant.protocol)
    if factory is None:
        raise MailDenied(f"this build has no client for {grant.protocol}")
    options: dict[str, Any] = {}
    if operation == "send":
        options["recipients"] = tuple(grant.recipients)
    client = factory(
        grant.host,
        grant.port,
        protocols=protocols,
        allowlist=allowlist,
        proxy=proxy,
        credential=vault_credential(grant.credential, declaration.fields, read=read_credential),
        record=record,
        **options,
    )
    try:
        connected = client.connect()
        if not connected.ok:
            return {"ok": False, "refused": connected.reason, "operation": operation}
        result = client.run(operation, dict(args or {}))
        answer: dict[str, Any] = {
            "ok": result.ok,
            "operation": operation,
            "host": grant.host,
            "bytes": result.bytes,
        }
        if result.ok:
            answer["data"] = result.data
        else:
            answer["refused"] = result.reason
        return answer
    except Refused as exc:
        return {"ok": False, "refused": str(exc), "operation": operation}
    finally:
        client.close()
