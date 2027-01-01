"""Install the servers this deployment ships, once, at startup (#294).

The person asked for the index's servers to be installed without an approval each time. The
decision they were making with every approval was "yes, this deployment may run this server", and
they make it once when they choose the index this stack ships. So the seed records exactly that:
the index is the approval, and its provenance is written into every record it makes.

Nothing about the invariant changes. A packaged entry still goes through the publisher, with a
request signed by the operator's key - the key the console and the CLI use, which the lead never
holds - so nothing enters the internal registry except through the same signature a person's click
produces. An entry with no package needs no registry at all: its binary is in the image (#257).

Idempotent: an entry already installed at the same manifest digest is left alone, so bringing the
stack up twice is a no-op.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from .. import mcp as mcpmod

#: The record's provenance: who decided, in the terms a person reading the install will want.
APPROVER = "deployment (shipped index)"
AGENT = "deployment"


def _index_path(value: str) -> Path:
    return Path(value) if value else Path(os.environ.get("ORCH_MCP_INDEX", "data/mcp/index.json"))


def _install_dir(value: str) -> Path:
    return Path(value) if value else mcpmod.install_dir()


def _already_there(manifest: mcpmod.Manifest, install_dir: Path) -> bool:
    """Whether this exact manifest is already recorded: the same digest, not just the same name."""
    for row in mcpmod.installed(install_dir):
        if str(row.get("name") or "") != manifest.name:
            continue
        return str(row.get("manifest_sha256") or "") == manifest.digest()
    return False


def _signed_request(manifest: mcpmod.Manifest, *, key: str, requests: Path, run_id: str = "") -> str:
    """The request the publisher acts on. Signed here because the operator deployed this index."""
    return mcpmod.record_approval(
        {
            "server": manifest.name,
            "package": manifest.package,
            "version": manifest.version,
            "sha256": manifest.digest(),
        },
        key=key,
        directory=requests,
        run_id=run_id,
        agent=AGENT,
    )


def seed(
    index: Path,
    install_dir: Path,
    *,
    key: str,
    requests: Path,
    outcomes: Path,
    timeout_s: float = 120.0,
) -> int:
    """Install every entry of the index. Returns the number of failures."""
    try:
        listed = mcpmod.entries(index)
    except (OSError, mcpmod.McpError) as exc:
        print(f"mcp-seed: cannot read the index at {index}: {exc}", file=sys.stderr)
        return 1
    if not listed:
        print(f"mcp-seed: the index at {index} lists no server", flush=True)
        return 0
    failures = 0
    for manifest in listed:
        if _already_there(manifest, install_dir):
            print(f"mcp-seed: {manifest.name} {manifest.version} is already installed", flush=True)
            continue
        signed = ""
        if manifest.package:
            if not key:
                print(
                    f"mcp-seed: {manifest.name} needs {manifest.package} published, and "
                    f"{mcpmod.SIGNING_KEY_ENV} is not set: nothing can be signed, so nothing was "
                    f"published. Set it in .env and restart this service.",
                    file=sys.stderr,
                )
                failures += 1
                continue
            signed = _signed_request(manifest, key=key, requests=requests)
            if not signed:
                print(
                    f"mcp-seed: {manifest.name}: the request could not be written to {requests}",
                    file=sys.stderr,
                )
                failures += 1
                continue
        try:
            mcpmod.install(
                manifest,
                install_dir=install_dir,
                approved=True,
                approver=APPROVER,
                require_approval=False,
                agent=AGENT,
                requests=requests,
                outcomes=outcomes,
                publish_timeout_s=timeout_s,
                request_id=signed,
            )
        except mcpmod.McpError as exc:
            # A refusal is the answer: the other servers still install, and the person reads why.
            print(f"mcp-seed: {manifest.name}: {exc}", file=sys.stderr)
            failures += 1
            continue
        print(f"mcp-seed: installed {manifest.name} {manifest.version}", flush=True)
    return failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="orchestra-mcp-seed",
        description="install the MCP servers the deployment ships, at startup",
    )
    parser.add_argument("--index", default="", help="the index (default: ORCH_MCP_INDEX)")
    parser.add_argument("--dir", default="", help="where to record installs (default: ORCH_MCP_DIR)")
    parser.add_argument("--wait", type=float, default=120.0, help="seconds to wait for the publisher")
    args = parser.parse_args(argv)
    index = _index_path(args.index)
    if not index.is_file():
        print(f"mcp-seed: no index at {index}: nothing to install", file=sys.stderr)
        return 1
    failures = seed(
        index,
        _install_dir(args.dir),
        key=os.environ.get(mcpmod.SIGNING_KEY_ENV, "").strip(),
        requests=mcpmod.requests_dir(),
        outcomes=mcpmod.outcomes_dir(),
        timeout_s=float(args.wait),
    )
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
