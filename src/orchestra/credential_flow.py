"""What a run does when an action needs a credential (#229).

The pieces exist one by one: a request a run writes and a page answers
(:mod:`orchestra.credential_request`), the page that writes the vault
(:mod:`orchestra.vaultrequest`), and the action that tries the API then the browser
(:mod:`orchestra.webactions`). This module is the glue a run uses, in one place, so the lead
and a worker ask the same way:

* :func:`ask` writes the request and hands back the link to show the person;
* :func:`answered` tells a later turn whether the person has filled it;
* :func:`values` reads the credential back from the vault, by name, in memory;
* :func:`references` turns it into ``secret://NAME/FIELD`` references, which is the only form
  the browser accepts: the value goes from the vault to the page, never through the model.

A deployment that runs no page (no queue, no vault) gets a named refusal from :func:`ask`,
not a request nobody can answer.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .credential_request import DEFAULT_TTL_S, CredentialRequest, RequestError, RequestStore
from .webactions import Action

#: Where the page is published on the host. The run only needs it to build a link a person
#: can click, so a deployment that publishes it elsewhere sets this.
DEFAULT_BASE_URL = "http://127.0.0.1:8099"
#: The prefix the page service may write and the run may read.
CREDENTIAL_PREFIX = "ORCH_CREDENTIAL_"
#: The field names the fixed form renders as a credential (#234). A name outside this set would
#: be rendered as a plain text input and stored as if it were a credential, so it is refused.
FORM_FIELDS: tuple[str, ...] = ("username", "password", "token", "api_key")
#: What a person means when they do not say which fields: the pair a sign-in form asks for.
DEFAULT_FIELDS: tuple[str, ...] = ("username", "password")
#: A site is a host, not a sentence: "gmail.com", not "my gmail password".
HOST = re.compile(
    r"^(?=.{1,253}$)(?!-)[a-z0-9-]{1,63}(?<!-)(\.(?!-)[a-z0-9-]{1,63}(?<!-))+$", re.IGNORECASE
)


class FlowError(RuntimeError):
    """The run cannot ask for a credential, and the message says why."""


def requests_dir(queue_dir: str | Path | None) -> Path | None:
    """The directory the page service reads, or None when this deployment has no queue."""
    if not queue_dir:
        return None
    return Path(queue_dir) / "vault-requests"


def store(queue_dir: str | Path | None) -> RequestStore:
    root = requests_dir(queue_dir)
    if root is None:
        raise FlowError("this deployment has no queue, so no page can answer a request")
    return RequestStore(root)


def public_base_url(env: dict[str, str] | None = None) -> str:
    environ = os.environ if env is None else env
    return (environ.get("ORCH_VAULT_REQUEST_URL", "") or DEFAULT_BASE_URL).rstrip("/")


def ask(
    *,
    queue_dir: str | Path | None,
    site: str,
    fields: tuple[str, ...],
    run_id: str,
    unit: str,
    reason: str,
    ttl_s: float = DEFAULT_TTL_S,
    env: dict[str, str] | None = None,
    reuse: bool = True,
) -> CredentialRequest:
    """Write a request and return it, link included. The link is what the person clicks.

    Asking again for the same site and the same fields while the first request is still waiting
    returns that request (#234): a person who repeats themselves gets one form, not three, and a
    worker that retries an action does not fill the page with duplicates.
    """
    requests = store(queue_dir)
    # The store speaks `RequestError`; the lead speaks `FlowError` and answers with the reason
    # (#344). A directory it cannot write is the same failure the queue and the broker explain,
    # and it has to arrive as something the run can say rather than as a traceback.
    try:
        if reuse:
            wanted = tuple(name.lower() for name in fields)
            for pending_request in requests.pending():
                if pending_request.site.lower() != site.lower():
                    continue
                if tuple(name.lower() for name in pending_request.fields) != wanted:
                    continue
                return pending_request
        return requests.create(
            site=site, fields=fields, run_id=run_id, unit=unit, reason=reason, ttl_s=ttl_s
        )
    except RequestError as exc:
        raise FlowError(str(exc)) from None


def parse_ask(raw: str) -> tuple[str, tuple[str, ...], str] | None:
    """The credential ask a lead's answer carries, checked, or None when it carries none (#234).

    ``{"credential": {"site": "gmail.com", "fields": ["username", "password"], "reason": "..."}}``

    Raises :class:`FlowError` with a reason a person can act on: a site that is not a host, or a
    field the fixed form does not render.
    """
    from .jsonio import JSONExtractionError, extract_json

    try:
        data = extract_json(raw) if isinstance(raw, str) else raw
    except JSONExtractionError:
        return None
    if not isinstance(data, dict) or "credential" not in data:
        return None
    asked = data["credential"]
    if not isinstance(asked, dict):
        raise FlowError("'credential' must be an object with a site and, optionally, fields")
    unknown = set(asked) - {"site", "fields", "reason"}
    if unknown:
        raise FlowError(f"'credential' may only name site, fields and reason, not {sorted(unknown)}")
    site = str(asked.get("site", "")).strip().lower()
    if not site or not HOST.match(site):
        raise FlowError(
            f"a site is a host such as gmail.com, not {site or 'an empty value'!r}: name the "
            "service the credential is for"
        )
    raw_fields = asked.get("fields", list(DEFAULT_FIELDS))
    if not isinstance(raw_fields, list) or not raw_fields:
        raise FlowError("fields must be a nonempty list, such as [\"username\", \"password\"]")
    fields = tuple(str(name).strip().lower() for name in raw_fields)
    rejected = [name for name in fields if name not in FORM_FIELDS]
    if rejected:
        raise FlowError(
            f"the form renders {', '.join(FORM_FIELDS)}, so it cannot ask for "
            f"{', '.join(rejected)}"
        )
    reason = " ".join(str(asked.get("reason", "")).split())[:400]
    return site, fields, reason or f"a credential for {site}"


def link(request: CredentialRequest, env: dict[str, str] | None = None) -> str:
    return request.link(public_base_url(env))


def answered(queue_dir: str | Path | None, request_id: str) -> bool:
    """Whether the person has filled the form. A missing request is not answered."""
    try:
        return store(queue_dir).fulfilled(request_id)
    except FlowError:
        return False


def pending(queue_dir: str | Path | None) -> list[CredentialRequest]:
    try:
        return store(queue_dir).pending()
    except FlowError:
        return []


def values(request_id: str, env: dict[str, str] | None = None) -> dict[str, str]:
    """The credential the page wrote, read from the vault by name, in memory."""
    from .vault_client import OpenBaoClient, VaultError_, config_from_env

    environ = dict(os.environ if env is None else env)
    try:
        config = config_from_env(environ)
    except VaultError_ as exc:
        raise FlowError(str(exc)) from None
    if config is None:
        raise FlowError("no vault is configured, so the credential could not be read back")
    try:
        return OpenBaoClient(config).get_fields(f"{CREDENTIAL_PREFIX}{request_id}")
    except VaultError_ as exc:
        raise FlowError(str(exc)) from None


def references(request_id: str, fields: tuple[str, ...] | None = None) -> dict[str, str]:
    """Field name -> ``secret://NAME/FIELD``, the only form the browser accepts.

    The names are not secrets: they are how the page is told which stored value to type, and
    they are what the run records instead of the values.
    """
    names = fields or ("username", "password")
    return {name: f"secret://{CREDENTIAL_PREFIX}{request_id}/{name}" for name in names}


def resolve(reference: str, env: dict[str, str] | None = None) -> str:
    """Resolve one ``secret://NAME/FIELD`` reference to its value, at the moment of use."""
    if not reference.startswith("secret://"):
        raise FlowError(f"a reference is secret://NAME/FIELD, not {reference!r}")
    name, _, field = reference[len("secret://"):].partition("/")
    if not name or not field:
        raise FlowError(f"a reference is secret://NAME/FIELD, not {reference!r}")
    request_id = name[len(CREDENTIAL_PREFIX):] if name.startswith(CREDENTIAL_PREFIX) else ""
    if not request_id:
        raise FlowError(f"{name} is not a credential the page wrote")
    stored = values(request_id, env)
    if field not in stored:
        raise FlowError(f"the credential holds no field named {field!r}")
    return stored[field]


def browser_callable(browser: Any, env: dict[str, str] | None = None) -> Callable[[Action], dict[str, Any]]:
    """Adapt a :class:`orchestra.webbrowser.WebBrowser` to what :func:`webactions.perform` wants.

    The action carries selectors per field; the reference for each is resolved here, from the
    vault, so the value never appears in the action, in a record, or in a prompt.
    """

    def act(action: Action) -> dict[str, Any]:
        if not action.selectors:
            # Nothing to fill: a plain visit is what the browser route can do for a read, and
            # it is worth doing - a page that refuses an API call often renders fine. For a
            # write, webactions refuses before it gets here, because a visit is not the action.
            page = browser.navigate(action.url)
            return {
                "url": page.get("url", action.url),
                "title": page.get("title", ""),
                "status": int(page.get("status", 0) or 0),
                "text": page.get("text", ""),
                "login": bool(page.get("login")),
            }
        if not action.credential:
            raise FlowError("a form action needs the credential request id it fills from")
        mapping = {selector: f"secret://{CREDENTIAL_PREFIX}{action.credential}/{name}"
                   for name, selector in action.selectors.items()}
        return browser.act(action.url, mapping, submit=action.submit, resolve=resolve)

    return act


def note_for_the_model(request: CredentialRequest, env: dict[str, str] | None = None) -> dict[str, Any]:
    """What the run hands the model: the ask, the link, and never a value."""
    return {
        "needs_credentials": True,
        "request_id": request.id,
        "site": request.site,
        "fields": list(request.fields),
        "reason": request.reason,
        "link": link(request, env),
        "expires_at": request.expires_at,
        "next": (
            "Show this link to the person and wait. When they have filled it, call the same "
            "action again: the credential is read from the vault, not from you."
        ),
    }
