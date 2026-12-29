"""A read-only console for the catalog.

Two ways to look at the same data:

* ``orchestra serve`` - a small HTTP server, for browsing while the stack runs;
* ``orchestra export`` - the same pages written as static HTML, which is what you
  use inside the isolated container, where no port can be published.

The console only reads. It opens the catalog read-only, never appends, and never
touches a run directory beyond reading ``registry.json`` and ``report.md``.
"""

from __future__ import annotations

import html
import json
import re
import sqlite3
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from .catalog import Catalog, open_catalog

CSS = """
:root { color-scheme: dark; }
* { box-sizing: border-box; }
body { margin: 0; font: 14px/1.5 ui-sans-serif, system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
       background: #0f1116; color: #e6e8ee; }
a { color: #8ab4ff; text-decoration: none; }
a:hover { text-decoration: underline; }
header { padding: 18px 28px; border-bottom: 1px solid #23262f; display: flex; gap: 24px; align-items: baseline;
         flex-wrap: wrap; }
header h1 { font-size: 16px; margin: 0; letter-spacing: .2px; }
header nav a { margin-right: 16px; color: #a7adba; }
header nav a.active { color: #e6e8ee; border-bottom: 2px solid #8ab4ff; padding-bottom: 2px; }
main { padding: 24px 28px 60px; max-width: 1180px; }
h2 { font-size: 15px; text-transform: uppercase; letter-spacing: .08em; color: #9aa2b1; margin: 28px 0 10px; }
h3 { font-size: 14px; margin: 20px 0 8px; color: #cdd3df; }
table { border-collapse: collapse; width: 100%; font-size: 13px; }
th, td { text-align: left; padding: 7px 10px; border-bottom: 1px solid #1d2027; vertical-align: top; }
th { color: #8f97a6; font-weight: 600; font-size: 12px; text-transform: uppercase; letter-spacing: .05em;
     white-space: nowrap; }
td:first-child { white-space: nowrap; }
tbody tr:hover { background: #151922; }
code, .mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; }
.muted { color: #79818f; }
.pill { display: inline-block; padding: 1px 8px; border-radius: 999px; font-size: 11px; border: 1px solid #2c313c; }
.ok { color: #6ee7a8; border-color: #1f4d36; background: #10251a; }
.bad { color: #ff9b9b; border-color: #4d2121; background: #2a1212; }
.warn { color: #ffd479; border-color: #4d3d1f; background: #251f10; }
.cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 12px; }
.card { border: 1px solid #23262f; border-radius: 8px; padding: 12px 14px; background: #12151c; }
.card .v { font-size: 22px; font-weight: 600; }
.card .l { color: #79818f; font-size: 12px; text-transform: uppercase; letter-spacing: .06em; }
pre { background: #0b0d12; border: 1px solid #23262f; border-radius: 8px; padding: 12px; overflow-x: auto;
      white-space: pre-wrap; word-break: break-word; font-size: 12px; }
details { border: 1px solid #1d2027; border-radius: 8px; padding: 8px 12px; margin-bottom: 8px; background: #12151c; }
summary { cursor: pointer; }
footer { padding: 0 28px 40px; color: #5f6673; font-size: 12px; }
"""


def esc(value: Any) -> str:
    return html.escape(str(value if value is not None else ""))


def pill(text: str, kind: str = "") -> str:
    return f'<span class="pill {kind}">{esc(text)}</span>'


def status_pill(status: str) -> str:
    kind = {"accepted": "ok", "running": "warn", "incomplete": "warn", "blocked": "bad", "failed": "bad"}.get(
        status, ""
    )
    return pill(status or "?", kind)


@dataclass
class Page:
    title: str
    body: str
    active: str = ""


class Console:
    """Renders the catalog as HTML. Read-only by construction."""

    def __init__(self, workspace: Path) -> None:
        self.workspace = Path(workspace)
        self.catalog_path = self.workspace / "catalog.sqlite"

    # -- data ---------------------------------------------------------------
    def _catalog(self) -> Catalog:
        return open_catalog(self.workspace)

    def _run_json(self, session_id: str) -> dict[str, Any]:
        path = self.workspace / "runs" / session_id / "registry.json"
        if not path.is_file():
            return {}
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return {}

    def _report_excerpt(self, session_id: str) -> str:
        path = self.workspace / "runs" / session_id / "report.md"
        if not path.is_file():
            return ""
        return path.read_text(encoding="utf-8")

    # -- layout -------------------------------------------------------------
    def _shell(self, page: Page) -> str:
        nav = [
            ("/", "Sessions", "sessions"),
            ("/agents", "Agents", "agents"),
            ("/skills", "Skills", "skills"),
            ("/chain", "Chain", "chain"),
        ]
        links = "".join(
            f'<a href="{href}" class="{"active" if key == page.active else ""}">{esc(label)}</a>'
            for href, label, key in nav
        )
        return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(page.title)} - orchestra catalog</title>
<style>{CSS}</style></head>
<body>
<header>
  <h1>orchestra catalog</h1>
  <nav>{links}</nav>
  <span class="muted mono">{esc(self.workspace)}</span>
</header>
<main>{page.body}</main>
<footer>Read-only view of the append-only catalog. Nothing on this page can modify a session.</footer>
</body></html>"""

    # -- pages --------------------------------------------------------------
    def page_sessions(self) -> Page:
        catalog = self._catalog()
        try:
            sessions = catalog.sessions()
            chain = catalog.verify()
            counts = catalog.counts()
        finally:
            catalog.close()

        cards = f"""<div class="cards">
  <div class="card"><div class="v">{counts['sessions']}</div><div class="l">sessions</div></div>
  <div class="card"><div class="v">{counts['agents']}</div><div class="l">agent versions</div></div>
  <div class="card"><div class="v">{counts['skills']}</div><div class="l">skill versions</div></div>
  <div class="card"><div class="v">{counts['exchanges']}</div><div class="l">exchanges</div></div>
  <div class="card"><div class="v">{pill('intact' if chain.intact else 'broken', 'ok' if chain.intact else 'bad')}</div>
    <div class="l">chain ({chain.rows} rows)</div></div>
</div>"""

        rows = []
        for session in sessions:
            rows.append(
                f"""<tr>
  <td><a href="/session/{esc(session['id'])}"><span class="mono">{esc(session['id'])}</span></a></td>
  <td>{status_pill(session['status'])}</td>
  <td>{esc(session['units_accepted'])}/{esc(session['units_total'])}</td>
  <td>{esc(session['attempts'])}</td>
  <td>{esc(session['tokens'])}</td>
  <td class="mono">{esc((session['reused_skill'] or '-'))}</td>
  <td class="mono">{esc((session['produced_skill'] or '-'))}</td>
  <td class="muted">{esc(session['started_at'])}</td>
</tr>"""
            )
        table = f"""<table>
<thead><tr><th>session</th><th>status</th><th>units</th><th>attempts</th><th>tokens</th>
<th>reused skill</th><th>produced skill</th><th>started</th></tr></thead>
<tbody>{''.join(rows) or '<tr><td colspan="8" class="muted">no session yet: run the demo</td></tr>'}</tbody>
</table>"""
        return Page("Sessions", cards + "<h2>Sessions</h2>" + table, "sessions")

    def page_session(self, session_id: str) -> Page | None:
        catalog = self._catalog()
        try:
            session = catalog.session(session_id)
            exchanges = catalog.exchanges(session_id)
        finally:
            catalog.close()
        if session is None:
            if not exchanges:
                return None
            # A session can exist in the log without a start event (a crashed run, an
            # older catalog): show what the chain has rather than a 404.
            session = {
                "id": session_id,
                "task": "(no session_started event)",
                "status": "unknown",
                "provider": "",
                "model_lead": "",
                "model_worker": "",
                "started_at": exchanges[0].ts,
                "ended_at": exchanges[-1].ts,
                "units_total": 0,
                "units_accepted": 0,
                "attempts": 0,
                "tokens": sum(exchange.tokens_in + exchange.tokens_out for exchange in exchanges),
                "reused_skill": None,
                "produced_skill": None,
            }

        run = self._run_json(session_id)
        units = run.get("tasks", [])
        unit_rows = "".join(
            f"""<tr><td class="mono">{esc(unit.get('id'))}</td>
<td>{status_pill(str(unit.get('status')))}</td>
<td>{esc(unit.get('attempts'))}</td>
<td class="mono">{esc(unit.get('verdict') or '-')}</td>
<td class="mono muted">{esc(unit.get('deliverable'))}</td></tr>"""
            for unit in units
        )

        timeline = []
        for exchange in exchanges:
            head = " ".join((exchange.response or "").split())
            if head in {"{", "[", ""}:
                head = " ".join((exchange.prompt or "").split())[:110]
            head = head[:110] + ("..." if len(head) > 110 else "")
            timeline.append(
                f"""<details>
<summary><span class="mono muted">#{exchange.seq}</span>
  {pill(exchange.kind, 'ok' if exchange.kind in {'session_finished', 'skill_registered'} else '')}
  <strong>{esc(exchange.actor)}</strong>
  <span class="muted mono">{esc(exchange.model)}</span>
  <span class="muted">in {exchange.tokens_in} / out {exchange.tokens_out}</span>
  <span class="muted mono">sha {esc(exchange.hash[:10])}</span>
  <div class="muted">{esc(head)}</div>
</summary>
<h3>prompt</h3><pre>{esc(exchange.prompt[:4000])}</pre>
<h3>response</h3><pre>{esc(exchange.response[:6000])}</pre>
<p class="muted mono">prev {esc(exchange.prev_hash[:16])} &rarr; hash {esc(exchange.hash)}</p>
</details>"""
            )

        report = self._report_excerpt(session_id)
        body = f"""<div class="cards">
  <div class="card"><div class="v">{status_pill(session['status'])}</div><div class="l">status</div></div>
  <div class="card"><div class="v">{esc(session['units_accepted'])}/{esc(session['units_total'])}</div><div class="l">units accepted</div></div>
  <div class="card"><div class="v">{esc(session['attempts'])}</div><div class="l">attempts</div></div>
  <div class="card"><div class="v">{esc(session['tokens'])}</div><div class="l">tokens</div></div>
  <div class="card"><div class="v">{len(exchanges)}</div><div class="l">exchanges</div></div>
</div>
<h2>Session</h2>
<table><tbody>
<tr><th>task</th><td>{esc(session['task'])}</td></tr>
<tr><th>provider</th><td class="mono">{esc(session['provider'])}</td></tr>
<tr><th>models</th><td class="mono">lead {esc(session['model_lead'])} / worker {esc(session['model_worker'])}</td></tr>
<tr><th>started</th><td class="mono">{esc(session['started_at'])}</td></tr>
<tr><th>ended</th><td class="mono">{esc(session['ended_at'] or '-')}</td></tr>
<tr><th>reused skill</th><td class="mono">{esc(session['reused_skill'] or '-')}</td></tr>
<tr><th>produced skill</th><td class="mono">{esc(session['produced_skill'] or '-')}</td></tr>
</tbody></table>
<h2>Units</h2>
<table><thead><tr><th>unit</th><th>status</th><th>attempts</th><th>verdict</th><th>deliverable</th></tr></thead>
<tbody>{unit_rows or '<tr><td colspan="5" class="muted">no unit recorded</td></tr>'}</tbody></table>
<h2>Exchanges ({len(exchanges)})</h2>
{''.join(timeline) or '<p class="muted">no exchange recorded</p>'}
<h2>Report</h2>
<details><summary>report.md</summary><pre>{esc(report[:12000])}</pre></details>"""
        return Page(f"Session {session_id}", body, "sessions")

    def page_agents(self) -> Page:
        catalog = self._catalog()
        try:
            agents = catalog.agents()
        finally:
            catalog.close()
        rows = "".join(
            f"""<tr><td><strong>{esc(agent['role'])}</strong></td>
<td class="mono">v{esc(agent['version'])}</td>
<td class="mono">{esc(agent['model'] or '-')}</td>
<td class="mono muted">{esc(agent['prompt_path'])}</td>
<td class="mono">{esc(agent['prompt_sha'][:16])}</td>
<td class="mono muted">{esc(', '.join(agent['tools']))}</td>
<td class="muted mono">{esc(agent['created_at'])}</td></tr>"""
            for agent in agents
        )
        body = f"""<p class="muted">Each row is a prompt version the orchestrator can re-consume.
A changed prompt file becomes a new version; the digest is what a session points at.</p>
<table><thead><tr><th>role</th><th>version</th><th>model</th><th>prompt</th><th>prompt sha256</th><th>tools</th><th>registered</th></tr></thead>
<tbody>{rows or '<tr><td colspan="7" class="muted">no agent registered yet</td></tr>'}</tbody></table>"""
        return Page("Agents", body, "agents")

    def page_skills(self) -> Page:
        catalog = self._catalog()
        try:
            skills = catalog.skills()
        finally:
            catalog.close()
        rows = "".join(
            f"""<tr><td><strong>{esc(skill['name'])}</strong></td>
<td class="mono">v{esc(skill['version'])}</td>
<td>{pill(skill['gate'], 'ok' if skill['gate'] == 'passed' else 'bad')}</td>
<td class="mono">{esc(skill['task_kind'])}</td>
<td class="muted">{esc(skill['description'][:120])}</td>
<td class="mono muted">{esc(skill['path'])}</td>
<td class="mono">{esc(skill['digest'][:16])}</td>
<td class="mono muted">{esc(skill['session_id'])}</td></tr>"""
            for skill in skills
        )
        body = f"""<p class="muted">Only a skill whose gate passed can be reused by a later session.
The digest is the sha256 of its SKILL.md, so a version identifies an exact text.</p>
<table><thead><tr><th>name</th><th>version</th><th>gate</th><th>task kind</th><th>description</th><th>path</th><th>digest</th><th>session</th></tr></thead>
<tbody>{rows or '<tr><td colspan="8" class="muted">no skill registered yet</td></tr>'}</tbody></table>"""
        return Page("Skills", body, "skills")

    def page_chain(self) -> Page:
        catalog = self._catalog()
        try:
            chain = catalog.verify()
            exchanges = catalog.exchanges()
        finally:
            catalog.close()
        rows = "".join(
            f"""<tr><td class="mono">{exchange.seq}</td>
<td class="mono muted">{esc(exchange.session_id)}</td>
<td>{esc(exchange.kind)}</td><td>{esc(exchange.actor)}</td>
<td class="mono">{esc(exchange.hash[:16])}</td>
<td class="mono muted">{esc(exchange.prev_hash[:16])}</td></tr>"""
            for exchange in exchanges[-200:]
        )
        body = f"""<div class="cards">
  <div class="card"><div class="v">{pill('intact' if chain.intact else 'broken', 'ok' if chain.intact else 'bad')}</div>
    <div class="l">chain status</div></div>
  <div class="card"><div class="v">{chain.rows}</div><div class="l">rows</div></div>
  <div class="card"><div class="v mono" style="font-size:11px;word-break:break-all">{esc(chain.head)}</div>
    <div class="l">head hash</div></div>
</div>
<p class="muted">Each row stores the hash of the row before it, over its own content. Recomputing the
chain detects any edit. To detect a rewrite of the whole file you must anchor this head hash
somewhere the agents cannot write: that is the one guarantee a local file cannot give.</p>
<table><thead><tr><th>seq</th><th>session</th><th>kind</th><th>actor</th><th>hash</th><th>prev</th></tr></thead>
<tbody>{rows or '<tr><td colspan="6" class="muted">empty chain</td></tr>'}</tbody></table>"""
        return Page("Chain", body, "chain")

    # -- routing ------------------------------------------------------------
    def render(self, path: str) -> tuple[int, str]:
        route = unquote(urlparse(path).path).rstrip("/") or "/"
        if route == "/":
            return 200, self._shell(self.page_sessions())
        if route == "/agents":
            return 200, self._shell(self.page_agents())
        if route == "/skills":
            return 200, self._shell(self.page_skills())
        if route == "/chain":
            return 200, self._shell(self.page_chain())
        if route.startswith("/session/"):
            page = self.page_session(route.split("/", 2)[2])
            if page is None:
                return 404, self._shell(Page("Not found", "<p>unknown session</p>"))
            return 200, self._shell(page)
        if route.startswith("/api/"):
            return 200, json.dumps(self.api(route), indent=2)
        return 404, self._shell(Page("Not found", "<p>no such page</p>"))

    def api(self, route: str) -> Any:
        catalog = self._catalog()
        try:
            if route == "/api/sessions":
                return catalog.sessions()
            if route == "/api/agents":
                return catalog.agents()
            if route == "/api/skills":
                return catalog.skills()
            if route == "/api/chain":
                return catalog.verify().as_dict()
            if route.startswith("/api/session/"):
                session_id = route.split("/", 3)[3]
                return {
                    "session": catalog.session(session_id),
                    "exchanges": [exchange.as_dict() for exchange in catalog.exchanges(session_id)],
                }
        finally:
            catalog.close()
        return {"error": "unknown endpoint"}

    # -- export -------------------------------------------------------------
    def export(self, out_dir: Path) -> list[Path]:
        """Write the console as static HTML (works where no port can be published)."""
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        written: list[Path] = []

        def write(name: str, page: Page) -> None:
            target = out / name
            target.write_text(self._shell(page), encoding="utf-8")
            written.append(target)

        write("index.html", self.page_sessions())
        write("agents.html", self.page_agents())
        write("skills.html", self.page_skills())
        write("chain.html", self.page_chain())

        catalog = self._catalog()
        try:
            session_ids = [session["id"] for session in catalog.sessions()]
        finally:
            catalog.close()
        for session_id in session_ids:
            page = self.page_session(session_id)
            if page is not None:
                write(f"session-{session_id}.html", page)

        # Relative links so the export can be opened from disk or moved around.
        for path in written:
            text = path.read_text(encoding="utf-8")
            text = re.sub(r'href="/session/([^"]+)"', r'href="session-\1.html"', text)
            text = text.replace('href="/agents"', 'href="agents.html"')
            text = text.replace('href="/skills"', 'href="skills.html"')
            text = text.replace('href="/chain"', 'href="chain.html"')
            text = text.replace('href="/"', 'href="index.html"')
            path.write_text(text, encoding="utf-8")
        return written


class _Handler(BaseHTTPRequestHandler):
    console: Console

    def do_GET(self):  # noqa: N802
        status, body = self.console.render(self.path)
        payload = body.encode("utf-8")
        self.send_response(status)
        content_type = "application/json" if self.path.startswith("/api/") else "text/html"
        self.send_header("Content-Type", f"{content_type}; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):  # keep the terminal readable
        pass


def serve(workspace: Path, host: str = "127.0.0.1", port: int = 8080) -> ThreadingHTTPServer:
    console = Console(workspace)
    if not console.catalog_path.is_file():
        raise FileNotFoundError(
            f"no catalog at {console.catalog_path}: run the demo first, then open the console"
        )
    handler = type("ConsoleHandler", (_Handler,), {"console": console})
    return ThreadingHTTPServer((host, port), handler)


def catalog_stats(workspace: Path) -> dict[str, Any]:
    """Used by the CLI to print a summary without rendering HTML."""
    path = Path(workspace) / "catalog.sqlite"
    if not path.is_file():
        return {"error": "no catalog yet"}
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        counts = {
            table: connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("exchanges", "sessions", "agents", "skills")
        }
    finally:
        connection.close()
    catalog = open_catalog(Path(workspace))
    try:
        chain = catalog.verify()
    finally:
        catalog.close()
    return {"counts": counts, "chain": chain.as_dict()}
