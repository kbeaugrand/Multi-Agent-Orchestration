"""Runtime configuration, read from the environment only.

Everything the orchestrator needs is explicit: no config file is read from disk, so
the container has a single, auditable source of truth (its environment). Model
connection details - endpoint, model, key, sampling - are ordinary environment
variables, which is what lets the same image run against a hosted API or a model
served by LM Studio on the host.
"""

from __future__ import annotations

import os
import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse, urlsplit

_RUN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{5,40}$")

#: Providers that speak the OpenAI chat-completions protocol.
OPENAI_COMPATIBLE = {"openai", "lmstudio"}

DEFAULT_BASE_URL = {
    "openai": "https://api.openai.com/v1",
    # LM Studio serves on the host; inside a container the host is reachable under
    # this name (see compose.yaml, extra_hosts).
    "lmstudio": "http://host.docker.internal:1234/v1",
}


class ConfigError(RuntimeError):
    """Raised when the environment cannot produce a valid configuration."""


EFFORTS = {"", "none", "minimal", "low", "medium", "high", "xhigh"}


def _effort(name: str, default: str) -> str:
    """A reasoning_effort value, or empty to leave the choice to the server."""
    raw = os.environ.get(name, default).strip().lower()
    if raw not in EFFORTS:
        raise ConfigError(
            f"{name} must be one of none, minimal, low, medium, high, xhigh (or empty), got {raw!r}"
        )
    return raw


def _int(name: str, default: int, minimum: int = 0) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from exc
    if value < minimum:
        raise ConfigError(f"{name} must be >= {minimum}, got {value}")
    return value


def _float(name: str, default: float, minimum: float | None = None) -> float:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number, got {raw!r}") from exc
    if minimum is not None and value < minimum:
        raise ConfigError(f"{name} must be >= {minimum}, got {value}")
    return value


def _str(name: str, default: str) -> str:
    raw = os.environ.get(name)
    return default if raw is None or raw == "" else raw


def _host(url: str) -> str:
    return (urlparse(url).hostname or "").lower()


#: Environment a lead container is told, copied by name from this process. The lead is the
#: orchestrator, so these are the peers it talks to; none of them is a secret.
LEAD_FORWARDED_ENV = (
    "ORCH_NEO4J_URL",
    "ORCH_VAULT_URL",
    "ORCH_VAULT_MOUNT",
    "ORCH_S3_URL",
    "ORCH_S3_BUCKET",
    "ORCH_S3_REGION",
    "ORCH_MCP_REQUIRE_APPROVAL",
    "ORCH_GENERATE_SKILL",
    "ORCH_GENERATE_AGENT",
    "ORCH_WEB_ENDPOINT",
    "ORCH_WEB_PROXY",
    "ORCH_WEB_ALLOWED_HOSTS",
    # A screenshot reaches the model inside the lead container, where the worker runs (#200).
    "ORCH_VISION_IMAGES",
    "ORCH_PLAN_SKILL_WAIT_S",
    "ORCH_VISION_MAX_IMAGES",
    # Semantic memory: the lead is the one that recalls and writes memory, so without these
    # it would quietly fall back to recall by name.
    "ORCH_EMBED_MODEL",
    "ORCH_EMBED_URL",
    "ORCH_EMBED_DIM",
    "ORCH_EMBED_MAX_CHARS",
    "ORCH_EMBED_TIMEOUT_S",
    "ORCH_RERANK_MODEL",
    "ORCH_RERANK_TIMEOUT_S",
    "ORCH_RERANK_BUDGET_S",
    "ORCH_RERANK_CANDIDATES",
    "ORCH_RERANK_KEEP",
    "ORCH_RECALL_CANDIDATES",
    "ORCH_RECALL_MAX_DISTANCE",
    "ORCH_VECTOR_URL",
    "ORCH_VECTOR_BUCKET",
    "ORCH_VECTOR_INDEX",
    "ORCH_VECTOR_TIMEOUT_S",
)

#: Environment a lead container is told, handed over by the launcher so the value never
#: reaches argv, a request file or `ps`.
LEAD_SECRET_ENV = (
    "ORCH_API_KEY",
    "ORCH_NEO4J_PASSWORD",
    "ORCH_VAULT_TOKEN",
    "ORCH_S3_ACCESS_KEY",
    "ORCH_S3_SECRET_KEY",
    # The vector-only identity: it holds s3vectors:* and no page grant, so unlike the admin
    # pair it is handed over whether or not the shared store is on.
    "ORCH_VECTOR_ACCESS_KEY",
    "ORCH_VECTOR_SECRET_KEY",
)


@dataclass(frozen=True)
class Config:
    """Immutable run configuration."""

    workspace: Path
    inputs: Path
    provider: str
    base_url: str
    api_key: str
    model_lead: str
    model_worker: str
    temperature: float
    max_tokens: int
    http_timeout_s: float
    allowed_hosts: tuple[str, ...]
    max_workers: int
    max_units: int
    max_attempts: int
    token_budget: int
    #: How hard each role should think, when the provider supports it.
    #: Empty means "do not send the parameter at all".
    reasoning_lead: str
    reasoning_worker: str
    #: The model that writes the "where is the run" line: the cheap one by default (#259).
    model_status: str
    #: Seconds between two statuses when nothing critical happens. 0 turns them off.
    status_every_s: float
    #: How long a plan may wait for a person to fill a credential page (#312). 0 means the
    #: link is the answer, which is what a run with no page does.
    credential_wait_s: float
    reasoning_verifier: str
    reasoning_skill: str
    #: Below this cosine score a skill is not offered to the plan (#194).
    skill_match_min: float
    wallclock_budget_s: int
    write_quota_mb: int
    unit_timeout_s: int
    exec_timeout_s: int
    agent_uid: int
    launcher_socket: str
    queue_dir: str
    mcp_dir: str
    mcp_index: str
    web_endpoint: str
    web_proxy: str
    web_allowed_hosts: str
    #: Whether a screenshot goes to the model (#200). Off by default: a text model given an
    #: image either refuses the request or ignores it, and a run that quietly sent them would
    #: be lying about what the model saw.
    vision_images: bool
    #: How long a plan may wait for a skill proposal of its own (#195). Zero means it does not
    #: wait at all: the plan is never blocked on a proposal, and the units start without it.
    plan_skill_wait_s: int
    #: How many screenshots one model call may carry. A browser action per turn, so a small
    #: number is enough and a local model has a context window.
    vision_max_images: int
    console: bool
    console_socket: str
    console_timeout_s: int
    memory: bool
    memory_dir: str
    vault_file: str
    launcher_image: str
    #: The networks a lead container may join, in the order it joins them. The deployment
    #: says which ones exist; the role says which it is allowed to use.
    lead_networks: tuple[str, ...]
    agent_gid: int
    run_id: str
    #: The chat session this run belongs to, when it was started from `orchestra chat`.
    chat_session: str
    inject_fault: bool
    log_level: str

    @property
    def run_dir(self) -> Path:
        return self.workspace / "runs" / self.run_id

    @property
    def chat_history_path(self) -> Path | None:
        """Where the chat session's earlier requests are recorded, if there is one."""
        if not self.chat_session:
            return None
        return self.workspace / "chats" / f"{self.chat_session}.jsonl"

    @property
    def offline(self) -> bool:
        return self.provider == "mock"

    @classmethod
    def from_env(cls) -> Config:
        workspace = Path(_str("ORCH_WORKSPACE", "/workspace")).resolve()
        inputs = Path(_str("ORCH_INPUTS", "/data")).resolve()

        provider = _str("ORCH_PROVIDER", "mock").strip().lower()
        if provider not in {"mock", *OPENAI_COMPATIBLE}:
            raise ConfigError(f"ORCH_PROVIDER must be one of mock, openai, lmstudio; got {provider!r}")

        base_url = _str("ORCH_BASE_URL", DEFAULT_BASE_URL.get(provider, "")).strip()
        api_key = _str("ORCH_API_KEY", "").strip()
        model_lead = _str("ORCH_MODEL_LEAD", "mock-lead" if provider == "mock" else "").strip()
        model_worker = _str("ORCH_MODEL_WORKER", "mock-worker" if provider == "mock" else "").strip()

        if provider in OPENAI_COMPATIBLE and not model_worker:
            model_worker = model_lead
        # The status line is written by the non-reasoning model unless told otherwise: it
        # describes work already done, so thinking hard about it buys nothing (#259).
        model_status = _str("ORCH_MODEL_STATUS", "").strip() or model_worker

        if provider in OPENAI_COMPATIBLE:
            if not base_url:
                raise ConfigError("ORCH_BASE_URL is required for a non-mock provider")
            if not model_lead or not model_worker:
                raise ConfigError(
                    "ORCH_MODEL_LEAD and ORCH_MODEL_WORKER are required for a non-mock provider "
                    "(for LM Studio, the model id shown in the server tab, e.g. qwen/qwen4-35b-a3b)"
                )
            if provider == "openai" and not api_key:
                raise ConfigError("ORCH_API_KEY is required when ORCH_PROVIDER=openai")
            parsed = urlparse(base_url)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                raise ConfigError(f"ORCH_BASE_URL must be an http(s) URL, got {base_url!r}")

        allowed = _str("ORCH_ALLOWED_HOSTS", "").strip()
        if allowed:
            allowed_hosts = tuple(h.strip().lower() for h in allowed.split(",") if h.strip())
        elif base_url:
            allowed_hosts = (_host(base_url),)
        else:
            allowed_hosts = ()

        run_id = _str("ORCH_RUN_ID", "").strip()
        if not run_id:
            run_id = "run-" + uuid.uuid4().hex[:12]
        if not _RUN_ID_RE.match(run_id):
            raise ConfigError("ORCH_RUN_ID must match ^[a-z0-9][a-z0-9-]{5,40}$ (lowercase, digits, dashes)")

        return cls(
            workspace=workspace,
            inputs=inputs,
            provider=provider,
            base_url=base_url,
            api_key=api_key,
            model_lead=model_lead,
            model_worker=model_worker,
            temperature=_float("ORCH_LLM_TEMPERATURE", 0.0, minimum=0.0),
            # A local model loaded with a large context can answer far longer than
            # 4k tokens, and a reply cut at the cap is a wrong answer that looks like
            # a malformed one. 32k is the default; the server must have the context.
            max_tokens=_int("ORCH_LLM_MAX_TOKENS", 32_768, minimum=64),
            # One reply of that size can take minutes on a local machine.
            http_timeout_s=_float("ORCH_HTTP_TIMEOUT_S", 600.0, minimum=1.0),
            model_status=model_status,
            status_every_s=_float("ORCH_STATUS_EVERY_S", 60.0, minimum=0.0),
            credential_wait_s=_float("ORCH_CREDENTIAL_WAIT_S", 300.0, minimum=0.0),
            reasoning_lead=_effort("ORCH_REASONING_LEAD", "high"),
            reasoning_worker=_effort("ORCH_REASONING_WORKER", "medium"),
            reasoning_verifier=_effort("ORCH_REASONING_VERIFIER", "high"),
            reasoning_skill=_effort("ORCH_REASONING_SKILL", "low"),
            allowed_hosts=allowed_hosts,
            max_workers=_int("ORCH_MAX_WORKERS", 4, minimum=1),
            max_units=_int("ORCH_MAX_UNITS", 24, minimum=1),
            max_attempts=_int("ORCH_MAX_ATTEMPTS", 2, minimum=1),
            # With 32k-token replies a 200k aggregate would stop a run after six calls.
            token_budget=_int("ORCH_TOKEN_BUDGET", 1_000_000, minimum=1_000),
            # A real model plans in minutes, not seconds: the offline mock keeps the short
            # default it was written for, and a model-backed run gets an hour (#187).
            wallclock_budget_s=_int(
                "ORCH_WALLCLOCK_BUDGET_S", 900 if provider == "mock" else 3600, minimum=10
            ),
            # A procedure offered to a unit is a commitment: the default asks for a clear
            # match rather than a near one, and the exact lookup still runs below it.
            skill_match_min=_float("ORCH_SKILL_MATCH_MIN", 0.35, minimum=0.0),
            write_quota_mb=_int("ORCH_WRITE_QUOTA_MB", 64, minimum=1),
            unit_timeout_s=_int("ORCH_UNIT_TIMEOUT_S", 300, minimum=5),
            exec_timeout_s=_int("ORCH_EXEC_TIMEOUT_S", 30, minimum=1),
            # Agent-run code must not share our uid, or it can write the store.
            launcher_socket=_str("ORCH_LAUNCHER_SOCKET", "").strip(),
            queue_dir=_str("ORCH_QUEUE_DIR", "").strip(),
            mcp_dir=_str("ORCH_MCP_DIR", "").strip(),
            mcp_index=_str("ORCH_MCP_INDEX", "").strip(),
            web_endpoint=_str("ORCH_WEB_ENDPOINT", "").strip(),
            web_proxy=_str("ORCH_WEB_PROXY", "").strip(),
            web_allowed_hosts=_str("ORCH_WEB_ALLOWED_HOSTS", "").strip(),
            vision_images=_str("ORCH_VISION_IMAGES", "0").strip() not in {"0", "false", "no", ""},
            plan_skill_wait_s=_int("ORCH_PLAN_SKILL_WAIT_S", 0, minimum=0),
            vision_max_images=_int("ORCH_VISION_MAX_IMAGES", 2, minimum=0),
            console=_str("ORCH_CONSOLE", "0").strip() not in {"0", "false", "no", ""},
            console_socket=_str("ORCH_CONSOLE_SOCKET", "").strip(),
            console_timeout_s=_int("ORCH_CONSOLE_TIMEOUT_S", 300, minimum=1),
            memory=_str("ORCH_MEMORY", "1").strip() not in {"0", "false", "no"},
            memory_dir=_str("ORCH_MEMORY_DIR", "").strip(),
            vault_file=_str("ORCH_VAULT_FILE", "").strip(),
            launcher_image=_str("ORCH_LAUNCHER_IMAGE", "orchestra-demo:local").strip(),
            lead_networks=tuple(
                part.strip()
                for part in _str("ORCH_LEAD_NETWORKS", "memory,secrets,storage").split(",")
                if part.strip()
            ),
            agent_uid=_int("ORCH_AGENT_UID", 10001, minimum=1),
            agent_gid=_int("ORCH_AGENT_GID", 10001, minimum=1),
            run_id=run_id,
            chat_session=_str("ORCH_CHAT_SESSION", "").strip(),
            inject_fault=_str("ORCH_DEMO_INJECT_FAULT", "1") not in {"0", "false", "no"},
            log_level=_str("ORCH_LOG_LEVEL", "info").lower(),
        )

    def web_env(self) -> dict[str, str]:
        """What a container is told so it can reach the web the only way it may (#200).

        The proxy address is the route; the allowlist is repeated here because the tool asks
        the same question the proxy will, before it dials, so a unit gets a refusal it can act
        on. The model host is excluded from the proxy: a model call is not a web fetch, and it
        must not depend on the allowlist.
        """
        proxy = self.web_proxy.strip()
        if not proxy:
            return {"ORCH_WEB_PROXY": "", "ORCH_WEB_ALLOWED_HOSTS": self.web_allowed_hosts}
        address = proxy if "://" in proxy else f"http://{proxy}"
        no_proxy = "localhost,127.0.0.1"
        model_host = urlsplit(self.base_url).hostname if self.base_url else ""
        if model_host:
            no_proxy = f"{no_proxy},{model_host}"
        return {
            "ORCH_WEB_PROXY": proxy,
            "ORCH_WEB_ALLOWED_HOSTS": self.web_allowed_hosts,
            "HTTP_PROXY": address,
            "HTTPS_PROXY": address,
            "ALL_PROXY": address,
            "http_proxy": address,
            "https_proxy": address,
            "NO_PROXY": no_proxy,
            "no_proxy": no_proxy,
        }

    def child_env(self) -> dict[str, str]:
        """Environment handed to worker and verifier subprocesses.

        A deliberately small allowlist: a child agent gets the model endpoint and
        key only because it needs them, and never inherits the whole parent
        environment.
        """
        env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "PYTHONPATH": str(Path(__file__).resolve().parent.parent),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUNBUFFERED": "1",
            "LANG": "C.UTF-8",
            "ORCH_WORKSPACE": str(self.workspace),
            "ORCH_INPUTS": str(self.inputs),
            "ORCH_PROVIDER": self.provider,
            "ORCH_BASE_URL": self.base_url,
            "ORCH_MODEL_LEAD": self.model_lead,
            "ORCH_MODEL_WORKER": self.model_worker,
            "ORCH_LLM_TEMPERATURE": str(self.temperature),
            "ORCH_LLM_MAX_TOKENS": str(self.max_tokens),
            "ORCH_REASONING_LEAD": self.reasoning_lead,
            "ORCH_REASONING_WORKER": self.reasoning_worker,
            "ORCH_REASONING_VERIFIER": self.reasoning_verifier,
            "ORCH_REASONING_SKILL": self.reasoning_skill,
            "ORCH_HTTP_TIMEOUT_S": str(self.http_timeout_s),
            "ORCH_ALLOWED_HOSTS": ",".join(self.allowed_hosts),
            **self.web_env(),
            "ORCH_SKILL_MATCH_MIN": str(self.skill_match_min),
            "ORCH_WRITE_QUOTA_MB": str(self.write_quota_mb),
            "ORCH_DEMO_INJECT_FAULT": "1" if self.inject_fault else "0",
        }
        # A worker granted `mcp:<name>` has to know where the manifests live, and a
        # sibling-container call needs the queue it writes to. Both are required for the
        # tool to work at all; neither widens what the child can reach.
        for name in ("ORCH_MCP_DIR", "ORCH_QUEUE_DIR"):
            value = os.environ.get(name, "").strip()
            if value:
                env[name] = value
        if self.api_key:
            env["ORCH_API_KEY"] = self.api_key
        # Windows resolves no host name in a process without SYSTEMROOT, so a child
        # could not reach even a local model; it names the OS directory, nothing more.
        if os.name == "nt" and os.environ.get("SYSTEMROOT"):
            env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
        return env

    def lead_env(self, environment: dict[str, str] | None = None) -> tuple[dict[str, str], dict[str, str]]:
        """What a lead container is told, split into what is secret and what is not.

        The lead is the orchestrator in a container of its own (#166), so it needs the
        configuration the orchestrator process used to inherit. It gets it by name: the
        secret half is handed to the container by the launcher, so a token never appears
        in argv, in a request file on disk, or in `ps`.

        The store is the one place where inheriting would be wrong: a lead that received
        the deployment's admin key could mint itself any prefix, so when the shared store
        is on, the supervisor mints a run-wide credential instead and this method leaves
        the admin pair out.
        """
        env = os.environ if environment is None else environment
        store_on = str(env.get("ORCH_SHARED_STORE", "")).strip().lower() not in {"", "0", "false", "no"}
        plain = {
            "PATH": env.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "LANG": "C.UTF-8",
            "PYTHONUNBUFFERED": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "ORCH_WORKSPACE": str(self.workspace),
            "ORCH_INPUTS": str(self.inputs),
            "ORCH_RUN_ID": self.run_id,
            "ORCH_PROVIDER": self.provider,
            "ORCH_BASE_URL": self.base_url,
            "ORCH_MODEL_LEAD": self.model_lead,
            "ORCH_MODEL_WORKER": self.model_worker,
            "ORCH_LLM_TEMPERATURE": str(self.temperature),
            "ORCH_LLM_MAX_TOKENS": str(self.max_tokens),
            "ORCH_HTTP_TIMEOUT_S": str(self.http_timeout_s),
            "ORCH_REASONING_LEAD": self.reasoning_lead,
            "ORCH_REASONING_WORKER": self.reasoning_worker,
            "ORCH_REASONING_VERIFIER": self.reasoning_verifier,
            "ORCH_REASONING_SKILL": self.reasoning_skill,
            "ORCH_ALLOWED_HOSTS": ",".join(self.allowed_hosts),
            "ORCH_MAX_WORKERS": str(self.max_workers),
            "ORCH_MAX_UNITS": str(self.max_units),
            "ORCH_MAX_ATTEMPTS": str(self.max_attempts),
            "ORCH_TOKEN_BUDGET": str(self.token_budget),
            "ORCH_WALLCLOCK_BUDGET_S": str(self.wallclock_budget_s),
            "ORCH_SKILL_MATCH_MIN": str(self.skill_match_min),
            "ORCH_WRITE_QUOTA_MB": str(self.write_quota_mb),
            "ORCH_UNIT_TIMEOUT_S": str(self.unit_timeout_s),
            "ORCH_EXEC_TIMEOUT_S": str(self.exec_timeout_s),
            "ORCH_AGENT_UID": str(self.agent_uid),
            "ORCH_AGENT_GID": str(self.agent_gid),
            "ORCH_LOG_LEVEL": self.log_level,
            "ORCH_DEMO_INJECT_FAULT": "1" if self.inject_fault else "0",
            "ORCH_CONSOLE": "1" if self.console else "0",
            "ORCH_MEMORY": "1" if self.memory else "0",
            "ORCH_LAUNCHER_IMAGE": self.launcher_image,
            "ORCH_SHARED_STORE": "1" if store_on else "0",
        }
        if self.chat_session:
            plain["ORCH_CHAT_SESSION"] = self.chat_session
        if self.memory_dir:
            plain["ORCH_MEMORY_DIR"] = self.memory_dir
        if self.mcp_dir:
            plain["ORCH_MCP_DIR"] = self.mcp_dir
        if self.mcp_index:
            plain["ORCH_MCP_INDEX"] = self.mcp_index
        if self.vault_file:
            plain["ORCH_VAULT_FILE"] = self.vault_file
        if env.get("ORCH_QUEUE_DIR", "").strip():
            plain["ORCH_QUEUE_DIR"] = env["ORCH_QUEUE_DIR"].strip()
            if store_on:
                # The lead asks the supervisor for its units' credentials over the same queue
                # it already uses for containers (#162): the admin key stays out of the lead.
                plain["ORCH_BROKER_DIR"] = str(Path(env["ORCH_QUEUE_DIR"].strip()) / "broker")
        if env.get("PYTHONPATH", "").strip():
            plain["PYTHONPATH"] = env["PYTHONPATH"].strip()
        for name in LEAD_FORWARDED_ENV:
            value = str(env.get(name, "")).strip()
            if value:
                plain[name] = value
        # The web route, computed rather than forwarded: without it the lead never learned the
        # proxy, which is why a configured stack still answered "no proxy is configured" (#210).
        # Only the two names the lead's own tool reads: the generic HTTP(S)_PROXY variables are
        # for containers whose libraries must be forced through the proxy (the browser), and in
        # the lead they would send its Neo4j, vault and store calls to a proxy that refuses
        # them - a run that dies before its first unit.
        web = self.web_env()
        for name in ("ORCH_WEB_PROXY", "ORCH_WEB_ALLOWED_HOSTS"):
            plain[name] = web[name]
        secret = {}
        for name in LEAD_SECRET_ENV:
            value = str(env.get(name, "")).strip()
            if not value:
                continue
            if store_on and name in {"ORCH_S3_ACCESS_KEY", "ORCH_S3_SECRET_KEY"}:
                continue  # the supervisor mints a run-wide credential instead
            secret[name] = value
        return plain, secret
