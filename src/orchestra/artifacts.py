"""Artifact store: deliverables live on disk, the lead only sees references.

Passing heavy results through files instead of the orchestrator's context is one of
the few multi-agent rules that everyone agrees on.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .sandbox import Sandbox


@dataclass(frozen=True)
class ArtifactRef:
    path: str
    sha256: str
    bytes: int
    producer: str
    created_at: str

    def as_dict(self) -> dict[str, str | int]:
        return {
            "path": self.path,
            "sha256": self.sha256,
            "bytes": self.bytes,
            "producer": self.producer,
            "created_at": self.created_at,
        }


class ArtifactStore:
    def __init__(self, sandbox: Sandbox) -> None:
        self.sandbox = sandbox

    def put(self, relative: str, text: str, *, producer: str) -> ArtifactRef:
        self.sandbox.write_text(relative, text)
        return self.ref(relative, producer=producer)

    def ref(self, relative: str, *, producer: str = "unknown") -> ArtifactRef:
        path = self.sandbox.wpath(relative)
        if not path.is_file():
            raise FileNotFoundError(relative)
        data = path.read_bytes()
        return ArtifactRef(
            path=relative,
            sha256=hashlib.sha256(data).hexdigest(),
            bytes=len(data),
            producer=producer,
            created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        )

    def read(self, relative: str) -> str:
        return self.sandbox.read_text(relative, where="workspace")

    def read_json(self, relative: str) -> object:
        return json.loads(self.read(relative))
