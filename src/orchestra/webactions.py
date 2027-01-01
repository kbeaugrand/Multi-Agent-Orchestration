"""One action, two routes: the API first, the browser when the API is refused (#229).

A site that offers an API answers it; a site that does not answers something else - a login
page, a challenge, an HTML page where JSON was promised, or a flat refusal. Stopping there
makes the run report "the API did not work" for something a browser would have done in one
click. So the same intent is tried twice:

* **API first**, through the allowlist proxy, with the same door and the same recorded
  decision as any other fetch;
* **browser second**, when the first answer says a person's browser would get through: a
  refusal code a session would not hit (401, 403, 405, 429), a redirect to a login page, or a
  body that is not what the action asked for.

The second route can reach a login form, and that is where this module stops guessing: it
raises :class:`NeedsCredentials` with the site and the fields, and the caller asks the person
through the page that writes the vault (#229). The value never enters this module, the model's
context, or the action's record - the browser is handed a *name* to resolve from the vault.

Two limits are deliberate: the fallback happens once per action (no loop, no retry storm), and
a deployment can turn it off (`ORCH_WEB_FALLBACK=off`), in which case an API refusal stays an
API refusal.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from .webfetch import FetchRefused
from .webrefusal import LayerRefused

#: What counts as an answer for an action. `json` means "a document that parses as JSON",
#: `text` means "a body that is not an error page", `any` means "any 2xx".
EXPECTATIONS = ("json", "text", "any")
#: Codes a browser session would not hit the way a bare API call does: they are the site
#: saying "not like this", not "not ever".
BROWSER_CODES = frozenset({401, 403, 405, 418, 429})
#: A rate limit is the site asking for less, so the browser is not the answer: trying again
#: from another route is how a run turns "slow down" into "blocked".
RATE_LIMIT_CODES = frozenset({429})
#: Methods that do not change anything, and can therefore be tried twice without a second
#: side effect.
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
#: A redirect to one of these is a login wall, whatever the code was.
LOGIN_HINTS = ("login", "signin", "sign-in", "auth", "sso", "session/new")


class ActionRefused(LayerRefused):
    """The action did not happen, and the message says what each route answered.

    An action is refused after both routes have had their say, so the layer that stopped it is
    the last one: the call went through and what came back is not the answer (a 202, a login
    page, HTML where JSON was promised) - or the route that would have answered was not there
    to take it (#237). Either way the layer, the site and the fix travel with the message, so a
    trace of nine refusals says which one to change.
    """

    def __init__(
        self,
        message: str,
        *,
        layer: str = "answer",
        fix: str = "",
        target: str = "",
        tool: str = "webaction",
    ) -> None:
        super().__init__(message, layer=layer, fix=fix, target=target, tool=tool)


class NeedsCredentials(RuntimeError):
    """The browser reached a login form. The caller asks the person, then retries."""

    def __init__(self, site: str, fields: tuple[str, ...], reason: str) -> None:
        super().__init__(reason)
        self.site = site
        self.fields = fields
        self.reason = reason


@dataclass(frozen=True)
class Action:
    """What the run wants to happen, independent of how it happens."""

    method: str
    url: str
    #: The API route's body: form fields, or a JSON document. Never a credential.
    fields: Mapping[str, str] = field(default_factory=dict)
    #: The browser route's map, field name -> CSS selector, and the control that submits it.
    selectors: Mapping[str, str] = field(default_factory=dict)
    submit: str = ""
    #: What an answer looks like. `json` is the default because an API that answers with a
    #: login page is the case this module exists for.
    expect: str = "json"
    #: The credential request a form route fills from (#229). The id, never a value: the
    #: browser resolves `secret://` references from the vault at the moment it types them.
    credential: str = ""

    def __post_init__(self) -> None:
        if self.expect not in EXPECTATIONS:
            raise ActionRefused(
                f"expect must be one of {EXPECTATIONS}, got {self.expect!r}",
                layer="tool", target=self.url,
                fix=f"pass expect as one of {', '.join(EXPECTATIONS)}",
            )
        if not self.url.startswith(("http://", "https://")):
            raise ActionRefused(
                "only http and https are accepted", layer="tool", target=self.url,
                fix="pass the action an absolute http or https URL",
            )
        if not self.method:
            raise ActionRefused(
                "an action needs a method", layer="tool", target=self.url,
                fix="pass the action its HTTP method, such as GET or POST",
            )

    @property
    def site(self) -> str:
        return urlsplit(self.url).hostname or self.url

    @property
    def is_write(self) -> bool:
        """Whether this action changes something on the site, which makes a retry dangerous."""
        return self.method.upper() not in SAFE_METHODS

    @property
    def has_form_route(self) -> bool:
        """Whether the browser knows *what to submit*, not just where to go."""
        return bool(self.selectors) and bool(self.credential)


@dataclass(frozen=True)
class Outcome:
    """What happened, and why the other route was not the one that answered."""

    route: str
    status: int
    text: str
    url: str
    api_reason: str = ""
    browser_reason: str = ""

    def record(self) -> dict[str, Any]:
        """What a run writes into its trace: no body, no field value, just the decisions."""
        return {
            "route": self.route,
            "status": self.status,
            "url": self.url,
            "api_reason": self.api_reason,
            "browser_reason": self.browser_reason,
        }


def _field(page: Any, name: str) -> Any:
    """A page's field, whether it came back as a dataclass or as a dict (`webfetch.fetch`)."""
    if isinstance(page, Mapping):
        return page.get(name)
    return getattr(page, name, None)


def _answers(page: Any, action: Action) -> bool:
    """Whether what came back is what the action asked for, not a wall in front of it."""
    status = int(_field(page, "status") or 0)
    if not 200 <= status < 300:
        return False
    if action.expect == "any":
        return True
    text = str(_field(page, "text") or "")
    if action.expect == "json":
        import json

        try:
            json.loads(text)
        except (ValueError, TypeError):
            return False
        return True
    return bool(text.strip())


def _api_reason(page: Any, action: Action) -> str:
    """What the API answered, in the terms a person needs to act on it (#237).

    The content type travels with the status: "202" alone leaves the reader guessing whether the
    site queued the work or a proxy answered something else, and "202 text/html" says it plainly.
    """
    status = int(_field(page, "status") or 0)
    kind = str(_field(page, "content_type") or "").strip()
    as_said = f" ({kind})" if kind else ""
    if status in BROWSER_CODES:
        return f"the API answered {status}{as_said}"
    if 300 <= status < 400:
        return f"the API redirected ({status}){as_said}"
    if not 200 <= status < 300:
        return f"the API answered {status}{as_said}"
    return f"the API answered {status} with something that is not {action.expect}{as_said}"


def _looks_like_a_login(result: Mapping[str, Any]) -> bool:
    """The sidecar says so directly, or the page it landed on says it in its own words."""
    if result.get("login") is True:
        return True
    url = str(result.get("url", "")).lower()
    return any(hint in url for hint in LOGIN_HINTS)


def answer_wall(
    *,
    text: str = "",
    status: int = 0,
    url: str = "",
    is_error: bool = False,
    expect: str = "json",
) -> tuple[str, str]:
    """Whether what came back is a wall in front of the answer, and the fix (#237).

    The MCP route has no second route to fall back to: the tool a unit was granted is the only
    one it has, so the answer it got is judged here rather than handed back as if it were the
    answer. Returns ``("", "")`` when the answer is an answer.
    """
    site = urlsplit(url).hostname or url
    where = f" {site}" if site else ""
    if is_error:
        return "answer", (
            "the tool answered with an error; read its message and give the unit the argument "
            "or the contract it is missing"
        )
    if status in BROWSER_CODES or 300 <= status < 400:
        return "answer", (
            f"the site{where} answered {status}, which a signed-in browser would get past: save "
            "the credential through the console's credential page, then repeat the action"
        )
    if status == 202:
        return "answer", (
            f"the site{where} accepted the call and answered 202: the work is queued, not done, "
            "so poll the site's own status instead of reporting it as finished"
        )
    if url and any(hint in url.lower() for hint in LOGIN_HINTS):
        return "answer", (
            f"the browser landed on a sign-in page{where}: save the credential through the "
            "console's credential page, then repeat the action"
        )
    body = text.lstrip()
    if expect == "json" and body and not body.startswith(("{", "[")):
        return "answer", (
            "what came back is not JSON - a page where the action asked for a document: read "
            "the site's own API, or do it through the browser with a form route"
        )
    return "", ""


def perform(
    action: Action,
    *,
    fetch: Callable[[Action], Any],
    browser: Callable[[Action], Mapping[str, Any]] | None = None,
    allow_browser: bool = True,
) -> Outcome:
    """Do the action the API way, or the browser way, and say which one answered.

    `fetch` performs the API call and returns something with `status` and `text` (the shape
    `webfetch.Page` has). `browser` drives the sidecar and returns its answer, including
    `url`, `status`, `text`, and `login` when it landed on a form.
    """
    api_error = ""
    try:
        page = fetch(action)
    except FetchRefused as exc:
        # A refusal happens before anything is dialled, so nothing was sent and trying the
        # browser cannot double anything.
        api_error = f"the API route refused: {exc}"
        page = None
    except Exception as exc:  # noqa: BLE001 - a route decision, not a crash
        if action.is_write:
            # The request may have reached the site and its answer may have been lost. Retrying
            # it - through any route - is how one order becomes two, so it stops here and says
            # the outcome is unknown.
            raise ActionRefused(
                f"the {action.method} may or may not have happened ({exc}); it is not retried, "
                "so check the site before repeating it",
                target=action.site,
                fix=f"open {action.site} and check whether the {action.method} landed before "
                    "running it again",
            ) from None
        api_error = f"the API route failed: {exc}"
        page = None
    if page is not None and _answers(page, action):
        return Outcome("api", int(_field(page, "status") or 0),
                       str(_field(page, "text") or ""), action.url)
    reason = api_error or _api_reason(page, action)

    if int(_field(page, "status") or 0) in RATE_LIMIT_CODES:
        raise ActionRefused(
            f"{reason}; a rate limit is not retried through the browser, that makes it worse",
            target=action.site,
            fix="wait for the site to lift the rate limit, or lower the rate of the run's web "
                "calls; no route answers a 429",
        )
    if not allow_browser:
        raise ActionRefused(
            f"{reason}; the browser fallback is off for this deployment",
            target=action.site,
            fix="set ORCH_WEB_FALLBACK=browser (it is off in this deployment), so a refused API "
                "has a second route",
        )
    if browser is None:
        raise ActionRefused(
            f"{reason}; no browser is available to fall back to", target=action.site,
            fix="start the browser sidecar and set ORCH_WEB_ENDPOINT to its host:port, so a "
                "refused API has a second route",
        )
    if action.is_write and not action.has_form_route:
        # A navigation is not the action. Answering with the page's text would let a run
        # report a write that never happened, so a write without a form route stops here.
        raise ActionRefused(
            f"{reason}; a {action.method} is not repeated through a browser without its form "
            "route (selectors and the credential request), so nothing was sent again",
            target=action.site,
            fix="give the action its form route - which selector each field goes into, what "
                "submits it, and the credential request that fills it",
        )

    answer = browser(action)
    if _looks_like_a_login(answer):
        if action.credential:
            # The credential was used and the site is still asking. Asking the person again with
            # the same value would be a loop, so this is a refusal that names the reason.
            raise ActionRefused(
                f"{action.site} refused the credential the person saved; it was not tried twice",
                target=action.site,
                fix=f"save the credential for {action.site} again: the one on file was refused",
            )
        raise NeedsCredentials(
            action.site,
            ("username", "password"),
            f"{action.site} asked for a sign-in before it would answer",
        )
    status = int(answer.get("status", 0) or 0)
    text = str(answer.get("text", "") or "")
    if not 200 <= status < 300 and status != 0:
        raise ActionRefused(
        f"{reason}; the browser answered {status}", target=action.site,
        fix=f"open {action.site} in a browser and read what it says about this action: both "
            "routes were refused",
    )
    return Outcome("browser", status, text, str(answer.get("url", action.url)),
                   api_reason=reason, browser_reason="the browser answered")
