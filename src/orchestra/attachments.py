"""A file a person shares in a chat: what the console takes, and where it puts it (#372).

The console is the only part of the stack a person's browser reaches, so it is the part that
receives the bytes. It writes them to the attachments bucket with its own credential - the one
that reaches that bucket and no page - and then says so in the conversation, so the run's lead
can fetch the object into the run's inputs.

Two rules live here rather than in the request handler, because both are promises the console
makes and both are worth a test of their own:

* **a refusal names the limit.** "That file is too large" leaves a person guessing. Every
  refusal says which rule it hit and what the rule is: the size it got and the size allowed,
  the type it got and the types taken.
* **the name is not a path.** A shared file keeps a name a person recognises, and that name is
  never used to build a path: the key is the run, an id the console mints, and a cleaned name.
  A file called ``../../etc/passwd`` is stored as ``passwd``.

The object key is ``<run id>/<attachment id>-<clean name>`` in the attachments bucket: the run
id first, so everything a run was given can be listed and deleted together when the run ends.
"""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass
from pathlib import Path

from .publish import PublishError, S3Client, S3Config

#: The largest file the console takes. A chat is not a file transfer: a video, a database dump
#: or an archive belongs somewhere else, and the console says so with the size it saw.
MAX_BYTES = 10 * 1024 * 1024

#: What the console takes, by content type. An image is shown in the conversation as an image;
#: everything else is shown as a file with its name and size. The list is deliberately short:
#: a refusal is cheap, and a type nobody thought about is better refused than rendered.
ACCEPTED: dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "application/pdf": ".pdf",
    "text/plain": ".txt",
    "text/markdown": ".md",
    "text/csv": ".csv",
    "application/json": ".json",
}

#: Long enough for a name a person recognises, short enough to stay readable in a key.
MAX_NAME = 80

_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")


class AttachmentRefused(Exception):
    """A file the console will not take. The message is the sentence a person reads."""


@dataclass(frozen=True)
class Attachment:
    """One shared file: where it is, and what the conversation shows about it."""

    key: str
    name: str
    size: int
    content_type: str

    @property
    def is_image(self) -> bool:
        return self.content_type.startswith("image/")

    def as_dict(self) -> dict[str, object]:
        return {"key": self.key, "name": self.name, "size": self.size,
                "content_type": self.content_type}


def human_size(size: int) -> str:
    """A size a person can read: ``12.3 MB``, ``812 bytes``."""
    if size < 1024:
        return f"{size} bytes"
    value = float(size)
    for unit in ("KB", "MB", "GB"):
        value /= 1024.0
        if value < 1024 or unit == "GB":
            return f"{value:.1f} {unit}"
    return f"{size} bytes"


def safe_name(name: str) -> str:
    """The name a shared file keeps, with anything that could be a path removed.

    A browser sends the name as the person's disk knows it, which may carry a directory from
    another platform (``C:\\Users\\me\\shot.png``). Only the last segment is kept, everything
    outside ``A-Z a-z 0-9 . _ -`` becomes a dash, and a name that ends up empty becomes
    ``file``. The extension is kept: it is what tells a person what they are looking at.
    """
    base = str(name or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    cleaned = _UNSAFE.sub("-", base).strip("-.")
    if not cleaned:
        return "file"
    if len(cleaned) > MAX_NAME:
        stem, dot, suffix = cleaned.rpartition(".")
        if dot and 0 < len(suffix) <= 8:
            keep = MAX_NAME - len(suffix) - 1
            cleaned = f"{stem[:keep]}.{suffix}"
        else:
            cleaned = cleaned[:MAX_NAME]
    return cleaned


def check(name: str, content_type: str, size: int) -> None:
    """Refuse what the console does not take, in words that say which limit was hit.

    Raises :class:`AttachmentRefused`; returns None when the file is acceptable.
    """
    kind = (content_type or "").split(";", 1)[0].strip().lower()
    if size <= 0:
        raise AttachmentRefused("that file is empty; there is nothing to share")
    if size > MAX_BYTES:
        raise AttachmentRefused(
            f"that file is {human_size(size)}; a shared file is at most {human_size(MAX_BYTES)}"
        )
    if kind not in ACCEPTED:
        taken = "images (PNG, JPEG, GIF, WebP), PDF, text, Markdown, CSV and JSON"
        shown = kind or "no content type"
        raise AttachmentRefused(f"the console does not take {shown}; it takes {taken}")


def key_for(run_id: str, attachment_id: str, name: str) -> str:
    """Where one shared file lives in the attachments bucket.

    The run id is the prefix and the id is the console's, so two files shared under the same
    name do not overwrite each other, and a name can never steer the key outside the run.
    """
    run = _UNSAFE.sub("-", str(run_id or "")).strip("-.") or "run"
    return f"{run}/{attachment_id}-{safe_name(name)}"


class AttachmentStore:
    """The attachments bucket, reached with the console's own write-and-read credential."""

    def __init__(self, client: S3Client) -> None:
        self.client = client

    @classmethod
    def from_env(cls, env: dict[str, str]) -> AttachmentStore | None:
        """The store the environment configures, or None when the stack has no attachments.

        The console holds its own pair here (``ORCH_S3_ATTACHMENTS_*``), never the page pair:
        a page is something this process must not be able to replace, and a shared file is
        something it must be able to write. Half a pair is a mistake worth naming at start-up
        rather than at the first upload.
        """
        endpoint = str(env.get("ORCH_S3_URL", "")).strip()
        access = str(env.get("ORCH_S3_ATTACHMENTS_ACCESS_KEY", "")).strip()
        secret = str(env.get("ORCH_S3_ATTACHMENTS_SECRET_KEY", "")).strip()
        if not access and not secret:
            return None
        if not access or not secret:
            missing = "ORCH_S3_ATTACHMENTS_ACCESS_KEY" if not access else "ORCH_S3_ATTACHMENTS_SECRET_KEY"
            raise PublishError(f"attachments: {missing} is empty")
        if not endpoint:
            raise PublishError("attachments: ORCH_S3_URL is empty")
        config = S3Config(
            endpoint=endpoint.rstrip("/"),
            access_key=access,
            secret_key=secret,
            bucket=str(env.get("ORCH_S3_ATTACHMENTS_BUCKET", "")).strip() or "attachments",
            region=str(env.get("ORCH_S3_REGION", "")).strip() or "us-east-1",
        )
        return cls(S3Client(config))

    def fetch(self, key: str) -> bytes:
        """The bytes of one shared file. Read-only: this credential cannot change one."""
        return self.client.get(key)

    def store(self, run_id: str, name: str, content_type: str, data: bytes) -> Attachment:
        """Check one file and put it in the bucket. Refuses before it writes anything."""
        kind = (content_type or "").split(";", 1)[0].strip().lower()
        check(name, kind, len(data))
        attachment_id = secrets.token_hex(6)
        attachment = Attachment(
            key=key_for(run_id, attachment_id, name),
            name=safe_name(name),
            size=len(data),
            content_type=kind,
        )
        self.client.put(attachment.key, data, content_type=kind)
        return attachment


def take_attachment(
    store: AttachmentStore,
    run_id: str,
    key: str,
    name: str,
    size: int,
    target_dir: Path,
) -> Path:
    """Bring one shared file into a run, and refuse what does not belong to it (#372).

    The lead calls this when the console says a person attached something. Three rules, and the
    first is the one that matters: the key has to belong to *this* run. The console is the only
    sender and it builds the key itself, but a run that trusted a key from a message could be
    handed another run's prefix, and reading another run's files is exactly what the per-run
    prefixes exist to prevent.

    The size is checked against what was announced, because a file that changed between the
    message and the fetch is not the file the person shared. The name is cleaned again here: the
    console cleaned it, and a path built from a message is a path built from data.
    """
    prefix = f"{_UNSAFE.sub('-', str(run_id or '')).strip('-.' ) or 'run'}/"
    if not str(key).startswith(prefix):
        raise AttachmentRefused(
            f"the attachment {key!r} is not under this run's prefix ({prefix}); a run does not "
            "read another run's files"
        )
    return _take(store, key, name, size, target_dir)


#: Where a file attached to a request that has not started waits for its run (#415).
PENDING = "pending"


def take_pending(
    store: AttachmentStore,
    key: str,
    name: str,
    size: int,
    target_dir: Path,
) -> Path:
    """Bring a file attached before the run existed into its inputs (#415).

    A person can attach a file to the request that starts a run, and there is no run id to key
    it under until the supervisor mints one, so the console stashes it under ``pending/``. The
    prefix is checked for the same reason the run prefix is: a key that is not under ``pending/``
    belongs to a run, and a run does not read another run's files.
    """
    if not str(key).startswith(f"{PENDING}/"):
        raise AttachmentRefused(
            f"the attachment {key!r} is not under {PENDING}/; only a file attached to a request "
            "that has not started can be taken this way"
        )
    return _take(store, key, name, size, target_dir)


def _take(
    store: AttachmentStore,
    key: str,
    name: str,
    size: int,
    target_dir: Path,
) -> Path:
    """Fetch one announced file into a run's inputs, refusing what does not match."""
    data = store.fetch(key)
    if size and len(data) != size:
        raise AttachmentRefused(
            f"the attachment arrived as {human_size(len(data))} but was announced as "
            f"{human_size(size)}"
        )
    target_dir = Path(target_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / safe_name(str(key).rsplit("/", 1)[-1] or name)
    if target.exists():
        # Never overwrite: two files shared under one name are two files.
        stem, dot, suffix = target.name.rpartition(".")
        for index in range(2, 100):
            candidate = target_dir / (f"{stem}-{index}.{suffix}" if dot else f"{target.name}-{index}")
            if not candidate.exists():
                target = candidate
                break
    target.write_bytes(data)
    return target
