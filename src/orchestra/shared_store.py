"""The run's shared working area, in the object store, and the grants that bound it.

A run used to hand artefacts from one agent to another through a directory bind-mounted
into every container. This module is the store-side replacement: the shared area of a run
is a prefix in the bucket, and each container reaches it with its own credential, scoped to
the prefixes its contract grants.

That moves the isolation rule from the mount to the credential, and the difference is worth
stating where the code lives: a mount a unit does not have cannot be reached at all, while a
credential reaches every prefix it names until it is revoked. So a grant is per agent, narrow
by construction, and built from the contract rather than typed by hand:

* a unit writes under ``runs/<run>/units/<unit>/`` and reads the shared area plus the unit
  prefixes its inputs name;
* the lead writes and reads the whole run;
* the console reads the bucket and writes nothing;
* exactly one identity, the orchestrator's own, carries ``Admin``: it creates the bucket and
  mints the others. A unit never has it, so a unit cannot widen its own grant.

The policy document below is SeaweedFS's identities file (``-s3.config``), whose actions take
a bucket-relative prefix: ``Read:pages/runs/run-1/shared/*``. Prefix scoping there is what
makes a per-agent credential meaningful, so the shape is asserted in the tests.
"""

from __future__ import annotations

import hashlib
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .publish import PublishError, S3Client, S3Config
from .sandbox import QuotaExceeded, _clean

SHARED = "shared"
# The bucket the conversation's attachments live in: a file a person shares in a chat is put
# here by the console, and the run's lead reads it back. Separate from the pages bucket because
# the credential that may write one must not write the other.
ATTACHMENTS = "attachments"


class SharedStoreUnavailable(PublishError):
    """Raised when a run asks for the shared area and no store is configured."""


def run_prefix(run_id: str) -> str:
    return f"runs/{_clean(run_id)}/"


def shared_prefix(run_id: str) -> str:
    return f"{run_prefix(run_id)}{SHARED}/"


def unit_prefix(run_id: str, unit_id: str) -> str:
    return f"{run_prefix(run_id)}units/{_clean(unit_id)}/"


def key(run_id: str, area: str, relative: str) -> str:
    """The object key for one file: ``runs/<run>/<area>/<relative>``, cleaned."""
    return f"{run_prefix(run_id)}{_clean(area)}/{_clean(relative)}"


def _list_action(bucket: str, prefix: str) -> str:
    """The action that lists one prefix, or the whole bucket when the prefix is empty."""
    return f"List:{bucket}" if not prefix else f"List:{bucket}/{prefix}"


@dataclass(frozen=True)
class Grant:
    """What one credential may touch: prefixes, relative to the bucket, ending in ``/``."""

    write: tuple[str, ...] = ()
    read: tuple[str, ...] = ()
    # Bucket administration: creating the bucket, and the IAM calls that mint a narrower
    # credential. The orchestrator holds it and nobody else: a unit that could mint would
    # be a unit that writes outside its own grant.
    admin: bool = False
    # Raw store actions that are not a bucket prefix. The vector API authorises "s3vectors:*"
    # on its own, so a credential for memory carries exactly that and no page access.
    extra: tuple[str, ...] = ()

    def actions(self, bucket: str) -> list[str]:
        actions: list[str] = list(self.extra)
        if self.admin:
            # Bare, not "Admin:<bucket>": the store reserves the cluster-wide Admin action for
            # the IAM calls that mint a credential, and a bucket-scoped Admin is refused there
            # (the real store answered 403 on CreateUser with "Admin:pages"). So the
            # orchestrator's identity administers the store, which is exactly why its key
            # lives in the orchestrator and nowhere else.
            # Bare, and scoped to the store's own "admin" bucket: the cluster-wide action is
            # what an environment credential gets, and the bucket-scoped form is what the
            # policy engine accepts for the IAM calls. Both, because which one authorises
            # CreateUser is the store's business, not ours - and neither is granted to a unit.
            actions.append("Admin")
            actions.append("Admin:admin")
        for prefix in self.read:
            actions.append(f"Read:{bucket}/{prefix}*")
            actions.append(_list_action(bucket, prefix))
        for prefix in self.write:
            actions.append(f"Write:{bucket}/{prefix}*")
            actions.append(_list_action(bucket, prefix))
        return actions


@dataclass(frozen=True)
class Identity:
    """One agent's credential and what it may reach. The secret never prints itself."""

    name: str
    access_key: str
    secret_key: str = field(repr=False)
    grant: Grant = Grant()
    # The bucket this identity's actions name. Empty means the document's own bucket, which is
    # the pages bucket for every credential minted before attachments existed.
    bucket: str = ""

    def as_json(self, bucket: str) -> dict[str, object]:
        return {
            "name": self.name,
            "credentials": [{"accessKey": self.access_key, "secretKey": self.secret_key}],
            "actions": self.grant.actions(self.bucket or bucket),
        }


def unit_grant(run_id: str, unit_id: str, inputs: list[str]) -> Grant:
    """A unit writes its own prefix and the shared area, and reads what its inputs name.

    The shared area is written by units - it exists for the artefacts one unit produces and
    another reads - so a grant that only let them read it would be a grant no real unit could
    work with. The real store proved that: the first version of this function granted reading
    the shared area and writing only the unit's own prefix, and the job answered 403 on the
    first artefact a unit tried to publish for its siblings.

    A unit reads back what it wrote - the store answered 403 on a unit's own artefact when the
    grant left its own prefix out of the read set - and it reads the artefacts of exactly the
    units its contract declared as inputs, not the whole run and not a path from a payload.
    """
    reads = [shared_prefix(run_id), unit_prefix(run_id, unit_id)]
    for other in inputs:
        prefix = unit_prefix(run_id, other)
        if prefix not in reads and prefix != unit_prefix(run_id, unit_id):
            reads.append(prefix)
    return Grant(write=(unit_prefix(run_id, unit_id), shared_prefix(run_id)), read=tuple(reads))


def lead_grant(run_id: str) -> Grant:
    return Grant(write=(run_prefix(run_id),), read=(run_prefix(run_id),))


def console_grant(run_id: str) -> Grant:
    return Grant(write=(), read=(run_prefix(run_id),))


def bucket_grants() -> tuple[Grant, Grant]:
    """The two credentials the stack itself holds: the orchestrator's, and the console's.

    Both are bucket-wide, and for different reasons. The orchestrator publishes a page for
    every run and creates the bucket on the first publish, so it writes, reads and
    administers. The console serves whichever run the person opens, so it reads the bucket
    and nothing else - the point of the pair is that the process serving pages to a browser
    cannot overwrite one.

    Returning the two together keeps them in one place: a test asserts the console grant
    carries no write and no admin, which is the property that makes the pair worth having.
    """
    orchestrator = Grant(write=("",), read=("",), admin=True)
    console = Grant(read=("",))
    return orchestrator, console


def memory_grant() -> Grant:
    """The credential long-term memory holds: the vector API, and not one page.

    It is separate from the orchestrator's on purpose. The orchestrator administers the
    store and mints credentials, and memory only needs to put vectors in an index and ask
    for the nearest ones, so it gets `s3vectors:*` and no `Admin`: it holds no page grant,
    and the real store refuses an object write with this credential.
    """
    return Grant(extra=("s3vectors:*",))


def attachments_grants() -> tuple[Grant, Grant]:
    """The pair for the attachments bucket: the console writes and reads, the orchestrator reads.

    A third and fourth credential rather than two more prefixes on the page pair, because the
    page pair's promise is that the process serving pages cannot overwrite one. Folding the
    attachments into the console's page credential would hand that process a write again, and
    folding them into the orchestrator's would give the process that publishes pages a reason
    to hold a bucket a person fills. So the console's attachments credential can write the
    attachments and not one page, and the orchestrator's can read an attachment and not change
    it: a file a person shared reaches the run as it was shared.
    """
    orchestrator = Grant(read=("",))
    console = Grant(write=("",), read=("",))
    return orchestrator, console


def identities_from_env(environ: Mapping[str, str]) -> tuple[list[Identity], list[str], str]:
    """The identities file the store starts from, built from the environment.

    Returns the identities, the variables that are missing, and a refusal - at most one of the
    last two is ever non-empty. Both writers of this document (the container entrypoint and
    `orchestra store-identities`) call this, because two copies of a credential policy drift:
    the entrypoint once knew two identities while the command knew three, and a stack built
    from it had no vector credential at all.

    The pairs are required rather than optional: an attachment a person shared in a chat is
    part of the conversation, so a stack that cannot store one should say which value it is
    missing at start-up instead of refusing an upload later.
    """

    def value(name: str) -> str:
        return str(environ.get(name, "")).strip()

    bucket = value("ORCH_S3_BUCKET") or "pages"
    attachments = value("ORCH_S3_ATTACHMENTS_BUCKET") or ATTACHMENTS
    pages_orchestrator, pages_console = bucket_grants()
    attachments_orchestrator, attachments_console = attachments_grants()
    wanted = [
        ("orchestra", "ORCH_S3_ACCESS_KEY", "ORCH_S3_SECRET_KEY", bucket, pages_orchestrator),
        ("console", "ORCH_S3_CONSOLE_ACCESS_KEY", "ORCH_S3_CONSOLE_SECRET_KEY", bucket, pages_console),
        (
            "orchestra-attachments",
            "ORCH_S3_ATTACHMENTS_ACCESS_KEY",
            "ORCH_S3_ATTACHMENTS_SECRET_KEY",
            attachments,
            attachments_orchestrator,
        ),
        (
            "console-attachments",
            "ORCH_S3_ATTACHMENTS_CONSOLE_ACCESS_KEY",
            "ORCH_S3_ATTACHMENTS_CONSOLE_SECRET_KEY",
            attachments,
            attachments_console,
        ),
    ]
    identities: list[Identity] = []
    missing: list[str] = []
    for name, access_var, secret_var, identity_bucket, grant in wanted:
        access = value(access_var)
        secret = value(secret_var)
        if not access or not secret:
            missing.append(access_var if not access else secret_var)
            continue
        identities.append(Identity(name, access, secret, grant, identity_bucket))
    # Memory's credential stays optional: without a pair the store simply has no identity for
    # the vector API, and semantic memory is off. Half a pair is a mistake worth refusing.
    memory_access = value("ORCH_S3_MEMORY_ACCESS_KEY")
    memory_secret = value("ORCH_S3_MEMORY_SECRET_KEY")
    if bool(memory_access) != bool(memory_secret):
        missing.append("ORCH_S3_MEMORY_SECRET_KEY" if memory_access else "ORCH_S3_MEMORY_ACCESS_KEY")
    if memory_access:
        identities.append(Identity("memory", memory_access, memory_secret, memory_grant()))
    if missing:
        return identities, missing, ""
    if attachments == bucket:
        return [], [], (
            "the attachments bucket is the pages bucket: the console's attachments credential "
            "would write the pages. Give the attachments their own bucket."
        )
    keys = [identity.access_key for identity in identities]
    if len(set(keys)) != len(keys):
        return [], [], (
            "two identities share an access key (the console would be able to write, or memory "
            "could administer the store). Give each its own pair."
        )
    return identities, [], ""


def identities_document(identities: list[Identity], bucket: str) -> dict[str, object]:
    """The ``-s3.config`` file: one identity per credential, each with its own prefixes."""
    return {"identities": [identity.as_json(bucket) for identity in identities]}


class SharedArea:
    """Read and write a run's shared area through the store, within the write quota."""

    def __init__(self, client: S3Client, run_id: str, *, quota_bytes: int,
                 used_bytes: int = 0) -> None:
        self.client = client
        self.run_id = run_id
        self.quota_bytes = quota_bytes
        self.used_bytes = used_bytes

    def key(self, relative: str) -> str:
        return key(self.run_id, SHARED, relative)

    def write(self, relative: str, data: bytes, *, content_type: str = "application/octet-stream") -> str:
        """Write one file, refusing it when the run's quota would be exceeded.

        The quota is enforced here, where the write happens, so a container cannot reach the
        store around it: the credential it holds names a prefix, and this is the only path the
        orchestrator offers into that prefix.
        """
        if self.used_bytes + len(data) > self.quota_bytes:
            raise QuotaExceeded(
                f"the run's write quota is {self.quota_bytes} bytes and "
                f"{self.used_bytes} are written; {len(data)} more does not fit"
            )
        object_key = self.key(relative)
        self.client.put(object_key, data, content_type=content_type)
        self.used_bytes += len(data)
        return object_key

    def read(self, relative: str) -> bytes:
        return self.client.get(self.key(relative))

    def names(self, prefix: str = "") -> list[str]:
        """What is in the shared area, relative to it: what a unit or the lead asks first."""
        root = f"{shared_prefix(self.run_id)}{_clean(prefix)}" if prefix else shared_prefix(self.run_id)
        if not root.endswith("/"):
            root += "/"
        return [key[len(root):] for key in self.client.list_prefix(root)]

    def exists(self, relative: str) -> bool:
        """Whether a key is there, asked of the store rather than guessed from a listing."""
        object_key = self.key(relative)
        try:
            self.client.get(object_key)
        except PublishError:
            return False
        return True

    def bytes_left(self) -> int:
        return max(0, self.quota_bytes - self.used_bytes)


def area_from_env(client: S3Client | None, run_id: str, *, quota_bytes: int) -> SharedArea:
    """The shared area of a run, or a named failure when no store is configured.

    A silent fallback to a local directory would put artefacts on a disk no other container
    can see, and the run would look like it worked. It fails instead, and says why.
    """
    if client is None:
        raise SharedStoreUnavailable(
            "the shared area lives in the object store and no store is configured: set "
            "ORCH_S3_URL, ORCH_S3_ACCESS_KEY and ORCH_S3_SECRET_KEY, and start the store"
        )
    return SharedArea(client, run_id, quota_bytes=quota_bytes)


# -- minting a credential at run time ----------------------------------------
#
# The identities file is read when the store starts, so a credential that only exists for one
# run cannot come from it. SeaweedFS serves the IAM API on the S3 port, which is what lets the
# orchestrator - holding the deployment's admin credential from .env - mint a per-unit
# credential at the start of a run and hand it to exactly one container.

IAM_VERSION = "2010-05-08"


class CredentialError(PublishError):
    """Raised when the store will not mint or revoke a credential."""


def describe_refusal(exc: urllib.error.HTTPError, *, limit: int = 400) -> str:
    """The store's own answer to a refused call: HTTP status, error code and message.

    SeaweedFS answers an S3 or IAM refusal with an XML body carrying `<Code>` and `<Message>`;
    a proxy or a wrong endpoint may answer something else entirely. Both are worth keeping, so
    the reader can tell "not allowed" from "signed wrong" from "not an S3 endpoint" without
    running the job again.
    """
    status = f"HTTP {exc.code}"
    try:
        body = exc.read().decode("utf-8", "replace")
    except (OSError, ValueError):  # pragma: no cover - the body is already gone
        return status
    code = re.search(r"<Code>([^<]{1,120})</Code>", body)
    message = re.search(r"<Message>([^<]{1,300})</Message>", body)
    if code or message:
        parts = [part for part in (code.group(1) if code else "", message.group(1) if message else "") if part]
        return f"{status} {' '.join(parts)}".strip()
    text = " ".join(body.split())[:limit]
    return f"{status} {text}".strip() if text else status


def policy_document(grant: Grant, bucket: str) -> str:
    """The AWS-shaped policy for one grant, scoped to its prefixes.

    Object actions name the objects under a prefix; ``s3:ListBucket`` names the bucket with the
    prefix as a condition, which is how S3 expresses "list this folder" and nothing else.
    """
    statements: list[dict[str, object]] = []
    read_arns = [f"arn:aws:s3:::{bucket}/{prefix}*" for prefix in grant.read]
    write_arns = [f"arn:aws:s3:::{bucket}/{prefix}*" for prefix in grant.write]
    if read_arns:
        statements.append({"Effect": "Allow", "Action": ["s3:GetObject"], "Resource": read_arns})
    if write_arns:
        statements.append({"Effect": "Allow", "Action": ["s3:PutObject"], "Resource": write_arns})
    for prefix in sorted({*grant.read, *grant.write}):
        statements.append({
            "Effect": "Allow",
            "Action": ["s3:ListBucket"],
            "Resource": [f"arn:aws:s3:::{bucket}"],
            "Condition": {"StringLike": {"s3:prefix": [f"{prefix}*"]}},
        })
    return json.dumps({"Version": "2012-10-17", "Statement": statements}, sort_keys=True)


@dataclass(frozen=True)
class Credential:
    """One minted credential. The secret never prints itself."""

    name: str
    access_key: str
    secret_key: str = field(repr=False)


class IamAdmin:
    """Mint and revoke per-unit credentials through the store's IAM API.

    Every call is signed with the deployment's admin credential: an application credential that
    could mint tokens would be able to grant itself any prefix, so the right to mint stays with
    the orchestrator and the credential it hands out can only be used.
    """

    def __init__(self, config: S3Config, opener: Callable[..., Any] | None = None,
                 now: Callable[[], datetime] | None = None) -> None:
        self.config = config
        self._open = opener or urllib.request.urlopen
        self._now = now or (lambda: datetime.now(timezone.utc))

    def _call(self, action: str, params: dict[str, str]) -> str:
        body = urllib.parse.urlencode({"Action": action, "Version": IAM_VERSION, **params}).encode()
        payload_hash = hashlib.sha256(body).hexdigest()
        stamp = self._now()
        amz_date = stamp.strftime("%Y%m%dT%H%M%SZ")
        date = stamp.strftime("%Y%m%d")
        url = f"{self.config.endpoint}/"
        request = urllib.request.Request(url, data=body, method="POST")  # noqa: S310
        request.add_header("Content-Type", "application/x-www-form-urlencoded; charset=utf-8")
        request.add_header("x-amz-content-sha256", payload_hash)
        request.add_header("x-amz-date", amz_date)
        signer = S3Client(self.config, opener=self._open, now=self._now)
        request.add_header("Authorization", signer._authorization_for(  # noqa: SLF001
            "POST", "/", payload_hash, amz_date, date, service="iam"))
        try:
            with self._open(request, timeout=self.config.timeout_s) as response:
                return response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            # The store answers a refusal in its own words - an S3 error code and a message -
            # and reporting only "HTTP 403" cost weeks of guessing at the wrong cause (#162).
            # The body is read here and carried into the error, bounded: it is a diagnostic,
            # not a document.
            raise CredentialError(f"the store refused {action}: {describe_refusal(exc)}") from None
        except (urllib.error.URLError, OSError) as exc:
            raise CredentialError(f"the store did not answer {action}: {exc}") from None

    def create_user(self, name: str) -> None:
        self._call("CreateUser", {"UserName": name})

    def create_access_key(self, name: str) -> Credential:
        body = self._call("CreateAccessKey", {"UserName": name})
        access = re.search(r"<AccessKeyId>([^<]+)</AccessKeyId>", body)
        secret = re.search(r"<SecretAccessKey>([^<]+)</SecretAccessKey>", body)
        if not access or not secret:
            raise CredentialError(f"the store minted no access key for {name}")
        return Credential(name, access.group(1), secret.group(1))

    def put_user_policy(self, name: str, document: str) -> None:
        self._call("PutUserPolicy", {
            "UserName": name,
            "PolicyName": "shared-area",
            "PolicyDocument": document,
        })

    def mint(self, name: str, grant: Grant, bucket: str) -> Credential:
        """A credential for one agent: create, scope, then hand out the key.

        The first step tolerates a user that already exists (#330). The supervisor retries a
        mint that failed - a store whose container is up but whose gateway is not yet listening
        answers one call and drops the next - and a retry starts with a user the failed attempt
        created. Refusing that would make the retry loop unable to ever succeed, and would
        report it as "the store did not answer", which is the opposite of what happened.

        Only that one refusal is tolerated. Nothing is deleted on the way: a key handed to a
        live unit has to keep working, and a key created by an attempt that failed before
        returning was never handed to anyone.
        """
        try:
            self.create_user(name)
        except CredentialError as exc:
            if not _already_exists(exc):
                raise
        credential = self.create_access_key(name)
        self.put_user_policy(name, policy_document(grant, bucket))
        return credential

    def revoke(self, name: str) -> list[str]:
        """Take a credential back: its keys, its policy, then the user (#159).

        Idempotent on purpose. A sweep runs over a ledger that may name credentials a previous
        sweep already removed, and a revocation that failed because it had already happened
        would make the sweep unable to finish. The store is asked what keys the user has rather
        than trusted to remember: the key we minted is one of them, and any other was minted by
        something else that used the same name.

        Returns what was done, for the run to record; an unknown user returns nothing rather
        than raising, and a real refusal still raises.
        """
        done: list[str] = []
        keys = self._access_keys(name)
        for key in keys:
            self._call("DeleteAccessKey", {"UserName": name, "AccessKeyId": key})
            done.append(f"key {key}")
        for policy in self._user_policies(name):
            self._call("DeleteUserPolicy", {"UserName": name, "PolicyName": policy})
            done.append(f"policy {policy}")
        if self._user_exists(name):
            self._call("DeleteUser", {"UserName": name})
            done.append("user")
        return done

    def _access_keys(self, name: str) -> list[str]:
        """The access keys the store holds for a user, or none when it holds no such user."""
        try:
            body = self._call("ListAccessKeys", {"UserName": name})
        except CredentialError as exc:
            if _unknown_user(exc):
                return []
            raise
        return re.findall(r"<AccessKeyId>([^<]+)</AccessKeyId>", body)

    def _user_policies(self, name: str) -> list[str]:
        try:
            body = self._call("ListUserPolicies", {"UserName": name})
        except CredentialError as exc:
            if _unknown_user(exc):
                return []
            raise
        return re.findall(r"<member>([^<]+)</member>", body) or re.findall(r"<PolicyName>([^<]+)</PolicyName>", body)

    def _user_exists(self, name: str) -> bool:
        try:
            self._call("GetUser", {"UserName": name})
        except CredentialError as exc:
            if _unknown_user(exc):
                return False
            raise
        return True


def _already_exists(exc: CredentialError) -> bool:
    """Whether the store said the user is already there, as opposed to refusing the call."""
    text = str(exc)
    return "EntityAlreadyExists" in text or "already exists" in text.lower()


def _unknown_user(exc: CredentialError) -> bool:
    """Whether the store said the user is not there, as opposed to refusing the call."""
    text = str(exc)
    return "NoSuchEntity" in text or "not found" in text.lower()


#: What a run minted, so the set is knowable without asking the store (#159).
CREDENTIALS_FILE = "credentials.json"


def ledger_path(workspace: Path, run_id: str) -> Path:
    return Path(workspace) / "runs" / _clean(run_id) / CREDENTIALS_FILE


def record_credential(workspace: Path, run_id: str, *, name: str, unit_id: str, access_key: str) -> None:
    """Write down one minted credential, before it is handed to anybody.

    Recorded first on purpose: a credential nobody wrote down is a credential nobody can
    revoke, and the run that mints it is the only one that knows it exists.
    """
    path = ledger_path(workspace, run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    entries = credentials_for(workspace, run_id)
    entries = [entry for entry in entries if entry.get("name") != name]
    entries.append(
        {
            "name": name,
            "unit": unit_id,
            "access_key": access_key,
            "minted_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
    )
    _write_ledger(path, entries)


def credentials_for(workspace: Path, run_id: str) -> list[dict[str, str]]:
    """What this run minted and has not revoked yet."""
    path = ledger_path(workspace, run_id)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    entries = data.get("credentials") if isinstance(data, dict) else None
    return [entry for entry in entries or [] if isinstance(entry, dict) and entry.get("name")]


def forget_credential(workspace: Path, run_id: str, name: str) -> None:
    """Drop one entry once it is revoked: the ledger is what is still live, not a history."""
    path = ledger_path(workspace, run_id)
    entries = [entry for entry in credentials_for(workspace, run_id) if entry.get("name") != name]
    _write_ledger(path, entries)


def _write_ledger(path: Path, entries: list[dict[str, str]]) -> None:
    temp = path.with_suffix(".json.tmp")
    temp.write_text(json.dumps({"credentials": entries}, indent=2), encoding="utf-8")
    temp.replace(path)


def sweep(admin: IamAdmin, workspace: Path, run_id: str) -> dict[str, Any]:
    """Revoke everything the ledger still lists for a run, and say what was done (#159).

    Safe to run more than once, and safe to run after a run was killed: a credential already
    gone is not an error, and one the store refuses is reported rather than raised, so a sweep
    that meets a broken entry still cleans up the rest.
    """
    done: dict[str, list[str]] = {}
    refused: dict[str, str] = {}
    for entry in credentials_for(workspace, run_id):
        name = str(entry.get("name", ""))
        try:
            actions = admin.revoke(name)
        except CredentialError as exc:
            refused[name] = str(exc)
            continue
        forget_credential(workspace, run_id, name)
        done[name] = actions
    return {"revoked": done, "refused": refused}


def unit_env(run_id: str, unit_id: str, credential: Credential,
             config: S3Config) -> tuple[dict[str, str], dict[str, str]]:
    """What one container is told about the store: plain environment, and the secret part.

    The credential's key and secret come back separately because they must not reach the
    container's argv. The prefixes are not secrets and are given plainly, so a unit can say
    where it is writing without being able to widen it: the credential decides, not the name.
    """
    plain = {
        "ORCH_S3_URL": config.endpoint,
        "ORCH_S3_BUCKET": config.bucket,
        "ORCH_SHARED_PREFIX": shared_prefix(run_id),
        "ORCH_SHARED_WRITE_PREFIX": unit_prefix(run_id, unit_id),
    }
    secret = {
        "ORCH_S3_ACCESS_KEY": credential.access_key,
        "ORCH_S3_SECRET_KEY": credential.secret_key,
    }
    return plain, secret
