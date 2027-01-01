"""MCP servers: found locally, installed with a decision, recorded with a hash.

Model Context Protocol servers extend what an agent can do. They are also code the
repository did not write, which is why this module refuses to install one silently.

Two rules shape it:

* **stdio only, in v1.** No HTTP transport, so the container's `network_mode: none`
  stays true. A server that needs the network is a different decision, and it will
  need its own issue.
* **Approval by default.** `install` prints the exact argv and asks. Turning the
  question off is possible (`ORCH_MCP_REQUIRE_APPROVAL=0`) and, when it is off, the
  catalog records that the server was installed without a decision - because "nobody
  asked" is a fact worth keeping.

The manifest is hashed and the hash is stored. Editing the manifest afterwards makes
a new installation, never a silent upgrade of the old one.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

NAME = re.compile(r"^[a-z][a-z0-9-]{1,63}$")
ALLOWED_TRANSPORTS = {"stdio"}
#: A server's network: nothing, or the proxy's. `web` resolves to the role table's own name
#: for that network, so the deployment keeps naming it (#200).
NETWORKS = ("none", "web")
NETWORK_ROLE_NAME = {"web": "weblan"}


class McpError(RuntimeError):
    """Raised when a manifest is malformed or an installation is refused."""


@dataclass
class Manifest:
    name: str
    version: str
    description: str
    transport: str
    command: str
    args: list[str] = field(default_factory=list)
    secrets: list[str] = field(default_factory=list)
    #: The image the server runs in. A browser server needs its own; everything else runs
    #: in the agent image, which is what v1 assumed.
    image: str = ""
    #: `none` (v1's only answer) or `web`, which means the proxy's network: the server can
    #: reach the proxy and nothing else, and the proxy decides per host (#200).
    network: str = "none"
    #: The npm package this server comes from, when it comes from one. Empty means the server
    #: ships in the image (`echo-local` does) and there is nothing to fetch. When it is set, the
    #: package is pulled into the internal registry **at approval time** - not at image build,
    #: not at run start - and the workers install from that registry (#260).
    package: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "version": self.version,
            "description": self.description,
            "transport": self.transport,
            "command": self.command,
            "args": list(self.args),
            "secrets": list(self.secrets),
            "image": self.image,
            "network": self.network,
            "package": self.package,
        }

    def digest(self) -> str:
        payload = json.dumps(self.as_dict(), sort_keys=True).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()

    def validate(self) -> None:
        if not NAME.match(self.name):
            raise McpError(f"invalid server name: {self.name!r}")
        if self.transport not in ALLOWED_TRANSPORTS:
            raise McpError(f"transport not supported in v1: {self.transport!r} (stdio only)")
        if not self.command.strip():
            raise McpError("the manifest has no command")
        forbidden = ("--privileged", "--network", "--volume", "--mount", "--cap-add", "-v")
        for part in [self.command, *self.args]:
            if part.startswith(forbidden):
                raise McpError(f"argv may not carry container flags: {part!r}")
        for name in self.secrets:
            if not name.isupper():
                raise McpError(f"a secret reference is a NAME, not a value: {name!r}")
        if self.package and not re.match(r"^(@[a-z0-9][a-z0-9._-]*/)?[a-z0-9][a-z0-9._-]*$", self.package):
            raise McpError(f"package is not an npm package name: {self.package!r}")
        if self.network not in NETWORKS:
            raise McpError(
                f"network {self.network!r} is not one a server may ask for: "
                f"one of {', '.join(NETWORKS)}"
            )


def load_manifest(path: Path) -> Manifest:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise McpError(f"unreadable manifest {path}: {exc}") from exc
    try:
        manifest = Manifest(
            name=str(payload["name"]),
            version=str(payload.get("version", "0")),
            description=str(payload.get("description", "")),
            transport=str(payload.get("transport", "stdio")),
            command=str(payload["command"]),
            args=[str(a) for a in payload.get("args", [])],
            secrets=[str(s) for s in payload.get("secrets", [])],
            image=str(payload.get("image", "")),
            network=str(payload.get("network", "none")),
        )
    except (KeyError, TypeError) as exc:
        raise McpError(f"incomplete manifest {path}: {exc}") from exc
    manifest.validate()
    return manifest


def _from_entry(entry: Mapping[str, Any]) -> Manifest:
    """An index entry as a manifest, with every field the entry carries.

    `image` and `network` used to be dropped here, and the omission was invisible until a
    server ran: the Playwright server was installed with no image, started in the default
    agent image, and exited 127 with "node: not found" - which reads like a broken server
    rather than a lost field (#200).
    """
    return Manifest(
        name=str(entry["name"]),
        version=str(entry.get("version", "0")),
        description=str(entry.get("description", "")),
        transport=str(entry.get("transport", "stdio")),
        command=str(entry["command"]),
        args=[str(a) for a in entry.get("args", [])],
        secrets=[str(s) for s in entry.get("secrets", [])],
        image=str(entry.get("image", "")),
        network=str(entry.get("network", "none")),
        package=str(entry.get("package", "")),
    )


def entries(index_path: Path) -> list[Manifest]:
    """Every manifest an index lists, in its order (#294).

    The public half of `_from_entry`: the deployment installs the whole index at startup, and it
    should not have to search for "" to get its own servers.
    """
    if not index_path.is_file():
        raise McpError(f"no index at {index_path}")
    try:
        listed = json.loads(index_path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise McpError(f"the index at {index_path} is not JSON: {exc}") from exc
    if not isinstance(listed, list):
        raise McpError(f"the index at {index_path} is not a list of servers")
    found: list[Manifest] = []
    for entry in listed:
        try:
            found.append(_from_entry(entry))
        except (KeyError, TypeError) as exc:
            raise McpError(f"an entry of {index_path} is not a server: {exc}") from exc
    return found


def search(index_path: Path, query: str) -> list[Manifest]:
    """Search the local index. No network: the index is a file in this repository."""
    if not index_path.is_file():
        return []
    try:
        entries = json.loads(index_path.read_text(encoding="utf-8"))
    except ValueError:
        return []
    found: list[Manifest] = []
    needle = query.lower()
    for entry in entries:
        if needle in json.dumps(entry).lower():
            try:
                found.append(_from_entry(entry))
            except (KeyError, TypeError):
                continue
    return found


def search_for_task(index_path: Path, task: str) -> list[Manifest]:
    """Rank the index against the words of a task, not against the whole sentence.

    `search` matches the query as one substring, which is what a person typing a
    name wants. A task is a sentence, so it is split into words and the entries are
    ranked by how many of them they mention. Still one file read, still no network.
    """
    if not index_path.is_file():
        return []
    try:
        entries = json.loads(index_path.read_text(encoding="utf-8"))
    except ValueError:
        return []
    words = set(re.findall(r"[a-z0-9_-]{4,}", task.lower()))
    if not words:
        return []
    scored: list[tuple[int, int, Manifest]] = []
    for position, entry in enumerate(entries):
        haystack = json.dumps(entry).lower()
        score = sum(1 for word in words if word in haystack)
        if score == 0:
            continue
        try:
            manifest = _from_entry(entry)
        except (KeyError, TypeError):
            continue
        scored.append((score, -position, manifest))
    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [manifest for _, _, manifest in scored]


def approval_required() -> bool:
    return os.environ.get("ORCH_MCP_REQUIRE_APPROVAL", "1").strip() not in {"0", "false", "no"}


REGISTRY_ENV = "ORCH_MCP_REGISTRY"
#: The internal registry's name inside the stack. A deployment can point `ORCH_MCP_REGISTRY`
#: somewhere else; the default is the service this repository ships.
DEFAULT_REGISTRY = "http://registry:4873"
#: Where a package is fetched from, and only at approval time. The internal registry has no
#: uplink of its own, so this is the one address anything goes out to (#260).
UPSTREAM_ENV = "ORCH_MCP_UPSTREAM"
DEFAULT_UPSTREAM = "https://registry.npmjs.org"
#: The token that may publish into the internal registry. Nobody signs up there, so publishing
#: is the deployment's act, not a worker's.
TOKEN_ENV = "ORCH_REGISTRY_TOKEN"  # noqa: S105 - the name of the variable, not a token


def registry_url(environment: Mapping[str, str] | None = None) -> str:
    env = os.environ if environment is None else environment
    return (str(env.get(REGISTRY_ENV, "")).strip() or DEFAULT_REGISTRY).rstrip("/")


def upstream_url(environment: Mapping[str, str] | None = None) -> str:
    env = os.environ if environment is None else environment
    return (str(env.get(UPSTREAM_ENV, "")).strip() or DEFAULT_UPSTREAM).rstrip("/")


def _escaped(package: str) -> str:
    """A package name the way a registry addresses it."""
    return package.replace("/", "%2f") if package.startswith("@") else package


def _http_get_json(url: str, timeout_s: int) -> Any:
    import urllib.error
    import urllib.request

    request = urllib.request.Request(  # noqa: S310 - the address comes from the deployment
        url, headers={"Accept": "application/json"}
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout_s) as answer:  # noqa: S310
            return json.loads(answer.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise McpError(f"the registry answered {exc.code} for {url}") from exc
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise McpError(f"the registry could not be reached at {url}: {exc}") from exc


#: The one account the internal registry has room for (`max_users: 1`), and it belongs to the
#: publisher: nobody else may hold a publish identity, so nobody else can put code in front of a
#: worker (#260). `packages.*.publish: publisher` is what makes that true by name.
REGISTRY_USER = "publisher"


def _digest_of(path: Path) -> str:
    digest = hashlib.sha512()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return "sha512-" + base64.b64encode(digest.digest()).decode("ascii")


def metadata_from_upstream(
    package: str,
    *,
    version: str = "",
    upstream: str | None = None,
    timeout_s: int = 30,
    get_json: Callable[[str, int], Any] | None = None,
) -> dict[str, Any]:
    """Read what the public registry says about a package. Metadata only, never the bytes.

    The lead cannot know a version or a hash by itself: it knows a capability it needs. This is
    the read it is allowed to make - the published versions, and the integrity the registry
    reports for one of them - so that what it proposes to a person is what the registry actually
    said rather than something plausible (#260).

    **It does not download a package.** The tarball is fetched by `publish_into_registry`, which
    only the approval path calls. That separation is the guarantee: a lead that could fetch bytes
    could hand a worker a package nobody approved, and the whole point of the registry is that it
    only holds what a person agreed to.
    """
    if not re.match(r"^(@[a-z0-9][a-z0-9._-]*/)?[a-z0-9][a-z0-9._-]*$", package):
        raise McpError(f"package is not an npm package name: {package!r}")
    outside = (upstream or upstream_url()).rstrip("/")
    read = get_json or _http_get_json
    payload = read(f"{outside}/{_escaped(package)}", timeout_s)
    if not isinstance(payload, dict):
        raise McpError(f"{outside} answered something other than a package for {package}")
    raw_versions = payload.get("versions")
    versions = sorted(raw_versions) if isinstance(raw_versions, dict) else []
    if not versions:
        raise McpError(f"{package} has no published versions on {outside}")
    tags = payload.get("dist-tags")
    latest = str(tags.get("latest") or "") if isinstance(tags, dict) else ""
    wanted = version or latest
    if not wanted:
        raise McpError(f"{package} has no version to propose on {outside}")
    if wanted not in versions:
        # A proposal naming a version nobody published is refused here, before a person is asked
        # to approve something that does not exist.
        raise McpError(f"{package}@{wanted} is not published on {outside}")
    entry = raw_versions[wanted] if isinstance(raw_versions, dict) else {}
    raw_dist = entry.get("dist") if isinstance(entry, dict) else {}
    dist: dict[str, Any] = raw_dist if isinstance(raw_dist, dict) else {}
    integrity = str(dist.get("integrity") or "")
    if not integrity.startswith("sha512-"):
        raise McpError(f"{package}@{wanted} came without a sha512 integrity")
    return {
        "package": package,
        "version": wanted,
        "integrity": integrity,
        "versions": versions[-20:],
        "source": outside,
    }


def _npm_error(detail: str) -> str:
    """What npm said went wrong, without the notices it also writes to stderr.

    `npm publish` prints the tarball listing as `npm notice` lines on stderr, so a truncated
    window of that is a hundred lines of file names and no error - which is how a failed publish
    came back as "failed: npm notice" (#260). The error lines come last, so they are what is kept.
    """
    lines = [line for line in (detail or "").splitlines() if not line.startswith("npm notice")]
    text = "\n".join(lines).strip() or (detail or "").strip()
    return text[-600:]


def _fetch_and_publish(
    package: str,
    version: str,
    integrity: str,
    *,
    upstream: str,
    internal: str,
    where: Path,
    npmrc: Path,
    execute: Callable[..., Any],
    timeout_s: int,
) -> None:
    """Fetch one exact version, check the bytes against the integrity, publish it inside.

    Publishing the same version twice is refused by the registry, and that is not a failure: a
    second approval of the same server finds its dependencies already there.
    """
    packed = execute(
        ["npm", "pack", f"{package}@{version}", "--pack-destination", str(where), "--registry", upstream],
        capture_output=True, text=True, timeout=timeout_s, check=False,
    )
    if getattr(packed, "returncode", 1) != 0:
        raise McpError(f"fetching {package}@{version} failed: {_npm_error(getattr(packed, 'stderr', ''))}")
    tarballs = sorted(where.glob("*.tgz"), key=lambda path: path.stat().st_mtime)
    if not tarballs:
        raise McpError(f"npm pack left no tarball for {package}@{version}")
    tarball = tarballs[-1]
    actual = _digest_of(tarball)
    if actual != integrity:
        raise McpError(
            f"{package}@{version} does not match its integrity: expected {integrity}, got {actual}"
        )
    # `--no-provenance`: a package can ask for a provenance statement in its own `publishConfig`
    # (`@hono/node-server` does), and npm then refuses to publish outside a CI provider with
    # "Automatic provenance generation not supported for provider: null". The tarball is the
    # evidence here - it was checked against the integrity npm reported - not a signature npm
    # would attach to it (#260).
    published = execute(
        ["npm", "publish", str(tarball), "--registry", internal, "--userconfig", str(npmrc),
         "--ignore-scripts", "--no-provenance"],
        capture_output=True, text=True, timeout=timeout_s, check=False,
    )
    if getattr(published, "returncode", 1) != 0:
        detail = (getattr(published, "stderr", "") or "").strip()
        if "cannot publish over" in detail.lower() or "previously published" in detail.lower():
            tarball.unlink(missing_ok=True)
            return
        raise McpError(f"publishing {package}@{version} into {internal} failed: {_npm_error(detail)}")
    tarball.unlink(missing_ok=True)


def _dependency_closure(
    package: str,
    version: str,
    *,
    upstream: str,
    where: Path,
    execute: Callable[..., Any],
    timeout_s: int,
) -> list[dict[str, str]]:
    """What `npm install` would fetch for this package, with the integrity npm recorded.

    Resolved by npm against the public registry, in a directory of its own: writing a semver
    resolver here would be a second implementation of a thing npm already does, and the one that
    would be wrong. Every entry carries the integrity npm read, so each package is checked the same
    way the root is.
    """
    closure_dir = where / "closure"
    closure_dir.mkdir(parents=True, exist_ok=True)
    (closure_dir / ".npmrc").write_text(f"registry={upstream}\n", encoding="utf-8")
    (closure_dir / "package.json").write_text(
        json.dumps({"name": "orchestra-mcp-closure", "version": "0.0.0", "private": True}),
        encoding="utf-8",
    )
    # `--registry` on the command line, not only in the `.npmrc`: an environment variable in the
    # image (`NPM_CONFIG_REGISTRY`, how the worker points at the internal registry) outranks a
    # project `.npmrc`, and the resolution then asks the internal registry for a package that is
    # not there yet - which is the 404 this whole function exists to avoid (#260).
    resolved = execute(
        ["npm", "install", f"{package}@{version}", "--package-lock-only", "--ignore-scripts",
         "--no-audit", "--no-fund", "--registry", upstream, "--userconfig", str(closure_dir / ".npmrc")],
        cwd=str(closure_dir), capture_output=True, text=True, timeout=timeout_s, check=False,
    )
    if getattr(resolved, "returncode", 1) != 0:
        raise McpError(
            f"resolving what {package}@{version} needs failed: {_npm_error(getattr(resolved, 'stderr', ''))}"
        )
    try:
        lock = json.loads((closure_dir / "package-lock.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise McpError(f"npm wrote no usable lockfile for {package}@{version}: {exc}") from exc
    entries: list[dict[str, str]] = []
    seen: set[str] = set()
    for path, data in sorted((lock.get("packages") or {}).items()):
        if not path or not isinstance(data, dict) or data.get("link"):
            continue
        name = str(data.get("name") or path.rsplit("node_modules/", 1)[-1])
        resolved_version = str(data.get("version") or "")
        integrity = str(data.get("integrity") or "")
        if name == package and resolved_version == version:
            # The lockfile lists the package itself at its own path; it was published above, and
            # publishing it twice would make the count read as one dependency more than there is.
            continue
        if not name or not resolved_version or not integrity.startswith("sha512-"):
            continue
        if f"{name}@{resolved_version}" in seen:
            continue
        seen.add(f"{name}@{resolved_version}")
        entries.append({"name": name, "version": resolved_version, "integrity": integrity})
    return entries


def publish_into_registry(
    manifest: Manifest,
    *,
    registry: str | None = None,
    upstream: str | None = None,
    token: str | None = None,
    timeout_s: int = 120,
    get_json: Callable[[str, int], Any] | None = None,
    run: Callable[..., Any] | None = None,
    workdir: Path | None = None,
) -> dict[str, Any]:
    """Fetch the approved version from outside and publish it into the internal registry.

    This is the one moment anything leaves the system (#260). The internal registry has no
    uplink, so it only ever holds what was published here - which is what makes "a server nobody
    approved cannot be installed" a fact rather than a policy.

    The bytes are checked against the integrity the upstream registry reports before they are
    published: a tarball that is not what the registry described never reaches a worker. `npm` is
    used for both steps - it is the tool that knows the pack and publish formats - but it is told
    exactly which registry to talk to, and the token goes through a temporary npmrc rather than a
    command line.
    """
    import subprocess
    import tempfile

    manifest.validate()
    if not manifest.package:
        return {}
    internal = (registry or registry_url()).rstrip("/")
    outside = (upstream or upstream_url()).rstrip("/")
    key = str(token if token is not None else os.environ.get(TOKEN_ENV, "")).strip()
    if not key:
        # Publishing needs the deployment's token. Refusing here is the difference between an
        # approval that did nothing and an approval that looks done and leaves nothing behind.
        raise McpError(
            f"{TOKEN_ENV} is not set: the internal registry accepts no publish, so "
            f"{manifest.package}@{manifest.version} cannot be put there"
        )
    payload = (get_json or _http_get_json)(f"{outside}/{_escaped(manifest.package)}/{manifest.version}", timeout_s)
    if not isinstance(payload, dict):
        raise McpError(f"{outside} answered something other than a package for {manifest.package}")
    version = str(payload.get("version") or "")
    if version != manifest.version:
        raise McpError(
            f"{outside} answered version {version or '(none)'} for "
            f"{manifest.package}@{manifest.version}"
        )
    raw_dist = payload.get("dist")
    dist: dict[str, Any] = raw_dist if isinstance(raw_dist, dict) else {}
    integrity = str(dist.get("integrity") or "")
    if not integrity.startswith("sha512-"):
        raise McpError(f"{manifest.package}@{manifest.version} came without a sha512 integrity")
    execute = run or subprocess.run
    with tempfile.TemporaryDirectory(prefix="mcp-publish-") as tmp:
        where = Path(workdir) if workdir is not None else Path(tmp)
        where.mkdir(parents=True, exist_ok=True)
        npmrc = where / ".npmrc"
        host = internal.split("://", 1)[-1].split("/", 1)[0]
        npmrc.write_text(f"//{host}/:_authToken={key}\nregistry={internal}\n", encoding="utf-8")
        try:
            _fetch_and_publish(
                manifest.package,
                manifest.version,
                integrity,
                upstream=outside,
                internal=internal,
                where=where,
                npmrc=npmrc,
                execute=execute,
                timeout_s=timeout_s,
            )
            # A package on its own is not installable from a registry with no uplink: its
            # dependencies are not there, and npm answers 404 for the first one it needs. The
            # closure is what `npm install` would fetch, so it is what an approval has to bring.
            dependencies = _dependency_closure(
                manifest.package,
                manifest.version,
                upstream=outside,
                where=where,
                execute=execute,
                timeout_s=timeout_s,
            )
            for dependency in dependencies:
                _fetch_and_publish(
                    dependency["name"],
                    dependency["version"],
                    dependency["integrity"],
                    upstream=outside,
                    internal=internal,
                    where=where,
                    npmrc=npmrc,
                    execute=execute,
                    timeout_s=timeout_s,
                )
        finally:
            npmrc.unlink(missing_ok=True)
    return {
        "package": manifest.package,
        "version": version,
        "integrity": integrity,
        "registry": internal,
        "upstream": outside,
        "dependencies": len(dependencies),
    }


REQUESTS_ENV = "ORCH_MCP_REQUESTS"
OUTCOMES_ENV = "ORCH_MCP_OUTCOMES"
INSTALL_DIR_ENV = "ORCH_MCP_DIR"


def install_dir(environment: Mapping[str, str] | None = None) -> Path:
    """Where installs are recorded: the workspace's `mcp` directory inside the stack."""
    env = os.environ if environment is None else environment
    return Path(str(env.get(INSTALL_DIR_ENV, "")).strip() or "/workspace/mcp")


def requests_dir(environment: Mapping[str, str] | None = None) -> Path:
    env = os.environ if environment is None else environment
    return Path(str(env.get(REQUESTS_ENV, "")).strip() or "/requests")


def outcomes_dir(environment: Mapping[str, str] | None = None) -> Path:
    env = os.environ if environment is None else environment
    return Path(str(env.get(OUTCOMES_ENV, "")).strip() or "/outcomes")


def _write_once(path: Path, payload: dict[str, Any]) -> None:
    """Write a file so a reader never sees half of it, and never overwrite one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(path)


SIGNING_KEY_ENV = "ORCH_MCP_REQUESTS_KEY"


def _canonical(payload: Mapping[str, Any]) -> bytes:
    """The bytes a signature covers: the request, without its own signature field."""
    body = {key: value for key, value in payload.items() if key != "signature"}
    return json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")


def sign_request(payload: Mapping[str, Any], key: str) -> str:
    """Sign a publish request. Only the component that receives the person's answer may do this.

    A hash proves what an artifact is; it says nothing about who approved publishing it. The
    publisher can only tell a human approval from a lead deciding on its own if the request is
    signed by the component that saw the person click - which is the console, not the lead (#260).
    """
    if not key:
        raise McpError(f"{SIGNING_KEY_ENV} is empty, so nothing can be signed")
    return hmac.new(key.encode("utf-8"), _canonical(payload), hashlib.sha256).hexdigest()


def verify_request(payload: Mapping[str, Any], key: str) -> bool:
    """Whether a request carries a signature this key produced."""
    if not key:
        return False
    claimed = str(payload.get("signature") or "")
    if not claimed:
        return False
    return hmac.compare_digest(claimed, sign_request(payload, key))


def request_payload(
    *,
    server: str,
    package: str,
    version: str,
    manifest_sha256: str,
    run_id: str = "",
    agent: str = "lead",
    approved_by: str = "user",
    request_id: str = "",
) -> dict[str, Any]:
    """The body of a publish request, built in one place.

    Two components write requests now - the lead when approval is not required, the console when a
    person clicks - and the publisher reads both. One builder is what keeps them the same shape, so
    a field added here cannot be written by one writer and silently missing from the other.
    """
    rid = request_id or f"{server}-{version}-{uuid.uuid4().hex[:10]}"
    return {
        "request_id": rid,
        # The server's own name, which is what the record and the publisher need: the package
        # name is not a valid server name (`@scope/name` has characters a name may not).
        "server": server,
        "package": package,
        "version": version,
        "manifest_sha256": manifest_sha256,
        "run": run_id,
        "agent": agent,
        "approved_by": approved_by,
        "requested_at": time.time(),
    }


#: The words a front-end accepts as an approval. One set, so the terminal and the page cannot
#: disagree about what "yes" is.
APPROVE_WORDS = frozenset({"y", "yes", "o", "oui"})


def record_approval(
    details: Mapping[str, Any],
    *,
    key: str = "",
    directory: Path | None = None,
    run_id: str = "",
    agent: str = "",
) -> str:
    """Write the signed publish request for an install a person just approved.

    Both front-ends call this: the web console when the person clicks, `orchestra chat` when they
    type `y`. A front-end is the only component that receives the person's answer, so it is the
    only one that can say a human approved - the run itself never holds the key, which is what
    makes "a lead cannot approve a server for itself" a capability it lacks (#260).

    Returns the request id, or an empty string when this is not an MCP install, no key is
    configured, or the mailbox cannot be written. Silence is deliberate: an unsigned request would
    only produce a refusal the person did not cause.
    """
    server = str(details.get("server") or "").strip()
    package = str(details.get("package") or "").strip()
    if not server or not package or not key:
        return ""
    payload = request_payload(
        server=server,
        package=package,
        version=str(details.get("version") or ""),
        manifest_sha256=str(details.get("sha256") or ""),
        run_id=run_id,
        agent=agent,
        # The id the asker will wait on. The lead cannot write a request, so the id has to travel
        # with the question: otherwise it would wait for an outcome keyed by an id nobody used.
        request_id=str(details.get("request_id") or ""),
    )
    payload["signature"] = sign_request(payload, key)
    where = Path(directory) if directory is not None else requests_dir()
    try:
        _write_once(where / f"{payload['request_id']}.json", payload)
    except OSError:
        # A mailbox that cannot be written must not swallow the answer: the lead would wait for
        # an outcome that never comes, and the person would see nothing at all.
        return ""
    return str(payload["request_id"])


def request_publish(
    manifest: Manifest,
    *,
    directory: Path | None = None,
    request_id: str = "",
    run_id: str = "",
    agent: str = "lead",
    approved_by: str = "user",
) -> dict[str, Any]:
    """Ask the publisher to put an approved package in the registry. Does not fetch anything.

    The lead asks; it does not act (#260). Publishing needs a credential the lead must not hold,
    because a lead that could fetch and publish could install a server without anyone approving
    it. What the lead writes here is a request: package, version, the integrity it read, and who
    approved it - and the publisher is the one that checks the bytes against that integrity.
    """
    manifest.validate()
    if not manifest.package:
        raise McpError(f"{manifest.name} names no package, so there is nothing to publish")
    where = Path(directory) if directory is not None else requests_dir()
    # A unique id per request: two approvals in the same millisecond must not collide, or the
    # second request would overwrite the first and one of them would never be answered.
    request = request_payload(
        server=manifest.name,
        package=manifest.package,
        version=manifest.version,
        manifest_sha256=manifest.digest(),
        run_id=run_id,
        agent=agent,
        approved_by=approved_by,
        request_id=request_id,
    )
    _write_once(where / f"{request['request_id']}.json", request)
    return request


def publish_outcome(
    request_id: str, *, directory: Path | None = None
) -> dict[str, Any] | None:
    """What the publisher decided about a request, or None while it has not decided."""
    where = Path(directory) if directory is not None else outcomes_dir()
    path = where / f"{request_id}.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def record_publish_outcome(
    request_id: str,
    *,
    published: bool,
    detail: str = "",
    registry: str = "",
    integrity: str = "",
    dependencies: int = 0,
    directory: Path | None = None,
) -> Path:
    """The publisher's answer: published, or refused with the reason a person can act on."""
    where = Path(directory) if directory is not None else outcomes_dir()
    path = where / f"{request_id}.json"
    _write_once(
        path,
        {
            "request_id": request_id,
            "published": bool(published),
            "detail": detail,
            "registry": registry,
            "integrity": integrity,
            # What an approval actually put in the registry: the server, plus everything npm
            # would fetch to run it. A registry with no uplink cannot install the one without
            # the others, so the person's approval covers all of them (#260).
            "dependencies": int(dependencies),
            "decided_at": time.time(),
        },
    )
    return path


def await_publish(
    request_id: str,
    *,
    directory: Path | None = None,
    timeout_s: float = 120.0,
    poll_s: float = 0.5,
) -> dict[str, Any]:
    """Wait for the publisher, and treat silence as a refusal that says so."""
    deadline = time.monotonic() + timeout_s
    while True:
        outcome = publish_outcome(request_id, directory=directory)
        if outcome is not None:
            if not outcome.get("published"):
                raise McpError(
                    f"the publisher refused {request_id}: "
                    f"{outcome.get('detail') or 'no reason given'}"
                )
            return outcome
        if time.monotonic() >= deadline:
            raise McpError(
                f"the publisher did not answer {request_id} within {int(timeout_s)}s: "
                "nothing was published, so nothing was installed"
            )
        time.sleep(poll_s)


def install(
    manifest: Manifest,
    *,
    install_dir: Path,
    approved: bool,
    approver: str,
    require_approval: bool | None = None,
    agent: str = "user",
    registry: str | None = None,
    get_json: Callable[[str, int], Any] | None = None,
    run: Callable[..., Any] | None = None,
    requests: Path | None = None,
    outcomes: Path | None = None,
    publish_timeout_s: float = 120.0,
    request_id: str = "",
) -> Path:
    """Record an installation. Refuses without approval unless that was turned off.

    When the manifest names a package, the approval asks the publisher to put it in the internal
    registry (#260) and this waits for the answer. The lead never fetches and never publishes: it
    asks, and a refusal - or silence - refuses the install with its reason. An approved server
    that cannot start is worse than an install that did not happen.
    """
    manifest.validate()
    required = approval_required() if require_approval is None else require_approval
    if required and not approved:
        raise McpError(
            f"{manifest.name} was not approved: installs ask by default "
            "(ORCH_MCP_REQUIRE_APPROVAL=0 disables the question and is recorded)"
        )
    fetched: dict[str, Any] = {}
    if manifest.package:
        # The publisher holds the credential; the lead holds the question. `run` and `get_json`
        # are still accepted so a deployment that has no publisher service can pass them, but the
        # default path is the mailbox - and the publisher is what checks the bytes.
        #
        # `request_id` is how the asker correlates: the front-end that received the person's answer
        # signed the request under the id it put in the question, so this waits for that outcome
        # instead of writing a request of its own - which the publisher would refuse, since a
        # request this process writes carries no signature (#260).
        signed = request_id.strip()
        if not signed and os.environ.get(SIGNING_KEY_ENV, "").strip():
            raise McpError(
                f"no signed publish request for {manifest.package}@{manifest.version}: an approval "
                f"comes from the front-end that received the person's answer, and this process "
                f"holds {SIGNING_KEY_ENV}, so writing one here would be an approval it gave itself"
            )
        if not signed:
            request = request_publish(
                manifest, directory=requests, run_id=str(getattr(manifest, "run_id", "") or ""),
                agent=agent, approved_by=approver if approved else "none (approval disabled)",
            )
            signed = str(request["request_id"])
        outcome = await_publish(signed, directory=outcomes, timeout_s=publish_timeout_s)
        fetched = {
            "package": manifest.package,
            "version": manifest.version,
            "integrity": str(outcome.get("integrity") or ""),
            "registry": str(outcome.get("registry") or registry or registry_url()),
            "request_id": signed,
        }
    install_dir.mkdir(parents=True, exist_ok=True)
    record = {
        **manifest.as_dict(),
        "manifest_sha256": manifest.digest(),
        "approved_by": approver if approved else "none (approval disabled)",
        "approval_required": required,
        "installed_by": agent,
        **({"registry": fetched} if fetched else {}),
    }
    target = install_dir / f"{manifest.name}.json"
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(record, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(target)
    return target


def installed(install_dir: Path) -> list[dict[str, Any]]:
    if not install_dir.is_dir():
        return []
    rows: list[dict[str, Any]] = []
    for path in sorted(install_dir.glob("*.json")):
        try:
            rows.append(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            continue
    return rows


def installed_names(install_dir: Path) -> list[str]:
    """The installed servers by their bare name - what contract validation expects."""
    return [str(row["name"]) for row in installed(install_dir) if row.get("name")]


def tool_names(install_dir: Path) -> list[str]:
    """The tools an installed server makes available, as ``mcp:<name>``."""
    return [f"mcp:{name}" for name in installed_names(install_dir)]


def uninstall(install_dir: Path, name: str) -> bool:
    path = install_dir / f"{name}.json"
    if path.is_file():
        path.unlink()
        return True
    return False


PROTOCOL_VERSION = "2024-11-05"
#: A session is a handshake, a listing and a call. More than that is a script, and a
#: script belongs in code.run where it is bounded on purpose.
MAX_REQUESTS = 8


class McpSessionError(McpError):
    """Raised when a server does not answer what a session asked it."""


def _requests(tool: str | None, arguments: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "orchestra", "version": "0.1"},
            },
        },
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    ]
    if tool:
        messages.append(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": tool, "arguments": dict(arguments or {})},
            }
        )
    if len(messages) > MAX_REQUESTS:  # pragma: no cover - three is the maximum today
        raise McpSessionError(f"a session is limited to {MAX_REQUESTS} requests")
    return messages


def _answers(stdout: str) -> dict[int, dict[str, Any]]:
    """JSON-RPC answers by id. Lines that are not answers are ignored, not fatal."""
    found: dict[int, dict[str, Any]] = {}
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if isinstance(message, dict) and isinstance(message.get("id"), int):
            found[message["id"]] = message
    return found


def session(
    name: str,
    *,
    install_dir: Path,
    queue_dir: Path,
    unit_id: str,
    agent: str = "",
    tool: str | None = None,
    arguments: Mapping[str, Any] | None = None,
    timeout_s: int = 60,
    image: str = "orchestra-demo:local",
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Hold a stdio session with a server in a sibling container.

    The container gets the requests on stdin and answers on stdout; the session ends
    when the stream closes. A server that says nothing, or answers something that is
    not JSON-RPC, fails the call instead of hanging: the timeout is the container's.
    """
    from .launcher import ContainerRequest
    from .queue import await_result, submit

    record_path = install_dir / f"{name}.json"
    if not record_path.is_file():
        raise McpError(f"{name} is not installed")
    record = json.loads(record_path.read_text(encoding="utf-8"))
    manifest = Manifest(
        name=str(record["name"]),
        version=str(record.get("version", "0")),
        description=str(record.get("description", "")),
        transport=str(record.get("transport", "stdio")),
        command=str(record["command"]),
        args=[str(a) for a in record.get("args", [])],
        secrets=[str(a) for a in record.get("secrets", [])],
        image=str(record.get("image", "")),
        network=str(record.get("network", "none")),
        package=str(record.get("package", "")),
    )
    manifest.validate()
    if manifest.secrets:
        raise McpError(f"{name} needs {', '.join(manifest.secrets)}; the launcher has no vault yet")

    messages = _requests(tool, arguments)
    request_id = submit(
        queue_dir,
        ContainerRequest(
            unit_id=unit_id,
            argv=[manifest.command, *manifest.args],
            timeout_s=timeout_s,
            network=NETWORK_ROLE_NAME.get(manifest.network, "none"),
            image=manifest.image or image,
            env=_runtime_env(manifest, env),
            unit_path=f"runs/{unit_id}/exec/{name}",
            stdin="".join(json.dumps(message) + "\n" for message in messages),
            # A browser launches Chromium before it answers a call, so the stream stays open
            # for a while after the last message instead of closing at once (#200).
            stdin_linger_s=min(float(timeout_s), 30.0),
            stdin_expect_lines=len(messages),
            # Chromium crashes on the default 64 MB /dev/shm, and the crash reads as a closed
            # browser rather than as a missing mount option (#200).
            shm_size="256m",
        ),
    )
    answer = await_result(queue_dir, request_id, timeout=timeout_s + 60)
    if not answer.get("ok"):
        raise McpError(f"the trigger refused {name}: {answer.get('refused') or answer.get('error')}")
    outcome = answer["outcome"]
    replies = _answers(str(outcome.get("stdout", "")))
    if 1 not in replies:
        # The container's own words, not just its code: a server that exits 127 has told the
        # truth about why on stderr, and dropping it left a code nobody could act on (#200).
        said = " ".join(str(outcome.get("stderr", "")).split())[-600:]
        raise McpSessionError(
            f"{name} did not answer initialize (exit {outcome.get('exit_code')})"
            + (f": {said}" if said else "")
        )
    tools: list[str] = []
    listed = replies.get(2, {}).get("result", {}).get("tools")
    if isinstance(listed, list):
        tools = [str(entry.get("name", "")) for entry in listed if isinstance(entry, dict)]
    result: Any = None
    if tool:
        call = replies.get(3)
        if call is None:
            # Same rule as a server that will not start: the container's own words travel with
            # the failure, and the tools it did list, because a name it does not know is the
            # most likely reason a call goes unanswered (#200).
            said = " ".join(str(outcome.get("stderr", "")).split())[-600:]
            known = ", ".join(tools) or "none"
            raise McpSessionError(
                f"{name} did not answer tools/call for {tool} "
                f"(exit {outcome.get('exit_code')}; it listed: {known})"
                + (f": {said}" if said else "")
            )
        if "error" in call:
            raise McpSessionError(f"{name} refused {tool}: {call['error']}")
        result = call.get("result")
    return {
        "agent": agent,
        "server": name,
        "manifest_sha256": record.get("manifest_sha256", ""),
        "requests": len(messages),
        "tool": tool or "",
        "tools": tools,
        "result": result,
        # Any image the server returned, as data it can be written from (#200, Kevin's second
        # request). A browser answers a screenshot with image content, and a person reading the
        # run should get the file, not a base64 string in a log.
        "images": _images(result),
        "exit_code": int(outcome.get("exit_code", 0)),
        "duration_s": float(outcome.get("duration_s", 0.0)),
        # Kept in the result so a person debugging a server that will not start sees what it
        # said, without needing the job log (#200).
        "stderr": " ".join(str(outcome.get("stderr", "")).split())[-600:],
    }


def _images(result: Any) -> list[dict[str, str]]:
    """The image content of a tool result: mime type and base64 data, nothing else."""
    found: list[dict[str, str]] = []
    if not isinstance(result, dict):
        return found
    content = result.get("content")
    if not isinstance(content, list):
        return found
    for item in content:
        if not isinstance(item, dict) or item.get("type") != "image":
            continue
        data = item.get("data")
        if isinstance(data, str) and data:
            found.append({"mime": str(item.get("mimeType", "image/png")), "data": data})
    return found


def _runtime_env(manifest: Manifest, env: Mapping[str, str] | None) -> dict[str, str]:
    """What the server's container needs beyond the caller's environment.

    A browser server runs as an unprivileged uid with no home of its own, and Chromium
    writes a profile before it opens anything: without a writable HOME it fails with a
    message about a singleton lock rather than about permissions.
    """
    found = dict(env or {})
    if manifest.network != "none":
        # S108 asks about temporary directories; this is the container's own tmpfs, which is
        # the only writable place a browser server has.
        found.setdefault("HOME", "/tmp")  # noqa: S108
    return found


def spawn(
    name: str,
    *,
    install_dir: Path,
    queue_dir: Path,
    unit_id: str,
    agent: str = "",
    timeout_s: int = 60,
    image: str = "orchestra-demo:local",
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Run an installed server in a sibling container, through the same queue.

    An MCP server is code someone else wrote. It gets no privileged path: the
    request goes through the queue like a unit, the trigger validates it, and the
    container has one mount, no socket and no network unless the manifest says
    otherwise (which v1 does not allow).
    """
    from .launcher import ContainerRequest
    from .queue import await_result, submit

    record_path = install_dir / f"{name}.json"
    if not record_path.is_file():
        raise McpError(f"{name} is not installed")
    record = json.loads(record_path.read_text(encoding="utf-8"))
    manifest = Manifest(
        name=str(record["name"]),
        version=str(record.get("version", "0")),
        description=str(record.get("description", "")),
        transport=str(record.get("transport", "stdio")),
        command=str(record["command"]),
        args=[str(a) for a in record.get("args", [])],
        secrets=[str(a) for a in record.get("secrets", [])],
        image=str(record.get("image", "")),
        network=str(record.get("network", "none")),
        package=str(record.get("package", "")),
    )
    manifest.validate()
    if manifest.secrets:
        raise McpError(f"{name} needs {', '.join(manifest.secrets)}; the launcher has no vault yet")

    request_id = submit(
        queue_dir,
        ContainerRequest(
            unit_id=unit_id,
            argv=[manifest.command, *manifest.args],
            timeout_s=timeout_s,
            network=NETWORK_ROLE_NAME.get(manifest.network, "none"),
            image=manifest.image or image,
            env=_runtime_env(manifest, env),
            unit_path=f"runs/{unit_id}/exec/{name}",
        ),
    )
    answer = await_result(queue_dir, request_id, timeout=timeout_s + 60)
    if not answer.get("ok"):
        raise McpError(f"the trigger refused {name}: {answer.get('refused') or answer.get('error')}")
    return {
        "agent": agent,
        "server": name,
        "manifest_sha256": record.get("manifest_sha256", ""),
        **answer["outcome"],
    }
