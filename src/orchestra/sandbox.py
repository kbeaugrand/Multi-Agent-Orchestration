"""Filesystem sandbox.

Two roots, nothing else:

* ``workspace`` - writable, and the only writable place in the container.
* ``inputs``    - read-only corpus the agents may consult.

Every path an agent handles goes through :class:`Sandbox`, which resolves it,
follows symlinks, and refuses anything that escapes a root. The container also
mounts the workspace read-write and everything else read-only, so this class is
the second line of defence, not the only one.
"""

from __future__ import annotations

import os
import posixpath
import shutil
from pathlib import Path
from typing import Any

MAX_PATH_LEN = 240


class SandboxError(RuntimeError):
    """Base class for sandbox violations."""


class PathEscape(SandboxError):
    """Raised when a path would leave its root."""


class ReadOnlyViolation(SandboxError):
    """Raised when a write targets a read-only root."""


class QuotaExceeded(SandboxError):
    """Raised when the write quota for a run is exhausted."""


def _clean(relative: str) -> str:
    if not isinstance(relative, str) or not relative.strip():
        raise PathEscape("empty path")
    if "\x00" in relative:
        raise PathEscape("path contains a NUL byte")
    if len(relative) > MAX_PATH_LEN:
        raise PathEscape(f"path longer than {MAX_PATH_LEN} characters")
    if relative.startswith(("/", "\\")) or os.path.isabs(relative):
        raise PathEscape(f"absolute paths are not allowed: {relative!r}")
    normalised = posixpath.normpath(relative.replace("\\", "/"))
    if normalised in (".", "") or normalised.startswith("../") or normalised == "..":
        raise PathEscape(f"path escapes its root: {relative!r}")
    return normalised


def _without_extended_prefix(path: Path, root: Path) -> Path:
    r"""Drop a ``\\?\`` prefix Windows realpath can leave when a directory appears mid-call.

    The prefix only names the same location in another namespace; without this, a
    sibling worker creating a shared parent made a path inside the root look outside it.
    """
    text, base = str(path), str(root)
    if os.name != "nt" or not text.startswith("\\\\?\\") or base.startswith("\\\\?\\"):
        return path
    if text.startswith("\\\\?\\UNC\\"):
        return Path("\\\\" + text[len("\\\\?\\UNC\\") :])
    return Path(text[len("\\\\?\\") :])


class Sandbox:
    """Resolves and guards every filesystem access made by an agent."""

    def __init__(self, workspace_root: Path, inputs_root: Path, write_quota_bytes: int,
                 store: Any = None) -> None:
        self.workspace_root = Path(workspace_root).resolve()
        self.inputs_root = Path(inputs_root).resolve()
        if not self.workspace_root.is_dir():
            raise SandboxError(f"workspace root does not exist: {self.workspace_root}")
        if not self.inputs_root.is_dir():
            raise SandboxError(f"inputs root does not exist: {self.inputs_root}")
        self.write_quota_bytes = write_quota_bytes
        self.bytes_written = 0
        #: The run's shared area, when the store holds it. Paths under
        #: ``runs/<run>/shared/`` go there instead of the workspace mount; everything else keeps
        #: the meaning it always had, so this is one switch in one place rather than a branch in
        #: every caller.
        self.store = store

    def _shared(self, relative: str) -> str | None:
        """The path relative to the shared area, or None when this is not a shared path."""
        if self.store is None:
            return None
        cleaned = _clean(relative)
        root = f"runs/{self.store.run_id}/shared/"
        return cleaned[len(root):] if cleaned.startswith(root) else None

    # -- resolution ---------------------------------------------------------
    def _resolve(self, root: Path, relative: str, *, write: bool) -> Path:
        cleaned = _clean(relative)
        candidate = root / cleaned
        # resolve() follows symlinks; the result must stay inside the root.
        resolved = _without_extended_prefix(candidate.resolve(), root)
        if resolved != root and root not in resolved.parents:
            raise PathEscape(f"path escapes its root: {relative!r} -> {resolved}")
        if write:
            parent = resolved.parent
            if parent != root and root not in parent.parents:
                raise PathEscape(f"parent escapes its root: {relative!r}")
        return resolved

    def wpath(self, relative: str, *, write: bool = False) -> Path:
        return self._resolve(self.workspace_root, relative, write=write)

    def ipath(self, relative: str) -> Path:
        return self._resolve(self.inputs_root, relative, write=False)

    # -- reads --------------------------------------------------------------
    def read_text(self, relative: str, *, where: str = "workspace", max_bytes: int = 1_000_000) -> str:
        shared = self._shared(relative) if where == "workspace" else None
        if shared is not None:
            data = self.store.read(shared)
            if len(data) > max_bytes:
                raise SandboxError(f"file too large to read: {relative} ({len(data)} bytes)")
            return data.decode("utf-8", errors="replace")
        path = self.ipath(relative) if where == "inputs" else self.wpath(relative)
        if not path.is_file():
            raise SandboxError(f"not a file: {relative}")
        data = path.read_bytes()
        if len(data) > max_bytes:
            raise SandboxError(f"file too large to read: {relative} ({len(data)} bytes)")
        return data.decode("utf-8", errors="replace")

    def exists(self, relative: str, *, where: str = "workspace") -> bool:
        shared = self._shared(relative) if where == "workspace" else None
        if shared is not None:
            return bool(self.store.exists(shared))
        try:
            path = self.ipath(relative) if where == "inputs" else self.wpath(relative)
        except PathEscape:
            return False
        return path.exists()

    def listdir(self, relative: str = ".", *, where: str = "inputs") -> list[str]:
        root = self.inputs_root if where == "inputs" else self.workspace_root
        # Listing the root is a read every agent needs; _clean refuses "." because
        # nothing may be written to or read as the root itself.
        at_root = isinstance(relative, str) and posixpath.normpath(relative.strip().replace("\\", "/") or ".") == "."
        path = root if at_root else self._resolve(root, relative, write=False)
        if not path.is_dir():
            raise SandboxError(f"not a directory: {relative}")
        return sorted(p.name for p in path.iterdir() if not p.name.startswith("."))

    # -- writes -------------------------------------------------------------
    def write_text(self, relative: str, text: str) -> Path:
        if isinstance(self.inputs_root, Path) and str(relative).startswith("data/"):
            raise ReadOnlyViolation("the inputs tree is read-only")
        payload = text.encode("utf-8")
        if self.bytes_written + len(payload) > self.write_quota_bytes:
            raise QuotaExceeded(
                f"write quota exceeded: {self.bytes_written + len(payload)} > {self.write_quota_bytes} bytes"
            )
        shared = self._shared(relative)
        if shared is not None:
            self.store.write(shared, payload)
            self.bytes_written += len(payload)
            return self.workspace_root / "runs" / self.store.run_id / "shared" / shared
        path = self.wpath(relative, write=True)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_bytes(payload)
        os.replace(tmp, path)  # atomic: a reader never sees a half-written file
        self.bytes_written += len(payload)
        return path

    def read_bytes(self, relative: str) -> bytes:
        """The bytes of a workspace file, for what is not text: a screenshot (#200)."""
        return self.wpath(relative, write=False).read_bytes()

    def write_bytes(self, relative: str, payload: bytes) -> Path:
        """The same write, for a file that is not text: a screenshot, a captured page (#200)."""
        if isinstance(self.inputs_root, Path) and str(relative).startswith("data/"):
            raise ReadOnlyViolation("the inputs tree is read-only")
        if self.bytes_written + len(payload) > self.write_quota_bytes:
            raise QuotaExceeded(
                f"write quota exceeded: {self.bytes_written + len(payload)} > {self.write_quota_bytes} bytes"
            )
        path = self.wpath(relative, write=True)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_bytes(payload)
        os.replace(tmp, path)
        self.bytes_written += len(payload)
        return path

    def remove_tree(self, relative: str) -> None:
        path = self.wpath(relative, write=True)
        if path == self.workspace_root:
            raise SandboxError("refusing to delete the workspace root")
        if path.exists():
            shutil.rmtree(path)

    # -- helpers ------------------------------------------------------------
    def relative(self, path: Path) -> str:
        resolved = Path(path).resolve()
        if resolved != self.workspace_root and self.workspace_root not in resolved.parents:
            raise PathEscape(f"path is outside the workspace: {path}")
        return resolved.relative_to(self.workspace_root).as_posix()

    def writable_bytes_left(self) -> int:
        return max(0, self.write_quota_bytes - self.bytes_written)


def _truthy(value: object) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def open_sandbox(workspace_root: Path, inputs_root: Path, write_quota_bytes: int,
                 env: dict[str, str] | None = None) -> Sandbox:
    """The sandbox for one process: local, or with the run's shared area in the store.

    One place decides, so no caller carries a branch and no caller can forget. With
    ``ORCH_SHARED_STORE`` set, the run's shared area is read and written through the store
    instead of the workspace mount. A store that is configured but incomplete raises a named
    failure rather than falling back to the local directory: a fallback would put artefacts
    where no other container looks, which is the quiet wrong answer this exists to prevent.
    """
    environment = dict(os.environ if env is None else env)
    if not _truthy(environment.get("ORCH_SHARED_STORE")):
        return Sandbox(workspace_root, inputs_root, write_quota_bytes)
    # Imported here: shared_store imports this module for its path cleaning.
    from .publish import S3Client, config_from_env
    from .shared_store import SharedStoreUnavailable, area_from_env

    run_id = str(environment.get("ORCH_RUN_ID", "")).strip()
    if not run_id:
        raise SharedStoreUnavailable("ORCH_SHARED_STORE is set but ORCH_RUN_ID is empty")
    config = config_from_env(environment)
    if config is None:
        raise SharedStoreUnavailable(
            "ORCH_SHARED_STORE is set but no store is configured: set ORCH_S3_URL, "
            "ORCH_S3_ACCESS_KEY and ORCH_S3_SECRET_KEY"
        )
    quota = str(environment.get("ORCH_SHARED_QUOTA_BYTES", "")).strip()
    area = area_from_env(
        S3Client(config), run_id, quota_bytes=int(quota) if quota else write_quota_bytes
    )
    return Sandbox(workspace_root, inputs_root, write_quota_bytes, store=area)
