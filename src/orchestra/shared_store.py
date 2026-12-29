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
* the console reads the run and writes nothing.

The policy document below is SeaweedFS's identities file (``-s3.config``), whose actions take
a bucket-relative prefix: ``Read:pages/runs/run-1/shared/*``. Prefix scoping there is what
makes a per-agent credential meaningful, so the shape is asserted in the tests.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .publish import PublishError, S3Client
from .sandbox import QuotaExceeded, _clean

SHARED = "shared"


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


@dataclass(frozen=True)
class Grant:
    """What one credential may touch: prefixes, relative to the bucket, ending in ``/``."""

    write: tuple[str, ...] = ()
    read: tuple[str, ...] = ()

    def actions(self, bucket: str) -> list[str]:
        actions: list[str] = []
        for prefix in self.read:
            actions.append(f"Read:{bucket}/{prefix}*")
            actions.append(f"List:{bucket}/{prefix}")
        for prefix in self.write:
            actions.append(f"Write:{bucket}/{prefix}*")
            actions.append(f"List:{bucket}/{prefix}")
        return actions


@dataclass(frozen=True)
class Identity:
    """One agent's credential and what it may reach. The secret never prints itself."""

    name: str
    access_key: str
    secret_key: str = field(repr=False)
    grant: Grant = Grant()

    def as_json(self, bucket: str) -> dict[str, object]:
        return {
            "name": self.name,
            "credentials": [{"accessKey": self.access_key, "secretKey": self.secret_key}],
            "actions": self.grant.actions(bucket),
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
