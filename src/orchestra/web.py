"""A read-only console for the catalog.

Two ways to look at the same data:

* ``orchestra serve`` - a small HTTP server, for browsing while the stack runs;
* ``orchestra export`` - the same pages written as static HTML, which is what you
  use inside the isolated container, where no port can be published.

Per session the console draws three things, all derived from the log itself: the
exchange graph (who talked to whom), the timeline of the run's main steps, and the
raw exchanges with their hashes. A session that is still running refreshes itself.

The console only reads. It opens the catalog read-only, never appends, and never
touches a run directory beyond reading ``registry.json`` and ``report.md``.
"""

from __future__ import annotations

import html
import json
import os
import os as _os
import re
import secrets
import sqlite3
import time
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from .catalog import Catalog, CatalogUnavailable, catalog_path, open_catalog
from .console_stats import conversation

#: A live page reloads itself every couple of seconds. A reload throws away which
#: sections the person had opened, which made reading a running session impossible:
#: the section closed again under them. The state is kept in localStorage, per page, and
#: restored on load. Keys come from the markup (`data-key`), never from position, so a
#: new exchange does not shift which section is open.
OPEN_STATE_JS = """
(function () {
  var key = "orchestra-open:" + location.pathname;
  var state = {};
  try { state = JSON.parse(localStorage.getItem(key) || "{}"); } catch (e) { state = {}; }
  document.querySelectorAll("details[data-key]").forEach(function (section) {
    var id = section.getAttribute("data-key");
    if (Object.prototype.hasOwnProperty.call(state, id)) { section.open = !!state[id]; }
    section.addEventListener("toggle", function () {
      state[id] = section.open;
      try { localStorage.setItem(key, JSON.stringify(state)); } catch (e) { /* private mode */ }
    });
  });
})();
"""

#: The conversation updates in place (#366): poll the endpoint that already exists, append the
#: turns the page has not shown yet, and send the person's message without reloading. Written by
#: hand and kept small on purpose: this console has no build step and no dependency, and the page
#: still works with the form when the script does not run.
#: The application menu collapses, and remembers that it did (#389). A person who wants the width
#: for a conversation should not have to collapse it on every page.
APPRAIL_JS = """
(function () {
  var button = document.getElementById("rail-toggle");
  if (!button) { return; }
  var key = "orchestra-apprail";
  function apply(collapsed) {
    document.body.classList.toggle("rail-collapsed", collapsed);
    button.setAttribute("aria-expanded", collapsed ? "false" : "true");
    button.setAttribute("title", collapsed ? "show the menu" : "hide the menu");
  }
  try { apply(localStorage.getItem(key) === "off"); } catch (e) { /* private mode */ }
  button.addEventListener("click", function () {
    var collapsed = !document.body.classList.contains("rail-collapsed");
    apply(collapsed);
    try { localStorage.setItem(key, collapsed ? "off" : "on"); } catch (e) { /* private mode */ }
  });
})();
"""

CHAT_JS = """
(function () {
  var page = document.querySelector(".chatpage[data-run]");
  if (!page) { return; }
  var run = page.getAttribute("data-run");
  var live = page.getAttribute("data-live") === "1";
  var thread = page.querySelector(".messages");
  var form = page.querySelector("form.composer");
  var field = form ? form.querySelector("input[name=text]") : null;
  var note = page.querySelector(".composer-note");
  var picker = form ? form.querySelector("input[name=file]") : null;
  var chosen = document.getElementById("composer-chosen");
  var seen = thread ? thread.querySelectorAll(".msg").length : 0;

  // The thread scrolls inside its own box now that it fills the window (#389), so "at the
  // bottom" is a question about that box, not about the page.
  function atBottom() {
    if (!thread) { return true; }
    return thread.scrollHeight - thread.scrollTop - thread.clientHeight < 80;
  }
  function toBottom() {
    // Only the thread moves: scrolling the window too would take the header off the screen
    // now that the thread has its own scroll box (#389).
    if (thread) { thread.scrollTop = thread.scrollHeight; }
  }
  function bubble(turn) {
    var wrap = document.createElement("div");
    wrap.className = "msg " + (turn.speaker === "person" ? "me" : "them");
    var avatar = document.createElement("span");
    avatar.className = "avatar";
    avatar.setAttribute("aria-hidden", "true");
    avatar.textContent = turn.speaker === "person" ? "you" : "OR";
    var box = document.createElement("div");
    box.className = "bubble";
    var said = document.createElement("div");
    said.className = "said";
    // The server rendered and escaped this; without it, the text is shown as text.
    if (turn.html) { said.innerHTML = turn.html; } else { said.textContent = turn.text; }
    var meta = document.createElement("div");
    meta.className = "meta";
    var clock = document.createElement("span");
    clock.className = "mono";
    clock.textContent = (turn.at || "").slice(11, 16);
    meta.appendChild(clock);
    box.appendChild(said);
    box.appendChild(meta);
    wrap.appendChild(avatar);
    wrap.appendChild(box);
    return wrap;
  }
  function append(turns) {
    if (!thread || !turns.length) { return; }
    var stick = atBottom();
    turns.forEach(function (turn) { thread.appendChild(bubble(turn)); });
    if (stick) { toBottom(); }
  }
  function poll() {
    fetch("/api/chat/" + encodeURIComponent(run), {headers: {"Accept": "application/json"}})
      .then(function (response) { return response.ok ? response.json() : null; })
      .then(function (data) {
        if (!data || !data.turns) { return; }
        append(data.turns.slice(seen));
        seen = Math.max(seen, data.turns.length);
      })
      .catch(function () { /* a poll that fails is retried; the page keeps what it has */ });
  }
  if (picker && chosen) {
    picker.addEventListener("change", function () {
      var count = picker.files ? picker.files.length : 0;
      chosen.textContent = count === 0 ? "" : (count === 1 ? picker.files[0].name
                                                          : count + " files");
    });
  }
  function say(why) {
    if (note) { note.textContent = why; }
  }
  // The files go first, then the message that carries them: one form, one gesture (#389). Each
  // file is its own turn in the conversation, so a person sees which ones arrived (#372). A
  // refusal stops the rest and names the file, and the words stay in the box: sending them would
  // attach a set the person did not mean to send.
  function refused(name, reason, sent, total) {
    picker.value = "";
    if (chosen) { chosen.textContent = ""; }
    say(sent === 0
        ? "Nothing was sent: " + name + " was refused (" + reason + ")."
        : sent + " of " + total + " files were sent; " + name + " was refused (" + reason + ").");
  }
  function sendFiles(done) {
    var files = Array.prototype.slice.call(picker.files || []);
    if (!files.length) { done(); return; }
    var sent = 0;
    (function next(index) {
      if (index >= files.length) {
        picker.value = "";
        if (chosen) { chosen.textContent = ""; }
        done();
        return;
      }
      var data = new FormData();
      data.append("file", files[index]);
      var token = form.querySelector("input[name=csrf]");
      if (token) { data.append("csrf", token.value); }
      fetch(form.getAttribute("action") + "/attach", {method: "POST", body: data,
            headers: {"Accept": "application/json"}})
        .then(function (response) {
          if (response.ok) {
            sent += 1;
            poll();
            next(index + 1);
            return;
          }
          return response.json().then(function (body) {
            refused(files[index].name, (body && body.reason) || "the console did not say why",
                    sent, files.length);
          }).catch(function () {
            refused(files[index].name, "the console did not say why", sent, files.length);
          });
        })
        .catch(function () {
          refused(files[index].name, "the console did not answer", sent, files.length);
        });
    })(0);
  }
  if (form && field) {
    form.addEventListener("submit", function (event) {
      event.preventDefault();
      var said = field.value.trim();
      if (!said && !(picker && picker.files.length)) { return; }
      if (picker && picker.files.length) { sendFiles(function () { sendWords(); }); return; }
      sendWords();
    });
  }
  function sendWords() {
      var said = field.value.trim();
      if (!said) { field.focus(); return; }
      var body = new URLSearchParams();
      body.set("text", said);
      var token = form.querySelector("input[name=csrf]");
      if (token) { body.set("csrf", token.value); }
      fetch(form.getAttribute("action"), {method: "POST", body: body,
             headers: {"Content-Type": "application/x-www-form-urlencoded",
                       "Accept": "application/json"}})
        .then(function (response) {
          if (response.ok || response.redirected) {
            field.value = "";
            if (note) { note.textContent = ""; }
            poll();
          } else {
            // The console answers a refusal as data (#386). Guessing from the page told the
            // person "this run has no console" for every refusal, because every page contains
            // that phrase in its own script.
            return response.json().then(function (data) {
              if (note) {
                note.textContent = "The message was not sent. "
                  + ((data && data.reason) ? data.reason : "The console did not say why.");
              }
            }).catch(function () {
              if (note) { note.textContent = "The message was not sent: the console did not say why."; }
            });
          }
        })
        .catch(function () {
          if (note) { note.textContent = "The message was not sent: the console did not answer."; }
        });
      field.focus();
  }
  if (live) { window.setInterval(poll, 1500); }
  window.addEventListener("load", function () {
    if (atBottom()) { toBottom(); }
  });
})();
"""

CSS = """
:root { color-scheme: dark; }
* { box-sizing: border-box; }
/* Scrollbars, discreet (#393). The rails and the thread scroll all the time, and three bright
   bars beside a conversation read as clutter. Thin, dark, and they only brighten under the
   pointer; the track is the page's own background so nothing draws a box around it. */
* { scrollbar-width: thin; scrollbar-color: #262b36 transparent; }
*::-webkit-scrollbar { width: 9px; height: 9px; }
*::-webkit-scrollbar-track, *::-webkit-scrollbar-corner { background: transparent; }
*::-webkit-scrollbar-thumb { background: #23262f; border-radius: 9px;
                             border: 2px solid transparent; background-clip: content-box; }
*::-webkit-scrollbar-thumb:hover { background: #3a4150; background-clip: content-box; }
body { margin: 0; font: 14px/1.5 ui-sans-serif, system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
       background: #0f1116; color: #e6e8ee; }
a { color: #8ab4ff; text-decoration: none; }
a:hover { text-decoration: underline; }
/* The frame: a sidebar that lists every page, and the page itself beside it (#354). Two
   columns on a desktop, one on a phone, and the sidebar stops being sticky when it stacks. */
/* Three columns (#389): the conversations on the left, the page in the middle, the application
   menu on the right where it can be collapsed and remembered. */
body { display: grid; grid-template-columns: 252px minmax(0, 1fr) 196px; min-height: 100vh; }
body.rail-collapsed { grid-template-columns: 252px minmax(0, 1fr) 34px; }
.apprail { grid-column: 3; grid-row: 1; position: sticky; top: 0; height: 100vh; overflow: hidden; display: flex;
           flex-direction: column; gap: 14px; padding: 16px 10px; background: #0b0d12;
           border-left: 1px solid #23262f; }
.apprail nav { display: flex; flex-direction: column; gap: 16px; overflow-y: auto; }
.apprail .navgroup { display: flex; flex-direction: column; gap: 2px; margin: 0; }
.apprail .navgroup a { padding: 6px 8px; border-radius: 7px; color: #a7adba; font-size: 13px; }
.apprail .navgroup a:hover { background: #141922; color: #e6e8ee; text-decoration: none; }
.apprail .navgroup a.active { background: #182231; color: #e6e8ee; font-weight: 600; }
.apprail .collapse { align-self: flex-end; background: transparent; border: 1px solid #23262f;
                     color: #8f97a6; border-radius: 8px; padding: 2px 8px; font-size: 13px; }
.apprail .collapse:hover { color: #e6e8ee; border-color: #3d4a60; filter: none; }
body.rail-collapsed .apprail nav, body.rail-collapsed .apprail .railfoot { display: none; }
body.rail-collapsed .apprail .collapse { transform: rotate(180deg); }
aside.rail nav.threads { display: flex; flex-direction: column; gap: 2px; overflow-y: auto; }
aside.rail nav.threads a { display: flex; justify-content: space-between; gap: 8px; padding: 7px 8px;
  border-radius: 7px; color: #a7adba; font-size: 13px; }
aside.rail nav.threads a:hover { background: #141922; color: #e6e8ee; text-decoration: none; }
aside.rail nav.threads a.here { background: #182231; color: #e6e8ee; }
aside.rail nav.threads .t { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
aside.rail nav.threads .w { color: #5f6673; font-size: 11px; white-space: nowrap; }
aside.rail .empty { color: #5f6673; font-size: 12px; padding: 4px 8px; }
/* The composer holds the message and the + that opens the file picker (#389). */
.composer .plus { flex: 0 0 auto; width: 30px; height: 30px; border-radius: 50%;
  border: 1px solid #2b303c; background: #161b24; color: #cdd3df; display: flex;
  align-items: center; justify-content: center; font-size: 18px; line-height: 1; cursor: pointer; }
.composer .plus:hover { border-color: #8ab4ff; color: #fff; }
.composer .chosen { flex: 0 0 auto; font-size: 12px; color: #8ab4ff; max-width: 160px;
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.composer .chosen:empty { display: none; }
/* The thread fills the window and the composer stays at its bottom (#389). */
.chatpage.convo { height: calc(100vh - 116px); }
.chatpage.convo .messages { flex: 1 1 auto; overflow-y: auto; }
.chatpage.convo .composer { position: sticky; bottom: 0; }
aside.rail { grid-column: 1; grid-row: 1; position: sticky; top: 0; height: 100vh; overflow-y: auto; display: flex;
             flex-direction: column; gap: 14px; padding: 16px 12px; background: #0b0d12;
             border-right: 1px solid #23262f; }
aside.rail .brand { display: flex; align-items: center; gap: 9px; font-size: 15px; font-weight: 600;
                    letter-spacing: .2px; padding: 4px 8px; }
aside.rail .brand .dot { width: 8px; height: 8px; border-radius: 50%; background: #8ab4ff;
                         box-shadow: 0 0 10px rgba(138, 180, 255, .55); }
aside.rail .new { display: block; text-align: center; padding: 8px 10px; border-radius: 8px;
                  border: 1px solid #2b303c; background: #141922; color: #e6e8ee; font-size: 13px;
                  font-weight: 600; }
aside.rail .new:hover { border-color: #8ab4ff; text-decoration: none; }
aside.rail nav { display: flex; flex-direction: column; gap: 16px; }
aside.rail .navgroup { display: flex; flex-direction: column; gap: 2px; margin: 0; }
aside.rail .navgroup .group { padding: 0 8px 4px; }
aside.rail .navgroup a { display: block; padding: 7px 8px; border-radius: 7px; color: #a7adba;
                         font-size: 13px; }
aside.rail .navgroup a:hover { background: #141922; color: #e6e8ee; text-decoration: none; }
aside.rail .navgroup a.active { background: #182231; color: #e6e8ee; font-weight: 600; }
aside.rail .railfoot { margin-top: auto; font-size: 11px; word-break: break-all; padding: 0 8px; }
.page { grid-column: 2; grid-row: 1; display: flex; flex-direction: column; min-width: 0; }
/* On a phone the rail becomes a strip across the top: a stacked sidebar pushes the
   conversation below the fold, which is the one thing a chat must never do (#358). */
@media (max-width: 760px) {
  body, body.rail-collapsed { grid-template-columns: minmax(0, 1fr); }
  .apprail { display: none; }
  aside.rail, .page { grid-column: 1; grid-row: auto; }
  .chatpage.convo { height: auto; padding-bottom: 26px; }
  aside.rail { position: sticky; top: 0; z-index: 20; height: auto; flex-direction: row;
               align-items: center; gap: 8px; padding: 8px 10px; border-right: 0;
               border-bottom: 1px solid #23262f; overflow-x: auto; }
  aside.rail .brand { padding: 0 4px 0 0; white-space: nowrap; }
  aside.rail .new { padding: 6px 10px; white-space: nowrap; }
  aside.rail nav { flex-direction: row; gap: 4px; }
  aside.rail .navgroup { flex-direction: row; gap: 4px; }
  aside.rail .navgroup .group { display: none; }
  aside.rail .navgroup a { white-space: nowrap; padding: 6px 8px; }
  aside.rail .railfoot { display: none; }
  main { padding: 16px 14px 40px; }
  header { padding: 12px 14px; gap: 12px; }
  .msg { max-width: 92%; }
}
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
tr.refused td { color: #ffb4b4; }
.warn { color: #ffd479; border-color: #4d3d1f; background: #251f10; }
.alarm { padding: 10px 14px; border-radius: 10px; background: #2a1212; border: 1px solid #4d2121;
         color: #ffb4b4; margin: 0 0 16px; }
.live { color: #7dd3fc; border-color: #1d3f52; background: #0d2230; }
/* The chat (#356): an invitation on the front door, then conversations that read as
   conversations - bubbles, sides, times, and a composer that stays in reach. */
.chatpage { max-width: 820px; margin: 0 auto; display: flex; flex-direction: column; gap: 22px; }
.hero { padding: 28px 0 6px; }
.hero h2 { text-transform: none; letter-spacing: 0; font-size: 24px; color: #e6e8ee;
           margin: 0 0 18px; text-align: center; }
.crumbs { margin: 0; font-size: 12px; color: #79818f; }
.composer { display: flex; gap: 10px; align-items: center; padding: 10px 12px; margin: 0 0 18px;
            border: 1px solid #23262f; border-radius: 12px; background: #12151c; }
.composer .grow { flex: 1 1 auto; min-width: 0; }
.composer button { white-space: nowrap; }
.composer.big { padding: 10px; border-radius: 16px; margin: 0; box-shadow: 0 10px 30px rgba(0,0,0,.35); }
.composer.big input[type="text"] { padding: 14px 16px; font-size: 14px; border-radius: 12px;
                                   border-color: #2b303c; background: #0d1015; }
.composer.sticky { position: sticky; bottom: 16px; margin: 0; z-index: 5;
                   box-shadow: 0 10px 30px rgba(0,0,0,.5); background: #12151c; }
.hint { margin: 10px 2px 0; font-size: 12px; color: #79818f; }
.composer-note { margin: 8px 2px 0; font-size: 12px; color: #ffb4b4; }
.composer-note:empty { display: none; }
.threads { display: flex; flex-direction: column; gap: 6px; }
.thread { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 2px 12px;
          padding: 11px 14px; border: 1px solid #1d2027; border-radius: 10px; background: #12151c;
          color: #e6e8ee; }
a.thread:hover { border-color: #2b303c; background: #151a23; text-decoration: none; }
.thread .title { font-size: 14px; font-weight: 600; color: #e6e8ee; overflow: hidden;
                 text-overflow: ellipsis; white-space: nowrap; }
.thread .rid { grid-column: 1 / -1; font-size: 11px; color: #4d5361; overflow: hidden;
               text-overflow: ellipsis; white-space: nowrap; }
.thread .tid { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px;
               color: #8ab4ff; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.thread .meta { font-size: 11px; color: #5f6673; text-align: right; white-space: nowrap; }
.thread .meta .waiting { color: #ffd479; }
.thread .preview { grid-column: 1 / -1; font-size: 13px; color: #a7adba; overflow: hidden;
                   text-overflow: ellipsis; white-space: nowrap; }
/* The thread: bubbles that sit on a side, a small clock under each, and room to breathe. */
.messages { display: flex; flex-direction: column; gap: 18px; padding: 6px 2px 12px; }
.msg { display: flex; gap: 10px; align-items: flex-end; max-width: 74%; }
.msg.me { align-self: flex-end; flex-direction: row-reverse; }
.msg .avatar { flex: 0 0 auto; width: 26px; height: 26px; border-radius: 50%; background: #1c2432;
               color: #8ab4ff; display: flex; align-items: center; justify-content: center;
               font-size: 9px; font-weight: 700; letter-spacing: .04em; text-transform: uppercase; }
.msg.me .avatar { background: #1e3a5f; color: #dbe8ff; }
.msg .bubble { border-radius: 16px; padding: 11px 15px; background: #171b24; min-width: 0;
               border: 1px solid #1f2531; }
.msg.me .bubble { background: #1d3552; border-color: #27456b; border-bottom-right-radius: 5px; }
.msg.them .bubble { border-bottom-left-radius: 5px; }
.msg .meta { font-size: 10px; color: #6b7280; margin-top: 5px; display: flex; gap: 8px;
             align-items: center; }
.msg.me .meta { justify-content: flex-end; }
.msg .said { white-space: pre-wrap; overflow-wrap: anywhere; line-height: 1.55; }
/* A rendered message: the markdown people type, and nothing more (#368). */
.msg .said p { margin: 0 0 8px; }
.msg .said p:last-child { margin-bottom: 0; }
.msg .said h2, .msg .said h3, .msg .said h4 { text-transform: none; letter-spacing: 0;
  font-size: 15px; color: #e6e8ee; margin: 10px 0 6px; }
.msg .said ul, .msg .said ol { margin: 6px 0 8px; padding-left: 22px; }
.msg .said li { margin: 2px 0; }
.msg .said code { background: #0d1015; border: 1px solid #23262f; border-radius: 5px;
  padding: 1px 5px; }
.msg .said pre { background: #0b0d12; border: 1px solid #23262f; border-radius: 10px;
  padding: 12px 14px; overflow-x: auto; margin: 8px 0; white-space: pre; }
.msg .said pre code { background: none; border: 0; padding: 0; font-size: 12px; line-height: 1.5; }
.msg .said a { color: #8ab4ff; text-decoration: underline; }
.msg .said blockquote { margin: 8px 0; padding: 6px 12px; border-left: 3px solid #3b4a63;
  background: #10141b; border-radius: 0 8px 8px 0; color: #cdd3df; }
.said-file { font-size: 13px; color: #cdd3df; margin-top: 6px; }
.said-file a { color: #8ab4ff; }
.shot img { display: block; max-width: 100%; max-height: 320px; border-radius: 10px;
            border: 1px solid #23262f; }
.starting { display: flex; gap: 14px; align-items: flex-start; padding: 14px 16px;
  border-radius: 12px; border: 1px solid #1d3f52; background: #0d2230; color: #cfe8ff; }
.starting strong { display: block; font-size: 15px; color: #e6f3ff; margin-bottom: 3px; }
.starting p { margin: 0; font-size: 13px; color: #9dc4dd; }
.spinner { flex: 0 0 auto; width: 18px; height: 18px; margin-top: 2px; border-radius: 50%;
  border: 2px solid #2b4b60; border-top-color: #7dd3fc; animation: spin .9s linear infinite; }
@keyframes spin { to { transform: rotate(360deg); } }
@media (prefers-reduced-motion: reduce) { .spinner { animation: none; } }
.asking { margin: 0; padding: 9px 14px; border-radius: 10px; background: #251f10;
          border: 1px solid #4d3d1f; color: #ffd479; font-size: 13px; }
.sr { position: absolute; width: 1px; height: 1px; overflow: hidden; clip: rect(0 0 0 0); }
.turn { border: 1px solid #23262f; border-radius: 10px; padding: 10px 14px; background: #12151c; }
.turn .said { white-space: pre-wrap; }
.navgroup { display: inline-flex; align-items: baseline; gap: 10px; margin-right: 22px; }
.navgroup .group { color: #5d6472; font-size: 11px; text-transform: uppercase; letter-spacing: .08em; }
.search { align-self: center; }
.search input { width: 210px; }
/* Controls: a person types in these, so they get the same care as the tables. One rule for
   every text-like control, one for selects (which need their own arrow), one for buttons. */
input[type="search"], input[type="text"], input[type="number"], input[type="date"], select {
  appearance: none; -webkit-appearance: none; background: #0d1015; color: #e6e8ee;
  border: 1px solid #2b303c; border-radius: 8px; padding: 8px 11px; font: inherit; font-size: 13px;
  width: 100%; min-width: 0;
  transition: border-color .12s ease, box-shadow .12s ease, background .12s ease; }
input::placeholder { color: #5c636f; }
input[type="search"]:hover, input[type="text"]:hover, input[type="number"]:hover, select:hover {
  border-color: #3a4150; }
input[type="search"]:focus, input[type="text"]:focus, input[type="number"]:focus, select:focus {
  outline: none; border-color: #8ab4ff; background: #101419;
  box-shadow: 0 0 0 3px rgba(138, 180, 255, .16); }
/* A select draws its own arrow: the native one is the loudest "unstyled" signal a form has. */
select { cursor: pointer; padding-right: 30px; background-repeat: no-repeat;
         background-position: right 10px center; background-image: url("data:image/svg+xml;charset=utf-8,\
%3Csvg xmlns='http://www.w3.org/2000/svg' width='10' height='6' viewBox='0 0 10 6'%3E\
%3Cpath d='M1 1l4 4 4-4' fill='none' stroke='%238f97a6' stroke-width='1.5' stroke-linecap='round'/%3E%3C/svg%3E"); }
input[type="checkbox"] { width: 16px; height: 16px; accent-color: #4f8fe0; cursor: pointer; }
button { background: linear-gradient(180deg, #3576c6, #275a9d); color: #fff; border: 1px solid #3576c6;
         border-radius: 8px; padding: 8px 16px; font: inherit; font-size: 13px; font-weight: 600;
         cursor: pointer; transition: filter .12s ease, transform .04s ease; }
button:hover { filter: brightness(1.12); }
button:active { transform: translateY(1px); }
button:focus-visible { outline: 2px solid #8ab4ff; outline-offset: 2px; }
.filters { display: flex; flex-wrap: wrap; gap: 12px; align-items: flex-end; padding: 14px 16px;
           border: 1px solid #23262f; border-radius: 12px; background: #12151c; margin: 4px 0 16px; }
.field { display: flex; flex-direction: column; gap: 5px; min-width: 110px; }
.field > span { font-size: 11px; text-transform: uppercase; letter-spacing: .07em; color: #8f97a6; }
.field.grow { flex: 1 1 240px; }
.field.check { flex-direction: row; align-items: center; gap: 8px; padding-bottom: 9px; min-width: 0; }
.field.check > span { text-transform: none; letter-spacing: 0; font-size: 13px; color: #cdd3df; }
.reset { font-size: 12px; color: #8f97a6; align-self: center; padding: 8px 2px; }
.reset:hover { color: #e6e8ee; }
.chart { width: 100%; height: auto; background: #0b0d12; border: 1px solid #23262f; border-radius: 8px;
         padding: 6px; }
.chart .bar-in { fill: #3b6ea8; }
.chart .bar-out { fill: #8ab4ff; }
.chart .axis { fill: #79818f; font-size: 11px; font-family: ui-monospace, SFMono-Regular, monospace; }
.share { display: inline-block; width: 90px; height: 6px; border-radius: 3px; background: #1d2027;
         vertical-align: middle; margin-right: 6px; }
.share span { display: block; height: 100%; border-radius: 3px; background: #8ab4ff; }
.swatch { display: inline-block; width: 10px; height: 10px; border-radius: 2px; vertical-align: middle; }
.swatch.bar-in { background: #3b6ea8; }
.swatch.bar-out { background: #8ab4ff; }
.cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 12px; }
.card { border: 1px solid #23262f; border-radius: 8px; padding: 12px 14px; background: #12151c; }
.card .v { font-size: 22px; font-weight: 600; }
.card .l { color: #79818f; font-size: 12px; text-transform: uppercase; letter-spacing: .06em; }
pre { background: #0b0d12; border: 1px solid #23262f; border-radius: 8px; padding: 12px; overflow-x: auto;
      white-space: pre-wrap; word-break: break-word; font-size: 12px; }
details { border: 1px solid #1d2027; border-radius: 8px; padding: 8px 12px; margin-bottom: 8px; background: #12151c; }
summary { cursor: pointer; }
.panel { border: 1px solid #23262f; border-radius: 10px; background: #12151c; padding: 14px; overflow-x: auto; }
.tl { display: flex; height: 26px; border-radius: 6px; overflow: hidden; border: 1px solid #23262f; }
.tl span { display: block; height: 100%; }
.legend { display: flex; gap: 16px; flex-wrap: wrap; margin-top: 8px; font-size: 12px; color: #9aa2b1; }
.legend i { display: inline-block; width: 10px; height: 10px; border-radius: 2px; margin-right: 6px; }
footer { padding: 0 28px 40px; color: #5f6673; font-size: 12px; }
"""

#: Colour per exchange kind, shared by the timeline and the legend.
KIND_COLOURS = {
    "session_started": "#3f4757",
    "agent_registered": "#2f3540",
    "plan": "#8ab4ff",
    "plan_repair": "#ffd479",
    "classify": "#6ee7a8",
    "verify": "#c9a3ff",
    "skill": "#ff9bd2",
    "skill_registered": "#ff9bd2",
    "skill_confirmed": "#ff9bd2",
    "skill_reused": "#7dd3fc",
    "session_finished": "#3f4757",
}

STEP_LABELS = {
    "session_started": "session opened",
    "agent_registered": "agent definitions registered",
    "plan": "lead plans",
    "plan_repair": "lead repairs the plan",
    "classify": "worker classifies",
    "verify": "verifier judges",
    "skill": "skill written",
    "skill_registered": "skill registered",
    "skill_confirmed": "skill confirmed",
    "skill_reused": "skill reused",
    "session_finished": "session closed",
}


#: Roughly four characters per token, which is close enough to tell a person how big a
#: prompt is and to notice when a model received far less than we sent.
CHARS_PER_TOKEN = 4


def size_note(text: str) -> str:
    """How much text a block holds, in characters and in estimated tokens."""
    chars = len(text or "")
    return f"{chars:,} characters, about {chars // CHARS_PER_TOKEN:,} tokens"


def full_block(text: str, what: str) -> str:
    """A block that shows the whole text, scrollable, and says how big it is.

    Nothing is cut silently (#191): a prompt that looks truncated in the console reads as a
    truncated prompt to the person watching, and the model received the whole thing.
    """
    body = text or ""
    return (
        f'<p class="muted mono">{esc(what)}: {esc(size_note(body))}</p>'
        f'<pre style="max-height:32rem;overflow:auto;white-space:pre-wrap">{esc(body)}</pre>'
    )


def esc(value: Any) -> str:
    return html.escape(str(value if value is not None else ""))


def pill(text: str, kind: str = "") -> str:
    return f'<span class="pill {kind}">{esc(text)}</span>'


def status_pill(status: str) -> str:
    if status == "running":
        return pill("running", "live")
    kind = {"accepted": "ok", "incomplete": "warn", "blocked": "bad", "failed": "bad"}.get(status, "")
    return pill(status or "?", kind)


def stamp(value: str) -> str:
    """A date and a time, the way a table shows them: 2027-01-01 14:38 (#360).

    The catalogue stores full ISO instants, which is right for a log and unreadable in a column.
    A value that does not parse is shown as it is: a page must not hide what it cannot format.
    """
    moment = _ts(value)
    return moment.strftime("%Y-%m-%d %H:%M") if moment is not None else value


def clock(value: str) -> str:
    """The time of a turn, the way a chat shows it: 12:20, not an ISO timestamp (#358).

    The transcript writes full ISO instants, which are right for a log and wrong in a bubble. A
    value that does not parse is shown as it is: a page must not hide what it cannot format.
    """
    moment = _ts(value)
    return moment.strftime("%H:%M") if moment is not None else value


def ago(value: str, *, now: datetime | None = None) -> str:
    """How long ago a conversation last moved, the way a chat list says it (#373).

    A bare clock is right inside a bubble, where the day is obvious; in a list it is not. Recent
    times are relative, older ones are a date, and a value that does not parse is shown as it is.
    """
    moment = _ts(value)
    if moment is None:
        return value
    delta = (now or datetime.now(timezone.utc)) - moment
    seconds = int(delta.total_seconds())
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        minutes = seconds // 60
        return f"{minutes} min ago"
    if seconds < 86400:
        hours = seconds // 3600
        return f"{hours} h ago"
    if seconds < 172800:
        return "yesterday"
    if seconds < 7 * 86400:
        return f"{seconds // 86400} d ago"
    return moment.strftime("%Y-%m-%d")


def chat_title(thread: Any) -> str:
    """A conversation is named by the first thing that was said, the way a chat list names it.

    Falling back to the run id, because a thread with no text yet still needs a title that says
    which conversation it is.
    """
    for turn in thread.turns:
        said = " ".join(str(turn.text or "").split())
        if said:
            return said if len(said) <= 56 else said[:53].rstrip() + "..."
    return f"Chat {thread.run_id}"


def _ts(value: str) -> datetime | None:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None


@dataclass
class Page:
    title: str
    body: str
    active: str = ""
    refresh_s: int = 0


@dataclass
class Node:
    name: str
    column: int
    row: int
    x: int
    y: int


DASH = '<span class="muted">-</span>'

#: Four groups instead of eleven flat links (#232). A person looking for "the numbers" and a
#: person looking for "the vault" are asking different questions, and the nav should say so.
NAV_GROUPS: tuple[tuple[str, tuple[tuple[str, str, str], ...]], ...] = (
    ("Chat", (("/", "Conversations", "chat"),)),
    ("Monitor", (("/live", "Live", "live"),)),
    ("Runs", (("/runs", "Runs", "runs"), ("/analytics", "Analytics", "analytics"))),
    ("Catalog", (
        ("/catalog", "Agents & skills", "catalog"),
        ("/memory", "Memory", "memory"),
        ("/mcp", "MCP", "mcp"),
    )),
    ("System", (
        # The flight deck is not a page for the person chatting: it is the internal view for
        # understanding and diagnosing a deployment (#358), so it sits with the technical pages.
        ("/deck", "Diagnostics", "home"),
        ("/schedules", "Schedules", "schedules"),
        ("/credentials", "Credentials", "credentials"),
        ("/web", "Web", "web"),
        ("/chain", "Chain", "chain"),
    )),
)

#: Routes that moved, and where they moved to. A bookmark from before #232 keeps working.
REDIRECTS: dict[str, str] = {"/sessions": "/runs", "/home": "/"}

#: The console's own honesty note, on the pages that are views of the catalog. Not on the chat:
#: a person reading a conversation is not reading a database dump, and the sentence belongs with
#: the tables it describes (#358).
FOOTER = ('<footer>Read-only view of the append-only catalog. Nothing on this page can modify a '
          "session.</footer>")

#: How long the waiting page follows a task before it stops refreshing and says what it knows
#: (#350). The supervisor polls every two seconds, so a task still untouched after this long is
#: not simply in flight: either a run is going and this one is next, or nothing is going to pick
#: it up. A page that refreshes forever says "wait" and means nothing.
START_WAIT_S = 120


def _header_safe(value: str, limit: int = 120) -> str:
    """A value that goes into a response header, made unable to end the header (#402).

    A filename or a run id arrives in the URL, and a URL can carry `%0d%0a`: unquoted, that is a
    carriage return and a line feed inside `Content-Disposition` or `Location`, which is a second
    header written by whoever sent the link. Everything outside a small allowlist is replaced
    rather than escaped, because a header value has no escaping mechanism worth relying on.
    """
    kept = "".join(
        character if character.isalnum() or character in " ._-()" else "_"
        for character in str(value or "")
    )
    return kept.strip()[:limit] or "file"


def _conversation_matches(conversation: Any, wanted: str) -> bool:
    """Whether a conversation is about what the person typed in the box at the top (#393).

    A conversation is searched as a whole - every turn - because what a person remembers is
    usually something said in the middle of it, not its first line. Its run id is searched too,
    so a pasted id still finds its conversation.
    """
    if wanted in str(getattr(conversation, "run_id", "")).lower():
        return True
    return any(
        wanted in str(getattr(turn, "text", "")).lower()
        for turn in getattr(conversation, "turns", ())
    )


class Console:
    """Renders the catalog as HTML. Read-only by construction."""

    def __init__(
        self,
        workspace: Path,
        schedule_dir: Path | None = None,
        fired_dir: Path | None = None,
        mcp_dir: Path | None = None,
        queue_dir: Path | None = None,
        mcp_index: Path | None = None,
        attachments: Any = None,
    ) -> None:
        self.workspace = Path(workspace)
        #: The attachments bucket (#372): the console is the only part of the stack a browser
        #: reaches, so it is the part that receives a shared file. Built from the environment on
        #: first use, or handed in by a test.
        self._attachments = attachments
        self._attachments_reason = ""
        self.catalog_path = catalog_path(self.workspace)
        # The console reads the schedule directories; it never writes them.
        self.schedule_dir = schedule_dir
        self.fired_dir = fired_dir
        self.mcp_dir = mcp_dir
        #: The repository's index of MCP servers that exist but are not installed. Without it
        #: the page could only ever say "none installed", which is true and useless: the person
        #: reads an empty page as "there is nothing to install" (#252).
        self.mcp_index = mcp_index
        #: Where a run writes a credential request (#229). The console only reads it, and it
        #: is where the person finds the link to the one page that writes the vault.
        self.queue_dir = queue_dir
        #: A form the console did not issue must not be able to ask for a run. The token is per
        #: server start and embedded in every write form; a page on another origin cannot read
        #: it, and the origin check refuses the POST even if it guesses.
        self.csrf_token = secrets.token_urlsafe(24)
        #: Where a task Orchestra asks for is written. Its own path, because the console mounts
        #: only that directory writable: the rest of the queue stays read-only for it (#243).
        configured = os.environ.get("ORCH_CONSOLE_TASKS", "").strip()
        self.tasks_dir = Path(configured) if configured else (
            Path(queue_dir) / "tasks" if queue_dir else Path("")
        )

    # -- asking for work ----------------------------------------------------
    def submit_task(self, *, task: str, token: str, origin: str, host: str,
                    attachments: Any = None) -> tuple[bool, str]:
        """Ask for a run. Returns (accepted, the task id or the reason).

        Three checks, and each answers a different question: is this form ours (the token), did it
        come from this page (the origin), and is there a queue to put it in. The console writes a
        task and nothing else: the image and the command line belong to the deployment, and a page
        that could name them would be a page that describes containers (#243).
        """
        if not self.queue_dir:
            return False, "this console has no queue, so it cannot ask for a run"
        reason = self._form_reason(token, origin, host)
        if reason:
            return False, reason
        # A file attached to the first message goes with the request (#415). The keys are the
        # console's own, and the supervisor's run id is minted later, so the request carries
        # references and the lead fetches the bytes when the run exists.
        files = _start_attachments(attachments)
        text = " ".join((task or "").split())
        if not text:
            return False, "a run needs a task"
        if len(text) > 2000:
            return False, "that task is longer than 2000 characters; start a smaller one"
        folder = Path(self.tasks_dir)
        try:
            folder.mkdir(parents=True, exist_ok=True)
            task_id = f"{int(time.time() * 1000)}-{secrets.token_hex(4)}"
            target = folder / f"{task_id}.json"
            tmp = target.with_suffix(".json.tmp")
            request: dict[str, Any] = {
                "task": text,
                "source": "orchestra",
                "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
            if files:
                # Named only when there are files, so a task that carries none says only the task.
                request["attachments"] = files
            tmp.write_text(json.dumps(request, sort_keys=True), encoding="utf-8")
            tmp.replace(target)  # atomic: the supervisor never reads half a task
        except OSError as exc:
            return False, f"the queue cannot be written ({exc}); the supervisor will not see it"
        return True, task_id

    def _attachment_store(self) -> Any:
        """The attachments bucket, built once from the environment (#372)."""
        if self._attachments is not None:
            return self._attachments
        from .attachments import AttachmentStore
        from .publish import PublishError

        try:
            self._attachments = AttachmentStore.from_env(dict(os.environ))
        except PublishError as exc:
            self._attachments_reason = str(exc)
            self._attachments = None
        else:
            if self._attachments is None:
                self._attachments_reason = (
                    "this console has no attachments bucket: set ORCH_S3_ATTACHMENTS_ACCESS_KEY "
                    "and ORCH_S3_ATTACHMENTS_SECRET_KEY"
                )
        return self._attachments

    def _form_reason(self, token: str, origin: str, host: str) -> str:
        """Why this write did not come from this console, or "" when it did."""
        if not token or not secrets.compare_digest(token, self.csrf_token):
            return "that form was not issued by this console; reload the page and try again"
        if origin and urllib.parse.urlsplit(origin).netloc != host:
            return f"a request from {origin} is not this console"
        return ""

    def stash_attachment(self, *, filename: str, content_type: str, data: bytes,
                         token: str, origin: str, host: str) -> tuple[bool, Any]:
        """Keep a file attached to a request that has not started yet (#415).

        Same two checks as every other write, then the store's. The file waits under the
        ``pending/`` prefix because the run id does not exist yet: the supervisor mints it, and
        the lead takes the file into `runs/<run>/inputs/` when the run starts.

        Returns (accepted, the attachment as a dict or the reason).
        """
        from .attachments import PENDING, AttachmentRefused
        from .publish import PublishError

        reason = self._form_reason(token, origin, host)
        if reason:
            return False, reason
        store = self._attachment_store()
        if store is None:
            return False, self._attachments_reason or "this console has no attachments bucket"
        try:
            attachment = store.store(PENDING, filename, content_type, data)
        except AttachmentRefused as exc:
            return False, str(exc)
        except PublishError as exc:
            return False, f"the store did not keep the file: {exc}"
        return True, attachment.as_dict()

    def attach(self, *, run_id: str, filename: str, content_type: str, data: bytes,
               token: str, origin: str, host: str) -> tuple[bool, str]:
        """Keep a file a person shared in a conversation (#372).

        The same two checks as a message, because this writes something too: the form has to be
        one this console issued, and the request has to come from this console. Then the store
        decides - it refuses what the console does not take, with the reason - and a file that
        lands is recorded in the conversation as a turn, so the page shows it whether or not the
        run was still there to receive it.

        Returns (accepted, the object key or the reason).
        """
        from .attachments import AttachmentRefused
        from .console_link import Transcript
        from .console_stats import conversation as find_conversation
        from .publish import PublishError

        if not token or not secrets.compare_digest(token, self.csrf_token):
            return False, "that form was not issued by this console; reload the page and try again"
        if origin and urllib.parse.urlsplit(origin).netloc != host:
            return False, f"a request from {origin} is not this console"
        if find_conversation(self.workspace, run_id) is None:
            return False, "there is no conversation to attach this to"
        store = self._attachment_store()
        if store is None:
            return False, self._attachments_reason or "this console has no attachments bucket"
        try:
            attachment = store.store(run_id, filename, content_type, data)
        except AttachmentRefused as exc:
            return False, str(exc)
        except PublishError as exc:
            return False, f"the store did not keep the file: {exc}"
        Transcript(self.workspace / "runs" / run_id / "console.log").append(
            "person", {"type": "attachment", **attachment.as_dict()}
        )
        # Tell the run itself, so its lead fetches the file into the run's inputs (#372). The
        # transcript line above is what keeps the conversation true when no run is listening.
        self._tell_run(run_id, {"type": "attachment", **attachment.as_dict()})
        return True, attachment.key

    def attachment(self, run_id: str, tail: str) -> tuple[str, bytes] | None:
        """The bytes of one file that appears in this conversation, or None (#372).

        The console is not a file server: a key is served only when a turn of this conversation
        names it, so knowing the bucket is not enough to read a file, and a run's attachments are
        not reachable from another run's page.
        """
        thread = self._merged(run_id)
        if thread is None:
            return None
        for turn in thread.turns:
            key = str(turn.attachment.get("key") or "")
            if not key or key.rsplit("/", 1)[-1] != tail:
                continue
            store = self._attachment_store()
            if store is None:
                return None
            try:
                payload = store.fetch(key)
            except Exception:  # noqa: BLE001 - a store that cannot answer is a 404, not a 500
                return None
            return str(turn.attachment.get("content_type") or "application/octet-stream"), payload
        return None

    def _tell_run(self, run_id: str, message: dict[str, Any]) -> None:
        """Best effort: a run that is not listening has already been told by the transcript."""
        from .console_link import ConsoleClient, ConsoleLinkError

        path = self.workspace / "runs" / run_id / "console.sock"
        if not path.exists():
            return
        client = ConsoleClient(path)
        try:
            client.connect()
        except ConsoleLinkError:
            return  # the file is a leftover: nothing to tell
        try:
            client.send(message)
        except (ConsoleLinkError, OSError):
            return
        finally:
            client.close()

    def _continue_conversation(self, *, run_id: str, text: str) -> tuple[bool, str]:
        """Start the next run of a conversation whose console is closed (#379).

        Nothing is asked of the person and nothing is shown differently: same page, same box,
        same route. Three things happen here.

        The task names the run it continues, so the supervisor starts a run that knows where it
        came from. The link is recorded in ``runs/<run>/next.json``, which is what makes the two
        runs one conversation when the page is read. And the person's own message is appended to
        the closed run's transcript by the console, because that run has no writer left: without
        it the message would be invisible until the new run answered, which is not what a live
        conversation does.
        """
        if not self.queue_dir:
            return False, "this console has no queue, so it cannot start a run"
        from .console_stats import conversation as read_conversation

        # A run id nobody has heard of is not a conversation: continuing it would start a run
        # for a page the person reached by editing the address, and the transcript they would
        # then be shown does not exist. Refuse, and say why.
        if read_conversation(self.workspace, run_id) is None:
            return False, "there is no conversation with that id, so there is nothing to continue"
        folder = Path(self.tasks_dir)
        task_id = f"{int(time.time() * 1000)}-{secrets.token_hex(4)}"
        target = folder / f"{task_id}.json"
        try:
            folder.mkdir(parents=True, exist_ok=True)
            tmp = target.with_suffix(".json.tmp")
            tmp.write_text(
                json.dumps(
                    {"task": text, "source": "orchestra", "continues": run_id,
                     "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds")},
                    sort_keys=True,
                ),
                encoding="utf-8",
            )
            tmp.replace(target)  # atomic: the supervisor never reads half a task
            # The link lives beside the task, in the one place this console may write (#391).
            # It used to be `runs/<run>/next.json`, and in the deployment the console mounts
            # the run tree read-only: the page answered "Read-only file system" to the person
            # instead of starting the next run. Nothing the console does may depend on writing
            # into the workspace, because it never can.
            link = self._continues(run_id)
            if link is None:
                return False, "this console has no task inbox, so it cannot record the link"
            link.parent.mkdir(parents=True, exist_ok=True)
            holder = link.with_suffix(".json.tmp")
            holder.write_text(
                json.dumps({"task_id": task_id, "task": text,
                            "at": datetime.now(timezone.utc).isoformat(timespec="seconds")},
                           sort_keys=True),
                encoding="utf-8",
            )
            holder.replace(link)
        except OSError as exc:
            return False, f"the queue cannot be written ({exc}); the supervisor will not see it"
        # The person's own message is shown from this record until the next run's transcript
        # carries it: the closed run's log belongs to that run, and this console cannot append
        # to it (read-only mount), which is also why the message is not written there.
        return True, text

    def _link_turns(self, run_id: str) -> list[Any]:
        """What the person said to continue this run, read from the link the console recorded.

        Without this the message would vanish between the closed run's log (which this console
        cannot append to) and the next run's (which never contains it): a person who just typed
        would see nothing happen (#391).
        """
        from .console_stats import ChatTurn

        link = self._continues(run_id)
        if link is None:
            return []
        try:
            payload = json.loads(link.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        said = str((payload or {}).get("task") or "") if isinstance(payload, dict) else ""
        at = str((payload or {}).get("at") or "") if isinstance(payload, dict) else ""
        if not said:
            return []
        return [ChatTurn(at=at, speaker="person", kind="message", text=said)]

    def _continues(self, run_id: str) -> Path | None:
        """Where this console records "a message here started a run that continues <run_id>".

        In the task inbox, not in the run tree: the console mounts the runs read-only (#391),
        so a link written there failed in the deployment while passing locally.
        """
        inbox = Path(self.tasks_dir) if str(self.tasks_dir) not in ("", ".") else None
        if inbox is None:
            return None
        return inbox / "continues" / f"{run_id}.json"

    def _next_run(self, run_id: str) -> str:
        """The run that continues this one, once the supervisor has started it."""
        link = self._continues(run_id)
        if link is None:
            return ""
        try:
            payload = json.loads(link.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return ""
        task_id = str((payload or {}).get("task_id") or "") if isinstance(payload, dict) else ""
        if not task_id:
            return ""
        return str((self._task_record(task_id) or {}).get("run_id") or "")

    def _continuation_pending(self, run_id: str) -> bool:
        """Whether a message here has started a run that has not appeared yet (#379).

        The page has to keep asking while that is true, or the person would see their message
        and never the answer.
        """
        link = self._continues(run_id)
        return bool(link is not None and link.is_file()) and not self._next_run(run_id)

    def _parent_run(self, run_id: str) -> str:
        """The run this one continues, found by looking for the link that points here."""
        inbox = Path(self.tasks_dir) / "continues" if str(self.tasks_dir) not in ("", ".") else None
        if inbox is None or not inbox.is_dir():
            return ""
        for candidate in sorted(path.stem for path in inbox.glob("*.json")):
            if candidate != run_id and self._next_run(candidate) == run_id:
                return candidate
        return ""

    def _chain(self, run_id: str) -> list[str]:
        """Every run of this conversation, oldest first (#379).

        Walked in both directions: forward through the links each run wrote when it ended, and
        back from a head to the run that started the conversation, so asking for any run of a
        chain answers with the whole of it. A repeated id ends the walk, which is what keeps a
        half-written link from hanging the page.
        """
        seen = {run_id}
        root = run_id
        while True:
            parent = self._parent_run(root)
            if not parent or parent in seen:
                break
            seen.add(parent)
            root = parent
        chain = [root]
        while True:
            nxt = self._next_run(chain[-1])
            if not nxt or nxt in chain:
                return chain
            chain.append(nxt)

    def _merged(self, run_id: str) -> Any:
        """One conversation, read across the runs that make it up.

        The turns are the concatenation of each run's transcript in chain order, oldest first.
        Nothing is copied and no finished run is rewritten: both logs stay append-only, and the
        page reads them as one.
        """
        from .console_stats import Conversation, conversation

        found = conversation(self.workspace, run_id)
        if found is None:
            return None
        chain = self._chain(run_id)
        turns: list[Any] = []
        for one in chain:
            part = conversation(self.workspace, one)
            if part is not None:
                turns.extend(part.turns)
            # The message that continued this run is not in either log: the console is the only
            # writer of a person turn, and it cannot append to a closed run (#391). It is read
            # from the link the console recorded instead, so the conversation shows it whether
            # the next run has started or not.
            turns.extend(self._link_turns(one))
        return Conversation(run_id=chain[-1], turns=tuple(turns), path=found.path)

    def _record_mcp_approval(self, pending: Any, said: str, *, run: str = "") -> str:
        """Write a signed publish request when the person approves an MCP install (#260).

        The page is the component that received the person's click, so it is the one that signs.
        The run never holds the key: a request it wrote itself would be unsigned, and the publisher
        refuses those. `orchestra chat` plays the same role in a terminal, through the same
        `mcp.record_approval`.
        """
        from . import mcp as mcpmod

        if said.strip().lower() not in mcpmod.APPROVE_WORDS:
            return ""
        return mcpmod.record_approval(
            getattr(pending, "details", None) or {},
            key=os.environ.get(mcpmod.SIGNING_KEY_ENV, "").strip(),
            run_id=run,
            agent="console",
        )

    def submit_message(self, *, run_id: str, text: str, token: str, origin: str,
                       host: str) -> tuple[bool, str]:
        """Say something in a run's conversation. Returns (accepted, the reason when not).

        The console talks to the run the way `orchestra chat` does - the same socket, the same
        messages - because a second transport would be a second set of rules. It is the uid the
        lead uses, so the peer check accepts it; the transport's one-client rule still applies,
        and a refusal is reported rather than retried.
        """
        from .console_link import ConsoleClient, ConsoleLinkError

        if not token or not secrets.compare_digest(token, self.csrf_token):
            return False, "that form was not issued by this console; reload the page and try again"
        if origin and urllib.parse.urlsplit(origin).netloc != host:
            return False, f"a request from {origin} is not this console"
        said = " ".join((text or "").split())
        if not said:
            return False, "a message needs something to say"
        if len(said) > 4000:
            return False, "that message is longer than 4000 characters"
        path = self.workspace / "runs" / run_id / "console.sock"
        if not path.exists():
            # The run is over (or never had a console). The person typed in a conversation, so
            # the conversation carries on: the next run of it starts, and the page they are on
            # does not change (#379).
            return self._continue_conversation(run_id=run_id, text=said)
        thread = conversation(self.workspace, run_id)
        pending = thread.pending_question if thread is not None else None
        # A question is answered by naming it: the lead is waiting on an id, and a plain message
        # would leave it waiting while the person believes they answered.
        message: dict[str, Any]
        if pending is not None and pending.kind == "validate" and pending.ref:
            # A validation is answered yes or no, in the words `orchestra chat` already accepts.
            # Anything else is a message, not an answer to the question.
            lowered = said.strip().lower()
            if lowered in {"y", "yes", "o", "oui"}:
                # Before the answer goes out: the lead acts on it immediately, and the publisher
                # has to find the request there when it does.
                self._record_mcp_approval(pending, said, run=run_id)
                message = {"type": "approve", "id": pending.ref}
            elif lowered in {"n", "no", "non"}:
                message = {"type": "deny", "id": pending.ref}
            else:
                message = {"type": "message", "text": said}
        elif pending is not None and pending.ref:
            message = {"type": "answer", "id": pending.ref, "text": said}
        else:
            message = {"type": "message", "text": said}
        client = ConsoleClient(path)
        try:
            client.connect()
        except ConsoleLinkError:
            # The socket file is there and nothing answers: a run that ended left it behind. That
            # is the same situation as no socket at all, so the conversation continues rather than
            # the person's message being refused (#386).
            return self._continue_conversation(run_id=run_id, text=said)
        try:
            client.send(message)
            # The console has one seat. A terminal already holding it answers with a refusal,
            # and a page that closed the socket without reading would report a delivery that
            # never happened - so read briefly, and believe a refusal when one comes back.
            try:
                answer = client.receive(timeout=0.5)
            except (TimeoutError, OSError):
                answer = None
            if isinstance(answer, dict) and answer.get("refused"):
                return False, f"the run did not take the message: {answer.get('text', 'refused')}"
        except ConsoleLinkError as exc:
            return False, f"the run did not take the message: {exc}"
        finally:
            client.close()
        return True, said

    # -- data ---------------------------------------------------------------
    def _catalog_health(self) -> str:
        """Why the catalogue cannot be read, or "" when it can (#364).

        A page that shows zeroes because the database is unreadable is a page that lies: it reads
        as "nothing has run" when the truth is "I could not look". One cheap query answers the
        only question the banner needs.
        """
        path = catalog_path(self.workspace)
        if not path.is_file():
            return ""  # no catalogue yet is a different, honest state
        connection = None
        try:
            connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            connection.execute("SELECT 1 FROM sessions LIMIT 1").fetchone()
        except sqlite3.DatabaseError as exc:
            return f"{path} cannot be read: {exc}"
        finally:
            if connection is not None:
                connection.close()
        return ""

    @staticmethod
    def _catalog_banner(reason: str) -> str:
        """The sentence a page owes a person when it could not read what it is about."""
        if not reason:
            return ""
        return (f'<p class="alarm">This page cannot read the catalogue - {esc(reason)}. '
                "Nothing below is a statement about your runs.</p>")

    def _catalog_or_none(self) -> Catalog | None:
        """The catalogue, or `None` when there is not one yet.

        A page whose subject is not the catalogue - what is in flight, which schedules exist -
        still has something to say before the first run writes one.
        """
        try:
            return self._catalog()
        except CatalogUnavailable:
            return None

    def _catalog(self) -> Catalog:
        """The catalogue, opened for reading only.

        The console runs as root and the lead as the agent uid (#245). Opening the catalogue
        read-write created it - and its WAL index - owned by root, and the lead then could not
        open its own catalogue. A viewer opens what exists and never creates anything.
        """
        return open_catalog(self.workspace, readonly=True)

    def _run_json(self, session_id: str) -> dict[str, Any]:
        """Units of a run: the exported snapshot, or the live registry while it runs."""
        run_dir = self.workspace / "runs" / session_id
        path = run_dir / "registry.json"
        if path.is_file():
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                return {}
        live = run_dir / "registry.sqlite"
        if not live.is_file():
            return {}
        try:
            connection = sqlite3.connect(f"file:{live}?mode=ro", uri=True, timeout=2)
            connection.row_factory = sqlite3.Row
            try:
                rows = connection.execute(
                    "SELECT id, status, attempts, verdict, deliverable FROM tasks ORDER BY created_at, id"
                ).fetchall()
            finally:
                connection.close()
            return {"tasks": [dict(row) for row in rows]}
        except sqlite3.Error:
            return {}

    def _report_excerpt(self, session_id: str) -> str:
        path = self.workspace / "runs" / session_id / "report.md"
        return path.read_text(encoding="utf-8") if path.is_file() else ""

    def _composer(self, head: str, hint: str = "") -> str:
        """The one way to say something in a conversation (#389).

        The owner asked for the shape every chat application has: a single centred box, and a `+`
        inside it that opens the file picker. A file and a message are one gesture, so they are
        one form - the script sends the file first, then the words, and a page without the script
        still sends the words.
        """
        picker = ""
        if self._attachment_store() is not None:
            picker = ('<label class="plus" title="attach files" aria-label="attach files">+'
                      '<input type="file" name="file" id="composer-file" hidden multiple /></label>')
        # The hint sits above the box, not below it: the box is the last thing in the column, so
        # that it stays at the bottom of the window (#389).
        note = f'<p class="hint">{esc(hint)}</p>' if hint else ""
        return f"""{note}<form method="post" action="/chat/{esc(head)}" class="composer sticky">
  <input type="hidden" name="csrf" value="{esc(self.csrf_token)}" />
  {picker}
  <label class="grow">
    <span class="sr">your message</span>
    <input type="text" name="text" maxlength="4000" required placeholder="Say something"
           aria-label="your message" />
  </label>
  <span class="chosen" id="composer-chosen"></span>
  <button type="submit">Send</button>
</form>
<p class="composer-note" role="status" aria-live="polite"></p>"""

    # -- layout -------------------------------------------------------------
    def _shell(self, page: Page) -> str:
        groups = "".join(
            f'<div class="navgroup"><span class="group">{esc(name)}</span>'
            + "".join(
                f'<a href="{href}" class="{"active" if key == page.active else ""}">{esc(label)}</a>'
                for href, label, key in links
            )
            + "</div>"
            for name, links in NAV_GROUPS
        )
        refresh = f'<meta http-equiv="refresh" content="{page.refresh_s}">' if page.refresh_s else ""
        # The chat brings its own script; every other page stays server-rendered and quiet.
        chat_script = f"<script>{CHAT_JS}</script>" if page.active == "chat" else ""
        # A sidebar, the way the dashboards this console is measured against do it (#354): every
        # page in one column, grouped, with the current one marked. The chat is the front door,
        # so the first thing in the column is a way to start another one.
        return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">{refresh}
<title>{esc(page.title)} - Orchestra</title>
<style>{CSS}</style></head>
<body>
<aside class="rail">
  <div class="brand"><span class="dot"></span>Orchestra</div>
  <a class="new" href="/">+ New chat</a>
  <nav class="threads" aria-label="your conversations">{self._thread_list(page)}</nav>
  <div class="railfoot mono muted">{esc(self.workspace)}</div>
</aside>
<aside class="apprail" id="apprail">
  <button type="button" class="collapse" id="rail-toggle" aria-controls="apprail"
          aria-expanded="true" title="hide the menu">›</button>
  <nav aria-label="every page">{groups}</nav>
  <div class="railfoot mono muted">menu</div>
</aside>
<div class="page">
<header>
  <h1>{esc(page.title)}</h1>
  <form class="search" method="get" action="/">
    <input type="search" name="q" placeholder="search conversations"
           aria-label="search conversations" />
  </form>
</header>
<main>{page.body}</main>
{'' if page.active == "chat" else FOOTER}
</div>
<script>{OPEN_STATE_JS}{APPRAIL_JS}</script>{chat_script}
</body></html>"""

    def _thread_list(self, page: Page) -> str:
        """The conversations, where a person looks for them (#389).

        The list used to sit in the middle of the front door and the application menu took the
        left rail. The owner asked for the opposite, the way every chat application does it: what
        you talked about on the left, what the application can do on the right.
        """
        from .console_stats import conversations as list_conversations

        try:
            found = [
                item for item in list_conversations(self.workspace)
                if self._chain(item.run_id)[-1] == item.run_id
            ]
        except Exception:  # noqa: BLE001 - a sidebar must not take the page down with it
            found = []
        if not found:
            return '<p class="empty">No conversation yet.</p>'
        rows = []
        for item in found[:40]:
            said = ""
            for turn in item.turns:
                said = " ".join(str(turn.text or "").split())
                if said:
                    break
            title = (said[:48] + "...") if len(said) > 48 else (said or item.run_id)
            here = ' class="here"' if f'data-run="{item.run_id}"' in page.body else ""
            rows.append(
                f'<a href="/chat/{esc(item.run_id)}"{here}>'
                f'<span class="t">{esc(title)}</span>'
                f'<span class="w">{esc(ago(item.last_at))}</span></a>'
            )
        return "".join(rows)

    # -- graph --------------------------------------------------------------
    @staticmethod
    def _columns(actor: str) -> int:
        if actor in {"orchestrator", "lead"}:
            return 0
        if actor.startswith("worker:"):
            return 1
        if actor.startswith("verifier:"):
            return 2
        if actor == "skill-writer":
            return 3
        return 4

    def _graph_svg(self, exchanges: list[Any]) -> str:
        """Communication graph derived from the log: who spoke to whom, how often."""
        counts: dict[tuple[str, str], int] = {}
        actors: set[str] = set()
        previous: str | None = None
        for exchange in exchanges:
            actor = exchange.actor
            actors.add(actor)
            if previous is not None and previous != actor:
                counts[(previous, actor)] = counts.get((previous, actor), 0) + 1
            previous = actor

        if not actors:
            return '<p class="muted">no exchange yet</p>'

        grouped: dict[int, list[str]] = {}
        for actor in sorted(actors, key=lambda a: (self._columns(a), a)):
            grouped.setdefault(self._columns(actor), []).append(actor)

        column_width = 230
        row_height = 54
        margin_x, margin_y = 20, 26
        tallest = max(len(names) for names in grouped.values())
        width = margin_x * 2 + column_width * (max(grouped) + 1) + 120
        height = margin_y * 2 + max(1, tallest - 1) * row_height + 30

        nodes: dict[str, Node] = {}
        for column, names in grouped.items():
            offset = (tallest - len(names)) * row_height / 2
            for row, name in enumerate(names):
                nodes[name] = Node(
                    name=name,
                    column=column,
                    row=row,
                    x=margin_x + column * column_width,
                    y=int(margin_y + offset + row * row_height),
                )

        def short(name: str) -> str:
            return name.split(":", 1)[1] if ":" in name else name

        parts = [
            f'<svg viewBox="0 0 {width} {height}" width="100%" height="{height}" '
            'xmlns="http://www.w3.org/2000/svg" role="img" aria-label="exchange graph">',
            '<defs><marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" '
            'orient="auto-start-reverse"><path d="M 0 0 L 10 5 L 0 10 z" fill="#5c6474"/></marker></defs>',
        ]

        box_w, box_h = 168, 34
        for (source, target), count in sorted(counts.items()):
            a, b = nodes[source], nodes[target]
            x1 = a.x + (box_w if b.x > a.x else 0)
            y1 = a.y + box_h / 2
            x2 = b.x + (0 if b.x > a.x else box_w)
            y2 = b.y + box_h / 2
            if a.column == b.column:
                x1, x2 = a.x + box_w, b.x + box_w
                y1, y2 = a.y + box_h / 2, b.y + box_h / 2
            mid_x = (x1 + x2) / 2
            parts.append(
                f'<path d="M {x1:.0f} {y1:.0f} C {mid_x:.0f} {y1:.0f}, {mid_x:.0f} {y2:.0f}, {x2:.0f} {y2:.0f}" '
                f'fill="none" stroke="#3a4150" stroke-width="{min(4, 1 + count / 4):.1f}" '
                'marker-end="url(#arrow)"/>'
            )
            parts.append(
                f'<text x="{mid_x:.0f}" y="{(y1 + y2) / 2 - 4:.0f}" fill="#79818f" font-size="10" '
                f'text-anchor="middle" font-family="ui-monospace, monospace">{count}</text>'
            )

        palette = {0: "#2b3242", 1: "#17301f", 2: "#241a33", 3: "#33202c", 4: "#1b2027"}
        for name, node in nodes.items():
            stroke = "#8ab4ff" if node.column == 0 else "#3a4150"
            parts.append(
                f'<rect x="{node.x}" y="{node.y}" width="{box_w}" height="{box_h}" rx="7" '
                f'fill="{palette.get(node.column, "#1b2027")}" stroke="{stroke}" stroke-width="1"/>'
            )
            parts.append(
                f'<text x="{node.x + 10}" y="{node.y + 15}" fill="#e6e8ee" font-size="11" '
                f'font-family="ui-monospace, monospace">{esc(short(name))}</text>'
            )
            parts.append(
                f'<text x="{node.x + 10}" y="{node.y + 27}" fill="#79818f" font-size="9">{esc(name.split(":")[0])}</text>'  # noqa: E501
            )
        parts.append("</svg>")
        return '<div class="panel">' + "".join(parts) + "</div>"

    # -- timeline -----------------------------------------------------------
    def _timeline(self, exchanges: list[Any]) -> tuple[str, str]:
        """A proportional bar plus the list of main steps."""
        if not exchanges:
            return '<p class="muted">no exchange yet</p>', ""
        stamps: list[datetime] = [stamp for stamp in (_ts(e.ts) for e in exchanges) if stamp is not None]
        if not stamps:
            return '<p class="muted">no timestamp</p>', ""
        start = stamps[0]
        end = stamps[-1]
        total = max((end - start).total_seconds(), 1.0)

        segments = []
        steps = []
        for index, exchange in enumerate(exchanges):
            stamp = _ts(exchange.ts)
            if stamp is None:
                continue
            following = _ts(exchanges[index + 1].ts) if index + 1 < len(exchanges) else None
            end_stamp = following or stamp
            span = max((end_stamp - stamp).total_seconds(), total * 0.004)
            offset = (stamp - start).total_seconds()
            width = max(span / total * 100, 0.6)
            colour = KIND_COLOURS.get(exchange.kind, "#4a5162")
            segments.append(
                f'<span style="width:{width:.3f}%;background:{colour}" '
                f'title="{esc(exchange.kind)} {esc(exchange.actor)} +{offset:.1f}s"></span>'
            )
            steps.append(
                {
                    "seq": exchange.seq,
                    "label": STEP_LABELS.get(exchange.kind, exchange.kind),
                    "actor": exchange.actor,
                    "offset": offset,
                    "kind": exchange.kind,
                    "tokens": exchange.tokens_in + exchange.tokens_out,
                }
            )

        # Merge consecutive identical steps so the list reads like the run's phases.
        merged: list[dict[str, Any]] = []
        for step in steps:
            if merged and merged[-1]["label"] == step["label"] and merged[-1]["actor"] == step["actor"]:
                merged[-1]["count"] += 1
                merged[-1]["tokens"] += step["tokens"]
                continue
            merged.append({**step, "count": 1})

        bar = '<div class="tl">' + "".join(segments) + "</div>"
        legend = (
            '<div class="legend">'
            + "".join(
                f'<span><i style="background:{colour}"></i>{esc(kind)}</span>'
                for kind, colour in KIND_COLOURS.items()
                if kind in {exchange.kind for exchange in exchanges}
            )
            + f'<span class="muted">0 s &rarr; {total:.1f} s</span></div>'
        )

        rows = "".join(
            f'<tr><td class="mono muted">+{step["offset"]:.2f}s</td>'
            f'<td><i class="legend" style="display:inline-block;width:9px;height:9px;border-radius:2px;'
            f'background:{KIND_COLOURS.get(step["kind"], "#4a5162")}"></i> {esc(step["label"])}</td>'
            f'<td class="mono">{esc(step["actor"])}</td>'
            f'<td class="mono muted">{step["count"]}x</td>'
            f'<td class="mono muted">{step["tokens"]} tok</td></tr>'
            for step in merged
        )
        table = (
            "<table><thead><tr><th>offset</th><th>step</th><th>actor</th><th>calls</th><th>tokens</th></tr></thead>"
            f"<tbody>{rows}</tbody></table>"
        )
        return bar + legend, table

    # -- pages --------------------------------------------------------------
    def page_home(self) -> Page:
        """The flight deck: what is happening, in one screen (#232).

        Every number here comes from `console_stats.overview`, the same pass the runs table and
        the analytics page use, so two pages cannot disagree about what "this week" cost.
        """
        from .console_stats import empty_overview, human_duration, human_tokens, overview

        try:
            stats = overview(self.workspace)
        except Exception:  # noqa: BLE001 - a page render must never fail a run
            # The flight deck is a view. Whatever goes wrong reading the numbers, the person
            # gets the page with zeroes and the run keeps its own state. The fallback carries the
            # same windows as a real read: one built without them turned a read failure into
            # `KeyError: '24h'` two lines below (#273).
            stats = empty_overview()
        waiting = self._pending_credentials()
        day = stats.window("24h")
        week = stats.window("7d")
        month = stats.window("30d")
        cards = f"""<div class="cards">
  <div class="card"><div class="v">{stats.sessions_total}</div><div class="l">sessions</div></div>
  <div class="card"><div class="v">{stats.sessions_active}</div><div class="l">active now</div></div>
  <div class="card"><div class="v">{day.errors} / {week.errors} / {month.errors}</div>
    <div class="l">errors 24h / 7d / 30d</div></div>
  <div class="card"><div class="v">{human_tokens(day.tokens)}</div><div class="l">tokens 24h</div></div>
  <div class="card"><div class="v">{human_tokens(week.tokens)}</div><div class="l">tokens 7d</div></div>
  <div class="card"><div class="v">{human_duration(stats.median_duration_s)} / \
{human_duration(stats.p95_duration_s)}</div>
    <div class="l">run duration median / p95</div></div>
  <div class="card"><div class="v">{stats.units_accepted}/{stats.units_attempted}</div>
    <div class="l">units accepted</div></div>
  <div class="card"><div class="v">{waiting}</div><div class="l">waiting on a person</div></div>
</div>"""

        banner = self._catalog_banner(self._catalog_health())
        models = "".join(
            f"<tr><td class=\"mono\">{esc(slice_.model)}</td><td>{slice_.exchanges}</td>"
            f"<td>{human_tokens(slice_.tokens_in)}</td><td>{human_tokens(slice_.tokens_out)}</td>"
            f"<td>{human_tokens(slice_.tokens)}</td></tr>"
            for slice_ in stats.per_model
        ) or '<tr><td colspan="5" class="muted">no exchange yet</td></tr>'

        rows = "".join(
            f"""<tr>
  <td><a href="/runs/{esc(run.id)}"><span class="mono">{esc(run.id)}</span></a></td>
  <td>{status_pill(run.status)}</td>
  <td class="task">{esc(run.task[:90])}</td>
  <td>{esc(run.units_accepted)}/{esc(run.units_total)}</td>
  <td>{human_tokens(run.tokens)}</td>
  <td>{human_duration(run.duration_s)}</td>
  <td class="mono muted">{esc(run.models)}</td>
</tr>"""
            for run in stats.recent
        ) or '<tr><td colspan="7" class="muted">no run yet</td></tr>'

        needs = ""
        if day.errors or waiting:
            needs = f"""<p class="muted">{day.errors} error(s) in the last 24 hours,
{waiting} request(s) waiting for you - <a href="/credentials">credentials</a>,
<a href="/runs?errors=1">failed runs</a>.</p>"""
        # No "start a run" form here: starting a run is the chat's job now that the chat is the
        # front door (#358). A diagnostics view that also asks for work would be two front doors,
        # and this page is the one that has to stay readable while something is going wrong.

        body = f"""{banner}<p class="intro">Internal view of this deployment: what ran, what it cost, what
failed and what is waiting. It is here to understand and diagnose a stack, not to be the page you
start from - that is <a href="/">the conversation</a>.</p>
{cards}
{needs}
<h2>Tokens by model</h2>
<table><thead><tr><th>model</th><th>exchanges</th><th>in</th><th>out</th><th>total</th></tr></thead>
<tbody>{models}</tbody></table>
<h2>Last runs</h2>
<table><thead><tr><th>run</th><th>status</th><th>task</th><th>units</th><th>tokens</th>
<th>duration</th><th>models</th></tr></thead><tbody>{rows}</tbody></table>"""
        return Page("Diagnostics", body, "home")

    def page_start(self, task_id: str) -> Page | None:
        """The page a person lands on between their first message and the run's conversation (#346).

        Chatting starts a run, but the run is not the page's to start: the supervisor claims the
        task file and computes the run id, and this page waits for that record. Three states, and
        each one is a different sentence: the supervisor has not looked yet, it refused the task
        (the record carries the reason), or a run exists (and the handler redirects to its
        conversation). A page that guessed would be a page that says "started" about a run that
        never was.
        """
        if not str(self.tasks_dir) or not task_id:
            return None
        if "/" in task_id or task_id.startswith("."):
            return None
        said = self._task_text(task_id)
        record = self._task_record(task_id)
        if record is not None and str(record.get("error") or ""):
            # The frame is the chat's, not the flight deck's: a person who just sent their first
            # message is in a conversation, not in a deployment view (#387). The catalog footer
            # and the Diagnostics tab were the visible signs that this page had the wrong frame.
            body = f"""<div class="chatpage">
<p class="crumbs"><a href="/">All conversations</a></p>
<h2>That run could not start</h2>
<p class="pill warn">The supervisor refused this task.</p>
<p class="muted">{esc(str(record.get("error")))}</p>
<p class="muted">Your message was: <span class="mono">{esc(said)}</span></p>
</div>"""
            return Page("Run not started", body, "chat")
        if record is not None and str(record.get("run_id") or ""):
            run_id = str(record["run_id"])
            body = f"""<div class="chatpage">
<p class="crumbs"><a href="/">All conversations</a></p>
<h2>Your run is going</h2>
<p class="muted">Your message became run <span class="mono">{esc(run_id)}</span>.</p>
<p><a href="/chat/{esc(run_id)}">Open the conversation</a></p>
</div>"""
            return Page("Run started", body, "chat")
        body = f"""<div class="chatpage">
<p class="crumbs"><a href="/">All conversations</a></p>
<h2>Your run is on its way</h2>
<p class="muted">Your message: <span class="mono">{esc(said)}</span></p>
<p class="muted">The supervisor has not started it yet. This page refreshes itself and opens
the conversation as soon as the run exists; one run runs at a time, so a run already going has
to finish first.</p>
<p class="muted">Task <span class="mono">{esc(task_id)}</span> is in
<span class="mono">{esc(str(self.tasks_dir))}</span>.</p></div>"""
        waited = self._task_age_s(task_id)
        if waited is not None and waited >= START_WAIT_S:
            # Past the bound the page stops following and says what it knows (#350). It does not
            # claim a stall it cannot prove: a claimed task reads differently from an untouched
            # one, and the person can reload to look again.
            taken = (Path(self.tasks_dir) / f"{task_id}.running").is_file()
            what = (
                "The supervisor has taken this task and has not recorded a run for it. That is "
                "longer than a start should take: it may be stuck, or it may have stopped."
                if taken
                else "Nothing has picked this task up. Either a run is going and yours is next - "
                "one run runs at a time - or the supervisor that starts runs is not running."
            )
            minutes = max(1, int(waited // 60))
            body = f"""<div class="chatpage">
<p class="crumbs"><a href="/">All conversations</a></p>
<h2>Your run has not started</h2>
<p class="muted">Your message: <span class="mono">{esc(said)}</span></p>
<p class="muted">{what} It has been {minutes} minute(s). This page has stopped refreshing:
<a href="/start/{esc(task_id)}">reload it</a> to look again.</p>
<p class="muted">Task <span class="mono">{esc(task_id)}</span> is in
<span class="mono">{esc(str(self.tasks_dir))}</span>.</p>"""
            return Page("Run not started yet", body, "chat")
        page = Page("Starting your run", body, "chat")
        page.refresh_s = 2
        return page

    def _task_age_s(self, task_id: str) -> float | None:
        """How long the person has been waiting for this task, or `None` when it cannot be told.

        The task file carries the moment the message was sent, and this page has no session: that
        timestamp is the only way a server-rendered page can know how long it has been waiting
        (#350). A task whose timestamp is missing or unreadable keeps refreshing rather than
        claiming a stall nothing supports.
        """
        for name in (f"{task_id}.json", f"{task_id}.running"):
            try:
                payload = json.loads((Path(self.tasks_dir) / name).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            created = str(payload.get("created_at") or "")
            try:
                moment = datetime.fromisoformat(created)
            except ValueError:
                return None
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=timezone.utc)
            return (datetime.now(timezone.utc) - moment).total_seconds()
        return None

    def _task_text(self, task_id: str) -> str:
        """What the person asked for, read back from the task file so the page can show it."""
        for name in (f"{task_id}.json", f"{task_id}.running"):
            try:
                payload = json.loads((Path(self.tasks_dir) / name).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            return str(payload.get("task") or "")
        record = self._task_record(task_id)
        return str((record or {}).get("task") or "")

    def _task_record(self, task_id: str) -> dict[str, Any] | None:
        """The supervisor's record for a task: the run id when it starts, the outcome when it ends."""
        try:
            payload = json.loads(
                (Path(self.tasks_dir) / "done" / f"{task_id}.json").read_text(encoding="utf-8")
            )
        except (OSError, ValueError):
            return None
        return payload if isinstance(payload, dict) else None

    def redirect_for(self, route: str) -> str:
        """Where a request should go instead of rendering (#346).

        Only a task that has become a run has somewhere better to be. Empty everywhere else, so
        the handler keeps rendering pages.
        """
        if "/attachment/" in route:
            # The download route is scoped by the conversation, and it follows the chain itself.
            return ""
        if route.startswith("/chat/") and len(route) > len("/chat/"):
            asked = route.split("/", 2)[2]
            head = self._chain(asked)[-1]
            # A redirect to itself would be a loop, so only a run that is not the head moves.
            return f"/chat/{urllib.parse.quote(head)}" if head != asked else ""
        if not route.startswith("/start/"):
            return ""
        record = self._task_record(route.split("/", 2)[2])
        if record is not None and str(record.get("error") or ""):
            # A run that failed to start has a run id but no conversation: handing the person to
            # /chat/<id> would answer 404 on the page that was supposed to explain (#362).
            return ""
        run_id = str((record or {}).get("run_id") or "")
        return f"/chat/{urllib.parse.quote(run_id)}" if run_id else ""

    def page_chat(self, run_id: str | None = None, query: str = "") -> Page | None:
        """The conversation a run had with its person (#232), and the front door to one (#354).

        Two views of one thing. The front door is an invitation and the list of conversations
        that exist, each with the last thing that was said, because a person arriving wants to
        know what is going on before being asked for input. A conversation is the transcript,
        read from `console.log`, with the composer at the bottom.

        The console talks to a live run through the same socket a terminal uses, so a person can
        answer here - but only when the run opened a console. The page says which case it is
        rather than offering a form that could not deliver: a closed console gets a form that
        starts a new run, and a sentence saying why the box is not the same box (#377).
        """
        from .console_stats import conversations

        if run_id is None:
            # One entry per conversation: a run that another run continues is the same
            # conversation, and the person sees it once (#379).
            found = tuple(
                item for item in conversations(self.workspace)
                if self._chain(item.run_id)[-1] == item.run_id
            )
            # The box at the top searches conversations, which is what this page lists (#393).
            # A run id still matches, so a person who has one can paste it.
            wanted = parse_qs(query).get("q", [""])[0].strip().lower()
            if wanted:
                # Searched across the whole chain, including the messages that continued a run:
                # those live in the console's link record, not in any transcript (#391, #393).
                found = tuple(
                    item for item in found
                    if _conversation_matches(self._merged(item.run_id) or item, wanted)
                )
            start = ""
            if self.queue_dir:
                picker = ""
                if self._attachment_store() is not None:
                    picker = (
                        '<label class="plus" title="attach files" aria-label="attach files">+'
                        '<input type="file" name="file" id="start-file" hidden multiple /></label>'
                    )
                start = f"""<form method="post" action="/runs/new" class="composer big" id="start-form">
  <input type="hidden" name="csrf" value="{esc(self.csrf_token)}" />
  <input type="hidden" name="attachments" id="start-attachments" value="" />
  {picker}
  <label class="grow">
    <span class="sr">your first message</span>
    <input type="text" name="task" maxlength="2000" required
           placeholder="Ask the team for something - your first message starts a run"
           aria-label="your first message" />
  </label>
  <button type="submit">Send</button>
</form>
<p class="hint" id="start-note">Your first message is the run's task; one run runs at a time, so a
run already going has to finish first. The files you attach go into the run's inputs before the
first message.</p>
<script>{START_JS}</script>"""

            def title_of(item: Any) -> str:
                for turn in item.turns:
                    said = " ".join(str(turn.text or "").split())
                    if said:
                        return said if len(said) <= 70 else said[:67].rstrip() + "..."
                return f"Conversation {item.run_id}"

            def preview(item: Any) -> str:
                for turn in reversed(item.turns):
                    said = " ".join(str(turn.text or "").split())
                    if said:
                        return esc(said[:160])
                return '<span class="muted">no message yet</span>'

            threads = "".join(
                f"""<a class="thread" href="/chat/{esc(item.run_id)}">
  <span class="title">{esc(title_of(item))}</span>
  <span class="meta"><span class="mono">{esc(ago(item.last_at))}</span>
    {'<span class="waiting">waiting for you</span>'
     if item.pending_question is not None else ''}</span>
  <span class="preview">{preview(item)}</span>
  <span class="rid mono">{esc(item.run_id)} - {len(item.turns)} turn(s)</span>
</a>"""
                for item in found
            ) or ('<p class="muted">No conversation yet. The first message above starts one.</p>')
            body = f"""<div class="chatpage">
<div class="hero"><h2>What should the team do?</h2>{start}</div>
<div class="threads">{threads}</div>
</div>"""
            return Page("Chat", body, "chat")

        thread = self._merged(run_id)
        if thread is None:
            return None
        # The head is where the conversation is now: its console is the one that can take a
        # message, and its liveness is the conversation's.
        head = thread.run_id
        chain = self._chain(run_id)
        # A conversation that outlived its run is several runs: the page says how many, so a
        # person who opens the run list later can tell why one conversation has two ids.
        runs_note = f" ({len(chain)} runs)" if len(chain) > 1 else ""
        pending = thread.pending_question
        waiting = (
            f'<p class="asking">The lead is waiting for you: "{esc(pending.text)}" '
            f'Answer with <span class="mono">orchestra chat</span>, or in the box below when this '
            f"run has its console open.</p>"
            if pending is not None else ""
        )
        bubbles = "".join(
            f"""<div class="msg {"me" if turn.from_person else "them"}">
  <span class="avatar" aria-hidden="true">{esc("you" if turn.from_person else "OR")}</span>
  <div class="bubble">
    {self._said(turn, head)}
    <div class="meta"><span class="mono">{esc(clock(turn.at))}</span>
      {''.join(f'<span class="pill">{esc(choice)}</span>' for choice in turn.choices)}</div>
  </div>
</div>"""
            for turn in thread.turns
        ) or '<p class="muted">this run has a console log with nothing in it yet</p>'
        reply = ""
        # A run that ended leaves its socket file behind, so the file alone proves nothing: when the
        # catalogue says this run is over, the page offers the box that continues the conversation
        # rather than one that cannot reach anything (#386). A run the catalogue knows nothing
        # about keeps the old behaviour: the file is all there is to go on.
        open_console = (self.workspace / "runs" / head / "console.sock").exists() and (
            not self._run_has_ended(head)
        )
        if open_console:
            reply = self._composer(head, hint="This is the same conversation a terminal attaches "
                                              "to: one of them holds it at a time, and the run has "
                                              "to be started with its console on.")
        elif self.queue_dir:
            # The run is over, and the box stays exactly where it was: same form, same route,
            # same field. What changes is what the console does with the message - it starts the
            # next run of this conversation (#379). Kevin: "comme si rien n'avait changé".
            # No sentence under the box: the owner asked for it gone (#395). A person does not
            # need the machinery explained, they need to see that something is happening - which
            # is the banner below, while the next run is being picked up.
            running_now = self._run_is_running(head)
            hint = "" if running_now else (
                "This run was started without a console: what you send here starts the next one "
                "in this conversation."
            )
            reply = self._composer(head, hint=hint)
        else:
            reply = ('<p class="hint">This run has finished, and this console has no queue, so it '
                     'cannot start another one.</p>')
        pending_run = self._continuation_pending(head)
        starting = (
            '<div class="starting" role="status" aria-live="polite">'
            '<span class="spinner" aria-hidden="true"></span>'
            "<div><strong>Starting the run</strong>"
            "<p>Your message is in. The team is picking it up now; this page follows the "
            "conversation on its own.</p></div></div>"
            if pending_run else ""
        )
        running = self._run_is_running(head) or pending_run
        body = f"""<div class="chatpage convo" data-run="{esc(head)}" data-live="{1 if running else 0}">
<p class="crumbs"><a href="/">All conversations</a> - {len(thread.turns)} turn(s), last at
<span class="mono">{esc(clock(thread.last_at))}</span> - run
<span class="mono">{esc(thread.run_id)}</span>{runs_note}.</p>
{waiting}
<div class="messages">{bubbles}</div>
{starting}
{reply}
</div>"""
        # No meta refresh: the script appends what is new, which keeps the composer and the
        # person's place in the conversation (#366). Without the script the page is what it was.
        return Page(chat_title(thread), body, "chat")

    def _said(self, turn: Any, head: str) -> str:
        """One turn's body: a message, an image, or a file with its name and size (#372)."""
        from .attachments import human_size
        from .chat_markdown import render_markdown

        if not getattr(turn, "is_attachment", False):
            return f'<div class="said">{render_markdown(turn.text)}</div>'
        attachment = turn.attachment
        key = str(attachment.get("key") or "")
        tail = key.rsplit("/", 1)[-1]
        url = f"/chat/{urllib.parse.quote(head)}/attachment/{urllib.parse.quote(tail)}"
        name = esc(str(attachment.get("name") or "file"))
        if str(attachment.get("content_type") or "").startswith("image/"):
            return (f'<a class="shot" href="{url}"><img src="{url}" alt="{name}" /></a>'
                    f'<div class="said-file">{name} <span class="muted">'
                    f'({esc(human_size(int(attachment.get("size") or 0)))})</span></div>')
        return (f'<div class="said-file"><a href="{url}">{name}</a> '
                f'<span class="muted">({esc(human_size(int(attachment.get("size") or 0)))})</span></div>')

    def _run_has_ended(self, run_id: str) -> bool:
        """Whether the catalogue records an end for this run (#386).

        The distinction matters because a finished run leaves its socket behind: a page that
        trusted the file offered a box whose message could not be delivered.
        """
        from .console_stats import _connect

        connection = None
        try:
            connection = _connect(self.workspace)
        except Exception:  # noqa: BLE001 - a page must render whatever the catalogue does
            return False
        if connection is None:
            return False
        try:
            row = connection.execute(
                "SELECT ended_at FROM sessions WHERE id = ?", (run_id,)
            ).fetchone()
        except Exception:  # noqa: BLE001
            return False
        finally:
            connection.close()
        return bool(row) and bool(str(row["ended_at"] or ""))

    def _run_is_running(self, run_id: str) -> bool:
        """A conversation that is still going refreshes itself; a finished one does not."""
        from .console_stats import _connect

        connection = None
        try:
            connection = _connect(self.workspace)
        except Exception:  # noqa: BLE001 - a page must render whatever the catalogue does
            return False
        if connection is None:
            return False
        try:
            row = connection.execute(
                "SELECT status FROM sessions WHERE id = ?", (run_id,)
            ).fetchone()
        except Exception:  # noqa: BLE001
            return False
        finally:
            connection.close()
        return bool(row) and str(row["status"]) == "running"

    def page_analytics(self) -> Page:
        """Where the tokens went, what they cost, and what keeps failing (#232).

        The chart is inline SVG with no script: a bar per day, the input tokens below the output
        tokens so the total is the height. Cost appears only when prices are configured, and
        the page names the models it has no price for instead of calling them free.
        """
        from .console_stats import ANALYTICS_DAYS, Analytics, analytics, human_tokens

        try:
            stats = analytics(self.workspace)
        except Exception:  # noqa: BLE001 - a page render must never fail a run
            stats = Analytics()

        month = stats.tokens
        cost = stats.total_cost
        cost_card = (
            f"<div class=\"card\"><div class=\"v\">${cost:,.2f}</div>"
            f"<div class=\"l\">{ANALYTICS_DAYS}d, priced models</div></div>"
            if cost is not None
            else "<div class=\"card\"><div class=\"v muted\">not configured</div>"
                 "<div class=\"l\">cost</div></div>"
        )
        cards = f"""<div class="cards">
  <div class="card"><div class="v">{human_tokens(month)}</div>
    <div class="l">tokens {ANALYTICS_DAYS}d</div></div>
  <div class="card"><div class="v">{human_tokens(sum(day.tokens_in for day in stats.days))} / \
{human_tokens(sum(day.tokens_out for day in stats.days))}</div>
    <div class="l">tokens in / out</div></div>
  <div class="card"><div class="v">{stats.sessions_total}</div><div class="l">runs {ANALYTICS_DAYS}d</div></div>
  <div class="card"><div class="v">{stats.errors_total}</div><div class="l">failed runs</div></div>
  {cost_card}
</div>"""

        price_note = ""
        if stats.prices.error:
            price_note = f'<p class="muted">{esc(stats.prices.error)}</p>'
        elif not stats.prices.configured:
            price_note = (
                '<p class="muted">Cost is not shown: no price table is configured. Set '
                f'<span class="mono">{esc("ORCH_MODEL_PRICES")}</span> to '
                '<span class="mono">{"model": {"in": 3, "out": 15}}</span> (dollars per million '
                'tokens) and this page will compute it.</p>'
            )

        chart = self._tokens_chart(stats.days)

        model_rows = "".join(
            f"""<tr>
  <td class="mono">{esc(use.model)}</td>
  <td>{use.exchanges}</td>
  <td>{human_tokens(use.tokens_in)}</td>
  <td>{human_tokens(use.tokens_out)}</td>
  <td>{human_tokens(use.tokens)}</td>
  <td><span class="share"><span style="width:{use.share * 100:.1f}%"></span></span>
    {use.share * 100:.0f}%</td>
</tr>"""
            for use in stats.per_model
        ) or f'<tr><td colspan="6" class="muted">no exchange in {ANALYTICS_DAYS} days</td></tr>'

        cost_section = ""
        if stats.prices.configured:
            priced = "".join(
                f'<tr><td class="mono">{esc(cost_row.model)}</td>'
                f'<td>{human_tokens(cost_row.tokens_in)}</td>'
                f'<td>{human_tokens(cost_row.tokens_out)}</td>'
                f'<td>{"-" if cost_row.amount is None else f"${cost_row.amount:,.2f}"}</td></tr>'
                for cost_row in stats.costs
            ) or '<tr><td colspan="4" class="muted">nothing to price yet</td></tr>'
            unpriced = (
                f'<p class="muted">No price for {esc(", ".join(stats.unpriced))}: their tokens are '
                "left out of the total, not counted as free.</p>"
                if stats.unpriced else ""
            )
            cost_section = f"""<h2>Cost</h2>
<table><thead><tr><th>model</th><th>in</th><th>out</th><th>cost</th></tr></thead>
<tbody>{priced}</tbody></table>{unpriced}"""

        error_days = "".join(
            f'<tr><td class="mono">{esc(day.day)}</td><td>{day.errors}</td>'
            f'<td>{day.sessions}</td><td>{human_tokens(day.tokens)}</td></tr>'
            for day in stats.days if day.errors
        ) or f'<tr><td colspan="4" class="muted">no failed run in {ANALYTICS_DAYS} days</td></tr>'

        signature_rows = "".join(
            f'<tr><td class="mono">{esc(sig.signature)}</td><td>{sig.count}</td>'
            f'<td class="muted mono">{esc(sig.last_seen)}</td></tr>'
            for sig in stats.signatures
        ) or '<tr><td colspan="3" class="muted">no error recorded</td></tr>'

        body = f"""{self._catalog_banner(self._catalog_health())}{cards}
{price_note}
<h2>Tokens per day</h2>
{chart}
<h2>Tokens by model</h2>
<table><thead><tr><th>model</th><th>exchanges</th><th>in</th><th>out</th><th>total</th>
<th>share</th></tr></thead><tbody>{model_rows}</tbody></table>
{cost_section}
<h2>Failed runs per day</h2>
<table><thead><tr><th>day</th><th>failed runs</th><th>runs</th><th>tokens</th></tr></thead>
<tbody>{error_days}</tbody></table>
<h2>What keeps failing</h2>
<table><thead><tr><th>signature</th><th>count</th><th>last seen</th></tr></thead>
<tbody>{signature_rows}</tbody></table>"""
        return Page("Analytics", body, "analytics")

    @staticmethod
    def _tokens_chart(days: tuple[Any, ...]) -> str:
        """An inline SVG of the window: input tokens under output tokens, one bar a day.

        No script and no dependency: the bars are rectangles with a `<title>`, so the numbers
        are in the page for a person, for a screen reader and for a test that reads the HTML.
        """
        from .console_stats import human_tokens

        peak = max((day.tokens for day in days), default=0)
        if not days or peak <= 0:
            return '<p class="muted">no exchange in this window</p>'
        width, height, gap = 900, 180, 2
        slot = width / len(days)
        bars: list[str] = []
        for index, day in enumerate(days):
            x = index * slot
            bar_w = max(1.0, slot - gap)
            height_in = (day.tokens_in / peak) * height
            height_out = (day.tokens_out / peak) * height
            label = (f"{day.day}: {human_tokens(day.tokens_in)} in, "
                     f"{human_tokens(day.tokens_out)} out, {day.sessions} run(s), "
                     f"{day.errors} failed")
            bars.append(
                f'<rect x="{x:.1f}" y="{height - height_in:.1f}" width="{bar_w:.1f}" '
                f'height="{height_in:.1f}" class="bar-in"><title>{esc(label)}</title></rect>'
                f'<rect x="{x:.1f}" y="{height - height_in - height_out:.1f}" '
                f'width="{bar_w:.1f}" height="{height_out:.1f}" class="bar-out">'
                f'<title>{esc(label)}</title></rect>'
            )
        first, last = days[0].day, days[-1].day
        return (
            f'<svg class="chart" viewBox="0 0 {width} {height + 18}" role="img" '
            f'aria-label="tokens per day, {esc(first)} to {esc(last)}, peak '
            f'{human_tokens(peak)}">{"".join(bars)}'
            f'<text x="0" y="{height + 14}" class="axis">{esc(first)}</text>'
            f'<text x="{width}" y="{height + 14}" class="axis" text-anchor="end">'
            f'{esc(last)}</text></svg>'
            f'<p class="muted">Peak {human_tokens(peak)} tokens. '
            '<span class="swatch bar-in"></span> input, '
            '<span class="swatch bar-out"></span> output.</p>'
        )

    def page_runs(self, query_string: str = "") -> Page:
        """Every run, filtered the way a person filters: one URL, one page of rows (#232)."""
        from .console_stats import RunsQuery, human_duration, human_tokens, runs

        params = urllib.parse.parse_qs(query_string, keep_blank_values=False)

        def one(name: str, default: str = "") -> str:
            return (params.get(name) or [default])[0]

        def number(name: str, default: int) -> int:
            try:
                return int(one(name, str(default)) or default)
            except ValueError:
                return default

        try:
            limit = max(1, min(200, number("limit", 25)))
        except ValueError:  # pragma: no cover - number() already guards
            limit = 25
        offset = max(0, number("offset", 0))
        query = RunsQuery(
            text=one("q"),
            status=one("status"),
            model=one("model"),
            since=one("since"),
            until=one("until"),
            errors_only=one("errors") in {"1", "true", "yes"},
            min_tokens=number("min_tokens", 0),
            min_duration_s=float(number("min_duration", 0)),
            sort=one("sort", "started"),
            limit=limit,
            offset=offset,
        )
        rows, total = runs(self.workspace, query)

        def link(**overrides: object) -> str:
            kept = {
                "q": query.text, "status": query.status, "model": query.model,
                "since": query.since, "until": query.until,
                "errors": "1" if query.errors_only else "",
                "min_tokens": str(query.min_tokens or ""),
                "min_duration": str(int(query.min_duration_s) or ""),
                "sort": query.sort, "limit": str(limit), "offset": str(offset),
            }
            kept.update({key: str(value) for key, value in overrides.items()})
            pairs = [f"{key}={urllib.parse.quote(value)}" for key, value in kept.items() if value]
            return "/runs?" + "&".join(pairs)

        body_rows = "".join(
            f"""<tr>
  <td><a href="/runs/{esc(run.id)}"><span class="mono">{esc(run.id)}</span></a></td>
  <td>{status_pill(run.status)}</td>
  <td class="task">{esc(run.task[:110])}</td>
  <td>{esc(run.units_accepted)}/{esc(run.units_total)}</td>
  <td>{esc(run.attempts)}</td>
  <td>{human_tokens(run.tokens)}</td>
  <td>{human_duration(run.duration_s)}</td>
  <td class="mono muted">{esc(run.models)}</td>
  <td class="muted mono">{esc(stamp(run.started_at))}</td>
</tr>"""
            for run in rows
        ) or '<tr><td colspan="9" class="muted">no run matches these filters</td></tr>'

        first = offset + 1 if rows else 0
        last = offset + len(rows)
        pager = f'<p class="muted">{first}-{last} of {total} run(s).'
        if offset > 0:
            pager += f' <a href="{esc(link(offset=max(0, offset - limit)))}">previous</a>'
        if last < total:
            pager += f' <a href="{esc(link(offset=offset + limit))}">next</a>'
        pager += "</p>"

        status_options = "".join(
            f'<option value="{esc(name)}"{" selected" if query.status == name else ""}>'
            f'{esc(name) or "any status"}</option>'
            for name in ("", "running", "accepted", "failed")
        )
        sort_options = "".join(
            f'<option value="{name}"{" selected" if query.sort == name else ""}>{name}</option>'
            for name in ("started", "tokens", "units", "status")
        )
        body = f"""{self._catalog_banner(self._catalog_health())}
<form method="get" action="/runs" class="filters">
  <label class="field grow">
    <span>search</span>
    <input type="search" name="q" value="{esc(query.text)}" placeholder="task or run id" />
  </label>
  <label class="field">
    <span>status</span>
    <select name="status">
      {status_options}
    </select>
  </label>
  <label class="field">
    <span>model</span>
    <input type="text" name="model" value="{esc(query.model)}" placeholder="any" />
  </label>
  <label class="field">
    <span>since</span>
    <input type="text" name="since" value="{esc(query.since)}" placeholder="2026-12-01" />
  </label>
  <label class="field">
    <span>until</span>
    <input type="text" name="until" value="{esc(query.until)}" placeholder="2026-12-31" />
  </label>
  <label class="field">
    <span>min tokens</span>
    <input type="number" name="min_tokens" value="{query.min_tokens or ''}" placeholder="0" />
  </label>
  <label class="field">
    <span>sort</span>
    <select name="sort">
      {sort_options}
    </select>
  </label>
  <label class="field check">
    <input type="checkbox" name="errors" value="1"{" checked" if query.errors_only else ""} />
    <span>errors only</span>
  </label>
  <button type="submit">Filter</button>
  <a class="reset" href="/runs">reset</a>
</form>
{pager}
<table><thead><tr><th>run</th><th>status</th><th>task</th><th>units</th><th>tries</th><th>tokens</th>
<th>duration</th><th>models</th><th>started</th></tr></thead><tbody>{body_rows}</tbody></table>"""
        return Page("Runs", body, "runs")

    def _pending_credentials(self) -> int:
        """How many credential requests are waiting for a person, for the flight deck."""
        from .credential_request import RequestError, RequestStore

        if not self.queue_dir:
            return 0
        try:
            return len(RequestStore(Path(self.queue_dir) / "vault-requests").pending())
        except (RequestError, OSError):
            return 0

    def page_live(self) -> Page:
        catalog = self._catalog_or_none()
        sessions = []
        if catalog is not None:
            try:
                sessions = [s for s in catalog.sessions() if s["status"] == "running"]
            finally:
                catalog.close()
        if not sessions:
            # A unit can be mid-call while the catalog says nothing is running (a killed
            # lead, a review that outlives it). The call files are still the truth (#177).
            pending = self._inflight_html(self._inflight())
            body = (
                '<h2>Live</h2><p class="muted">No session is running right now. '
                "Start one with <code>make demo</code> and reload this page.</p>" + pending
            )
            return Page("Live", body, "live", 3)
        links = "".join(
            f'<li><a href="/session/{esc(session["id"])}" class="mono">{esc(session["id"])}</a> '
            f"&mdash; {esc(session['task'][:90])}</li>"
            for session in sessions
        )
        body = (
            "<h2>Live</h2>"
            f"<p>{pill('live', 'live')} {len(sessions)} session(s) running. This page refreshes every 2 s.</p>"
            f"<ul>{links}</ul>"
            + self._inflight_html(self._inflight())
        )
        return Page("Live", body, "live", 2)

    def _inflight(self, session_id: str | None = None) -> list[dict[str, Any]]:
        """The model calls that are running right now (#157), the units' included (#177).

        The lead records its own in the catalog. A unit cannot - it mounts only its unit
        directory - so it writes one small file there, and this reads both.
        """
        catalog = self._catalog_or_none()
        rows: list[dict[str, Any]] = []
        if catalog is not None:
            try:
                rows = catalog.inflight(session_id)
            finally:
                catalog.close()
        runs = [session_id] if session_id else [p.name for p in (self.workspace / "runs").glob("*") if p.is_dir()]
        now = time.time()
        for run in runs:
            for path in sorted((self.workspace / "runs" / run / "exec").glob("*/call.json")):
                try:
                    record = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if not isinstance(record, dict):
                    continue
                try:
                    started = datetime.fromisoformat(str(record.get("started_at", ""))).timestamp()
                except ValueError:
                    started = now
                rows.append(
                    {
                        "id": f"{run}-{record.get('unit', path.parent.name)}",
                        "session_id": run,
                        "actor": record.get("actor") or f"worker:{record.get('unit', '')}",
                        "kind": record.get("kind", ""),
                        "model": record.get("model", ""),
                        "prompt": record.get("prompt", ""),
                        "error": record.get("error", ""),
                        "running_s": round(max(0.0, now - started), 1),
                    }
                )
        return rows

    def _inflight_html(self, rows: list[dict[str, Any]]) -> str:
        """What is being asked, to whom, and for how long: the answer to "is it stuck?"."""
        if not rows:
            return ""
        def shown(row: dict[str, Any]) -> str:
            text = f"failed: {row['error']}" if row.get("error") else ""
            return f'<span class="muted">{esc(text)}</span> ' if text else ""

        body = "".join(
            f"""<tr><td class="mono">{esc(row["actor"])}</td>
<td>{pill(esc(row["kind"]))}</td>
<td class="mono">{esc(row["model"] or "-")}</td>
<td class="mono">{esc(row["running_s"])} s</td>
<td>{shown(row)}<details data-key="inflight-{row["id"]}"><summary>prompt</summary>
{full_block(row["prompt"] or "", "prompt")}</details></td></tr>"""
            for row in rows
        )
        return (
            "<h2>In flight</h2>"
            '<p class="muted">A call that has not answered yet. The prompt is recorded before it is '
            "sent, so a slow model and a hung one no longer look the same.</p>"
            "<table><thead><tr><th>role</th><th>kind</th><th>model</th><th>running</th><th>prompt</th>"
            f"</tr></thead><tbody>{body}</tbody></table>"
        )

    def _memory_review(self, session_id: str) -> tuple[str, str]:
        """What the run's memory review did, read here so the console needs no agent code.

        ``queued`` is the state #171 is about: the job exists and nothing has answered it.
        A person sees the difference between owed and done, which is the whole point.
        """
        run_dir = self.workspace / "runs" / session_id
        status = run_dir / "curation.status.json"
        if status.is_file():
            try:
                data = json.loads(status.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return "unknown", "the outcome is unreadable"
            if isinstance(data, dict):
                return str(data.get("status", "unknown")), str(data.get("reason", ""))
            return "unknown", "the outcome is unreadable"
        if (run_dir / "curation.json").is_file():
            return "queued", ""
        return "none", ""

    def _skill_proposal(self, session_id: str) -> tuple[str, str, str]:
        """What the run's skill proposal did (#195), read from the run directory.

        ``queued`` means the proposal is owed, not lost: the job is there and the container
        has not answered yet. A run that ends before it does says so.
        """
        run_dir = self.workspace / "runs" / session_id
        status = run_dir / "skill.status.json"
        if status.is_file():
            try:
                data = json.loads(status.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return "unknown", "the outcome is unreadable", ""
            if isinstance(data, dict):
                return (
                    str(data.get("status", "unknown")),
                    str(data.get("reason", "")),
                    str(data.get("skill", "")),
                )
            return "unknown", "the outcome is unreadable", ""
        if (run_dir / "skill.json").is_file():
            return "queued", "", ""
        return "none", "", ""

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

        running = session["status"] == "running"
        run = self._run_json(session_id)
        units = run.get("tasks", [])
        unit_rows = "".join(
            f"""<tr><td class="mono">{esc(unit.get("id"))}</td>
<td>{status_pill(str(unit.get("status")))}</td>
<td>{esc(unit.get("attempts"))}</td>
<td class="mono">{esc(unit.get("verdict") or "-")}</td>
<td class="mono muted">{esc(unit.get("deliverable"))}</td></tr>"""
            for unit in units
        )

        graph = self._graph_svg(exchanges)
        bar, steps = self._timeline(exchanges)

        timeline = []
        for exchange in exchanges:
            head = " ".join((exchange.response or "").split())
            if head in {"{", "[", ""}:
                head = " ".join((exchange.prompt or "").split())[:110]
            head = head[:110] + ("..." if len(head) > 110 else "")
            timeline.append(
                f"""<details data-key="exchange-{exchange.seq}">
<summary><span class="mono muted">#{exchange.seq}</span>
  {pill(exchange.kind, "ok" if exchange.kind in {"session_finished", "skill_registered"} else "")}
  <strong>{esc(exchange.actor)}</strong>
  <span class="muted mono">{esc(exchange.model)}</span>
  <span class="muted">in {exchange.tokens_in} / out {exchange.tokens_out}</span>
  <span class="muted mono">sha {esc(exchange.hash[:10])}</span>
  <div class="muted">{esc(head)}</div>
</summary>
<h3>prompt</h3>{full_block(exchange.prompt, "prompt")}
<h3>response</h3>{full_block(exchange.response, "response")}
<p class="muted mono">prev {esc(exchange.prev_hash[:16])} &rarr; hash {esc(exchange.hash)}</p>
</details>"""
            )

        report = self._report_excerpt(session_id)
        inflight = self._inflight_html(self._inflight(session_id))
        review_status, review_reason = self._memory_review(session_id)
        skill_status, skill_reason, skill_name = self._skill_proposal(session_id)
        reason = f' <span class="muted">{esc(review_reason)}</span>' if review_reason else ""
        live_note = (
            f"<p>{pill('live', 'live')} this session is still running: the page refreshes every 2 s.</p>"
            if running
            else ""
        )
        writing = self._live_tokens(session_id) if running else ""
        live_block = (
            f"<h2>Writing now</h2>\n<p class=\"muted\">The model's answer as it arrives, read from this"
            f" run's own event log.</p>\n<pre class=\"stream\">{esc(writing)}</pre>"
            if writing
            else ""
        )
        body = f"""{live_note}
<div class="cards">
  <div class="card"><div class="v">{status_pill(session["status"])}</div><div class="l">status</div></div>
  <div class="card"><div class="v">{esc(session["units_accepted"])}/{esc(session["units_total"])}</div>
  <div class="l">units accepted</div></div>
  <div class="card"><div class="v">{esc(session["attempts"])}</div><div class="l">attempts</div></div>
  <div class="card"><div class="v">{esc(session["tokens"])}</div><div class="l">tokens</div></div>
  <div class="card"><div class="v">{len(exchanges)}</div><div class="l">exchanges</div></div>
</div>
{live_block}
<h2>Session</h2>
<table><tbody>
<tr><th>task</th><td>{esc(session["task"])}</td></tr>
<tr><th>provider</th><td class="mono">{esc(session["provider"])}</td></tr>
<tr><th>models</th><td class="mono">lead {esc(session["model_lead"])} / worker {esc(session["model_worker"])}</td></tr>
<tr><th>started</th><td class="mono">{esc(session["started_at"])}</td></tr>
<tr><th>ended</th><td class="mono">{esc(session["ended_at"] or "-")}</td></tr>
<tr><th>reused skill</th><td class="mono">{esc(session["reused_skill"] or "-")}</td></tr>
<tr><th>produced skill</th><td class="mono">{esc(session["produced_skill"] or "-")}</td></tr>
<tr><th>memory review</th><td>{status_pill(review_status)}{reason}</td></tr>
<tr><th>skill proposal</th><td>{status_pill(skill_status)}{skill_name}{skill_reason}</td></tr>
</tbody></table>
{inflight}
<h2>Exchange graph</h2>
<p class="muted">Nodes are the agents that spoke; an edge means one spoke after the other, the number is how
many exchanges travelled that way. Built from the log, so a session that is still running grows as it goes.</p>
{graph}
<h2>Timeline</h2>
<p class="muted">Each segment is one exchange, proportional to the time before the next one.</p>
{bar}
{steps}
<h2>Units</h2>
<table><thead><tr><th>unit</th><th>status</th><th>attempts</th><th>verdict</th><th>deliverable</th></tr></thead>
<tbody>{unit_rows or '<tr><td colspan="5" class="muted">no unit recorded</td></tr>'}</tbody></table>
<h2>Exchanges ({len(exchanges)})</h2>
{"".join(timeline) or '<p class="muted">no exchange recorded</p>'}
<h2>Report</h2>
<details data-key="report"><summary>report.md</summary>{full_block(report, "report")}</details>"""
        return Page(f"Session {session_id}", body, "sessions", 2 if running else 0)

    def _live_tokens(self, run_id: str, limit: int = 600) -> str:
        """What the model is writing right now, from the run's own event log (#259).

        Read from the registry rather than the catalogue: the catalogue holds closed
        exchanges, and the point of this block is the text before the exchange ends. A run
        whose log cannot be read shows nothing rather than an error.
        """
        path = self.workspace / "runs" / run_id / "registry.sqlite"
        if not path.exists():
            return ""
        connection = None
        try:
            connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            rows = connection.execute(
                "SELECT payload FROM events WHERE kind = 'token' ORDER BY seq DESC LIMIT ?", (limit,)
            ).fetchall()
        except sqlite3.Error:
            return ""
        finally:
            if connection is not None:
                connection.close()
        pieces: list[str] = []
        for row in reversed(rows):
            try:
                pieces.append(str(json.loads(row[0]).get("text", "")))
            except (TypeError, ValueError):
                continue
        return "".join(pieces)[-4000:]

    def page_catalog(self) -> Page:
        """Agents and skills in one place: which versions exist, which are still offered, and
        which ones actually ran (#232).

        Usage is only ever what the stack records. An agent version's use comes from the run
        registries, where the pick is logged; a skill's comes from the reuse entries in the
        catalogue. A version nobody used says zero, and the page never infers a use.
        """
        from .console_stats import CatalogView, catalog_view

        try:
            view = catalog_view(self.workspace)
        except Exception:  # noqa: BLE001 - a page render must never fail a run
            view = CatalogView()

        cards = f"""<div class="cards">
  <div class="card"><div class="v">{view.agents_active} / {view.agents_retired}</div>
    <div class="l">agents active / retired</div></div>
  <div class="card"><div class="v">{view.skills_active} / {view.skills_retired}</div>
    <div class="l">skills offered / retired</div></div>
  <div class="card"><div class="v">{len(view.agents)}</div><div class="l">agent versions</div></div>
  <div class="card"><div class="v">{len(view.skills)}</div><div class="l">skill versions</div></div>
</div>"""

        agent_rows = "".join(
            f"""<tr>
  <td><strong>{esc(agent.role)}</strong></td>
  <td class="mono">v{agent.version}</td>
  <td>{pill(agent.gate, "ok" if agent.active else "bad")}</td>
  <td class="mono muted">{esc(agent.model or "-")}</td>
  <td class="muted mono">{esc(agent.registered_at)}</td>
  <td>{agent.selected}</td>
  <td class="muted mono">{esc(agent.last_selected or "-")}</td>
</tr>"""
            for agent in view.agents
        ) or '<tr><td colspan="7" class="muted">no agent registered yet</td></tr>'

        skill_rows = "".join(
            f"""<tr>
  <td><strong>{esc(skill.name)}</strong></td>
  <td class="mono">v{skill.version}</td>
  <td>{pill(skill.gate, "ok" if skill.active else "bad")}</td>
  <td class="mono muted">{esc(skill.task_kind or "-")}</td>
  <td class="muted mono">{esc(skill.produced_in or "-")}</td>
  <td class="muted mono">{esc(skill.produced_at)}</td>
  <td>{skill.reused}</td>
  <td class="muted mono">{esc(skill.last_reused or "-")}</td>
</tr>"""
            for skill in view.skills
        ) or '<tr><td colspan="8" class="muted">no skill registered yet</td></tr>'

        other = (
            f'<p class="muted">{view.skills_other} skill version(s) carry a gate that is neither '
            "passed nor retired: they were rejected and are never offered.</p>"
            if view.skills_other else ""
        )
        body = f"""{self._catalog_banner(self._catalog_health())}{cards}
<p class="muted">Usage counts cover the last {view.window_days} days. An agent is "selected"
when the orchestrator picked that version for a unit; a skill is "reused" when a run took it
from the catalogue. A version nobody used reads zero, because that is what the record says.</p>
<h2>Agents</h2>
<table><thead><tr><th>role</th><th>version</th><th>gate</th><th>model</th><th>registered</th>
<th>selected</th><th>last selected</th></tr></thead><tbody>{agent_rows}</tbody></table>
<h2>Skills</h2>
<table><thead><tr><th>name</th><th>version</th><th>gate</th><th>task kind</th><th>produced in</th>
<th>produced at</th><th>reused</th><th>last reused</th></tr></thead>
<tbody>{skill_rows}</tbody></table>
{other}"""
        return Page("Agents & skills", body, "catalog")

    def page_agents(self) -> Page:
        catalog = self._catalog()
        try:
            agents = catalog.agents()
        finally:
            catalog.close()
        rows = "".join(
            f"""<tr><td><strong>{esc(agent["role"])}</strong></td>
<td class="mono">v{esc(agent["version"])}</td>
<td class="mono">{esc(agent["model"] or "-")}</td>
<td class="mono muted">{esc(agent["prompt_path"])}</td>
<td class="mono">{esc(agent["prompt_sha"][:16])}</td>
<td class="mono muted">{esc(", ".join(agent["tools"]))}</td>
<td class="muted mono">{esc(agent["created_at"])}</td></tr>"""
            for agent in agents
        )
        body = f"""<p class="muted">Each row is a prompt version the orchestrator can re-consume.
A changed prompt file becomes a new version; the digest is what a session points at.</p>
<table><thead><tr><th>role</th><th>version</th><th>model</th><th>prompt</th><th>prompt sha256</th><th>tools</th><th>registered</th></tr></thead>
<tbody>{rows or '<tr><td colspan="7" class="muted">no agent registered yet</td></tr>'}</tbody></table>"""  # noqa: E501
        return Page("Agents", body, "catalog")

    def page_skills(self) -> Page:
        catalog = self._catalog()
        try:
            skills = catalog.skills()
        finally:
            catalog.close()
        rows = "".join(
            f"""<tr><td><strong>{esc(skill["name"])}</strong></td>
<td class="mono">v{esc(skill["version"])}</td>
<td>{pill(skill["gate"], "ok" if skill["gate"] == "passed" else "bad")}</td>
<td class="mono">{esc(skill["task_kind"])}</td>
<td class="muted">{esc(skill["description"][:120])}</td>
<td class="mono muted">{esc(skill["path"])}</td>
<td class="mono">{esc(skill["digest"][:16])}</td>
<td class="mono muted">{esc(skill["session_id"])}</td></tr>"""
            for skill in skills
        )
        body = f"""<p class="muted">Only a skill whose gate passed can be reused by a later session.
The digest is the sha256 of its SKILL.md, so a version identifies an exact text.</p>
<table><thead><tr><th>name</th><th>version</th><th>gate</th><th>task kind</th><th>description</th><th>path</th><th>digest</th><th>session</th></tr></thead>
<tbody>{rows or '<tr><td colspan="8" class="muted">no skill registered yet</td></tr>'}</tbody></table>"""  # noqa: E501
        return Page("Skills", body, "catalog")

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
  <div class="card"><div class="v">{pill("intact" if chain.intact else "broken", "ok" if chain.intact else "bad")}</div>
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

    def page_schedules(self) -> Page:
        """What the scheduler will fire, read from the files it watches.

        Read-only on purpose: the schedule directory has exactly one writer, the
        orchestrator, and a console form would be a second one.
        """
        from . import scheduler as sched

        schedule_dir = Path(self.schedule_dir) if self.schedule_dir else None
        fired_dir = Path(self.fired_dir) if self.fired_dir else None
        schedules = sched.load_all(schedule_dir) if schedule_dir else []
        skipped = sched.unreadable(schedule_dir) if schedule_dir else []
        rows = ""
        for schedule in schedules:
            fired = sched.last_fired(fired_dir, schedule.id) if fired_dir else 0.0
            when = "never" if not fired else time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(fired))
            error = ""
            if fired_dir:
                marker = fired_dir / f"{schedule.id}.json"
                if marker.is_file():
                    try:
                        error = str(json.loads(marker.read_text(encoding="utf-8")).get("last_error", ""))
                    except ValueError:
                        error = "unreadable marker"
            rows += (
                f"<tr><td>{esc(schedule.id)}</td><td>{schedule.every_s}s</td>"
                f"<td>{esc(schedule.unit_id)}</td><td>{esc(schedule.image)}</td>"
                f"<td>{esc(when)}</td><td>{esc(error) or DASH}</td></tr>"
            )
        if schedule_dir is None:
            # No directory is not "zero schedules" (#340): the console never looked.
            state = (
                '<p class="pill warn">this console was not given a schedule directory, so it '
                "cannot see the schedules: set ORCH_SCHEDULE_DIR, the directory the orchestrator "
                "writes them into</p>"
            )
            count = ""
            empty = '<tr><td colspan="6" class="muted">unknown - the directory is not configured</td></tr>'
        else:
            state = ""
            count = f"{len(schedules)} schedule(s)."
            empty = '<tr><td colspan="6" class="muted">no schedules</td></tr>'
            if skipped:
                state = (
                    '<p class="pill warn">'
                    f"{len(skipped)} file(s) in the directory could not be read and are not in "
                    f"the table: {esc(', '.join(skipped))}. The scheduler still reads them, so a "
                    "schedule missing here may still fire.</p>"
                )
        body = f"""
<p class="muted">Written by the orchestrator only: the scheduler mounts this directory
read-only, so a write there fails with EROFS. {count}</p>
{state}
<table><thead><tr><th>id</th><th>every</th><th>unit</th><th>image</th>
<th>last fired</th><th>last error</th></tr></thead>
<tbody>{rows or empty}</tbody></table>"""
        return Page("Schedules", body, "schedules")

    def page_credentials(self) -> Page:
        """The credential requests still waiting for a person (#229).

        Read-only: the request directory has two writers already - the run that asks and the
        page service that answers - and a console form would be a third. What this page adds
        is the link, where the person already is, instead of a line in a log.
        """
        from .credential_request import RequestError, RequestStore

        requests = []
        unreadable = ""
        if not self.queue_dir:
            # Three situations used to render as one "nothing is waiting" (#336): nothing is
            # waiting, the console was given no directory to look in, and the directory could
            # not be read. Only the first is a fact about the world.
            unreadable = (
                "this console was not given a queue directory, so it cannot see the requests: "
                "set ORCH_QUEUE_DIR, the directory the runs write them into"
            )
        else:
            try:
                requests = RequestStore(Path(self.queue_dir) / "vault-requests").pending()
            except (RequestError, OSError) as exc:
                unreadable = (
                    f"the requests could not be read from {Path(self.queue_dir) / 'vault-requests'}: "
                    f"{exc}"
                )
        base = os.environ.get("ORCH_VAULT_REQUEST_URL", "").strip() or "http://127.0.0.1:8099"
        rows = ""
        for request in requests:
            rows += (
                f"<tr><td>{esc(request.site)}</td><td>{esc(request.run_id)}</td>"
                f"<td>{esc(request.unit)}</td><td>{esc(request.reason)}</td>"
                f'<td><a href="{esc(request.link(base))}">fill it in</a></td>'
                f"<td>{esc(request.expires_at)}</td></tr>"
            )
        if unreadable:
            state = f'<p class="pill warn">{esc(unreadable)}</p>'
            empty = '<tr><td colspan="6" class="muted">unknown - the list could not be read</td></tr>'
        else:
            state = ""
            empty = '<tr><td colspan="6" class="muted">nothing is waiting</td></tr>'
        body = f"""
<p class="muted">A run that needs a password it cannot get any other way asks here. The form
writes straight into the vault: what you type is never shown to the assistant and never stored
in the run. {"" if unreadable else f"{len(requests)} request(s) waiting."}</p>
{state}
<table><thead><tr><th>site</th><th>run</th><th>unit</th><th>why</th><th>link</th>
<th>expires</th></tr></thead>
<tbody>{rows or empty}</tbody></table>"""
        return Page("Credentials", body, "credentials")

    def _mcp_calls(self, limit: int = 50) -> list[dict[str, Any]]:
        """MCP calls are registry events, one per run directory."""
        rows: list[dict[str, Any]] = []
        for registry_path in sorted((self.workspace / "runs").glob("*/registry.sqlite")):
            try:
                connection = sqlite3.connect(f"file:{registry_path}?mode=ro", uri=True)
                connection.row_factory = sqlite3.Row
                found = connection.execute(
                    "SELECT ts, payload FROM events WHERE kind='mcp_call' ORDER BY seq DESC LIMIT ?", (limit,)
                ).fetchall()
                rows.extend({"ts": row["ts"], "payload": row["payload"]} for row in found)
                connection.close()
            except sqlite3.DatabaseError:
                continue
        rows.sort(key=lambda row: str(row["ts"]), reverse=True)
        return rows[:limit]

    def _web_steps(self, limit: int = 100) -> list[dict[str, Any]]:
        """Proxy decisions are registry events, one set per run directory."""
        rows: list[dict[str, Any]] = []
        for registry_path in sorted((self.workspace / "runs").glob("*/registry.sqlite")):
            try:
                connection = sqlite3.connect(f"file:{registry_path}?mode=ro", uri=True)
                connection.row_factory = sqlite3.Row
                found = connection.execute(
                    "SELECT ts, payload FROM events WHERE kind='web_step' ORDER BY seq DESC LIMIT ?", (limit,)
                ).fetchall()
                rows.extend({"ts": row["ts"], "payload": row["payload"]} for row in found)
                connection.close()
            except sqlite3.DatabaseError:
                continue
        rows.sort(key=lambda row: str(row["ts"]), reverse=True)
        return rows[:limit]

    def _screenshots(self) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        for path in sorted((self.workspace / "runs").glob("*/web/*.png")):
            try:
                found.append({"run": path.parent.parent.name, "name": path.name, "size": path.stat().st_size})
            except OSError:
                continue
        return found

    def page_web(self) -> Page:
        """What the browser did, and what it was refused: the allowlist at work."""
        steps = self._web_steps()
        rows = ""
        for row in steps:
            payload = json.loads(str(row["payload"]))
            allowed = bool(payload.get("allowed"))
            verdict = '<span class="ok">allowed</span>' if allowed else '<span class="bad">refused</span>'
            layer = str(payload.get("layer", ""))
            fix = str(payload.get("fix", ""))
            fix_note = f'<br><span class="muted">fix: {esc(fix)}</span>' if fix else ""
            rows += (
                f"<tr class=\"{'refused' if not allowed else ''}\"><td>{esc(str(row['ts']))}</td>"
                f"<td>{verdict}</td><td>{esc(str(payload.get('method', '')))}</td>"
                f"<td>{esc(str(payload.get('host', '')))}:{payload.get('port', '')}</td>"
                f"<td>{esc(layer or '-')}</td>"
                f"<td>{esc(str(payload.get('reason', '')))}{fix_note}</td></tr>"
            )
        shots = self._screenshots()
        shot_rows = "".join(
            f"<tr><td>{esc(shot['run'])}</td><td>{esc(shot['name'])}</td><td>{shot['size']} B</td></tr>"
            for shot in shots
        )
        refusals = sum(1 for row in steps if not json.loads(str(row["payload"])).get("allowed"))
        by_layer: dict[str, int] = {}
        for row in steps:
            layer = str(json.loads(str(row["payload"])).get("layer", ""))
            if layer:
                by_layer[layer] = by_layer.get(layer, 0) + 1
        layers = ""
        if by_layer:
            layers = "<p>Refused by layer: " + ", ".join(
                f"<strong>{esc(name)}</strong> {count}" for name, count in sorted(by_layer.items())
            ) + ". The layer is the whole answer: the allowlist is a host to add, the proxy is a "
            "service to start, the contract is a grant to widen, the tool is a grant to hand "
            "over, and the answer is a site that did not answer.</p>"
        body = f"""
<p class="muted">Every navigation, fill and refusal the allowlist proxy decided.
{len(steps)} step(s), {refusals} refused. A refusal is recorded with its host and the layer
that refused it, so "what did it try to reach, and what do I change" is answerable.</p>
{layers}
<table><thead><tr><th>when</th><th>decision</th><th>method</th><th>host</th><th>layer</th><th>reason</th></tr></thead>
<tbody>{rows or '<tr><td colspan="6" class="muted">no web step yet</td></tr>'}</tbody></table>
<h2>Screenshots</h2>
<table><thead><tr><th>run</th><th>file</th><th>size</th></tr></thead>
<tbody>{shot_rows or '<tr><td colspan="3" class="muted">none</td></tr>'}</tbody></table>"""
        return Page("Web", body, "web")

    def _mcp_available(self) -> list[dict[str, Any]]:
        """The index as rows: what could be installed, whether it is, and what it needs."""
        from . import mcp as mcpmod

        if not self.mcp_index:
            return []
        return [
            {
                "name": manifest.name,
                "version": manifest.version,
                "transport": manifest.transport,
                "network": manifest.network,
                "description": manifest.description,
                "image": manifest.image,
                "secrets": list(manifest.secrets),
            }
            for manifest in mcpmod.search(Path(self.mcp_index), "")
        ]

    def page_mcp(self) -> Page:
        """What can be installed, what is, and what they were asked to do.

        The installed list alone was the page, and it is empty until somebody installs
        something - so a person with five servers in the index and nothing installed saw an
        empty page and reported MCP as broken (#252). The index is the answer to "what is
        available", and it is a file this repository ships.
        """
        from . import mcp as mcpmod

        servers = mcpmod.installed(Path(self.mcp_dir)) if self.mcp_dir else []
        installed = {str(row.get("name", "")) for row in servers}
        server_rows = "".join(
            f"<tr><td>{esc(str(row.get('name', '')))}</td><td>{esc(str(row.get('version', '')))}</td>"
            f"<td>{esc(str(row.get('transport', '')))}</td>"
            f"<td>{esc(str(row.get('manifest_sha256', '')))[:12]}</td>"
            f"<td>{esc(str(row.get('approved_by', '')))}</td></tr>"
            for row in servers
        )
        available = self._mcp_available()
        available_rows = ""
        for row in available:
            state = "installed" if row["name"] in installed else "not installed"
            needs = [row["network"] if row["network"] != "none" else ""]
            if row["image"]:
                needs.append(f"image {row['image']}")
            if row["secrets"]:
                needs.append("secrets " + ", ".join(row["secrets"]))
            available_rows += (
                f"<tr><td>{esc(row['name'])}</td><td>{esc(row['version'])}</td>"
                f"<td>{esc(row['transport'])}</td><td>{esc(' / '.join(n for n in needs if n) or '-')}</td>"
                f"<td>{esc(state)}</td></tr>"
            )
        if not self.mcp_index:
            index_note = (
                '<p class="pill warn">This console was not told where the index is '
                "(ORCH_MCP_INDEX), so it can only list what is already installed.</p>"
            )
        elif not available:
            index_note = '<p class="muted">The index at ' + esc(str(self.mcp_index)) + " holds no servers.</p>"
        else:
            index_note = (
                f'<p class="muted">{len(available)} server(s) in the index, {len(installed)} installed. '
                "Installing one runs code this repository did not write, so it stays a decision: "
                "<code>orchestra mcp install --name NAME</code> asks first, and a run asks through the "
                "console before it uses one.</p>"
            )
        calls = self._mcp_calls()
        call_rows = ""
        for row in calls:
            payload = json.loads(str(row["payload"]))
            call_rows += (
                f"<tr><td>{esc(str(row['ts']))}</td><td>{esc(str(payload.get('agent', '') or '-'))}</td>"
                f"<td>{esc(str(payload.get('server', '')))}</td>"
                f"<td>{esc(str(payload.get('unit', '')))}</td><td>{payload.get('exit_code', '')}</td>"
                f"<td>{payload.get('duration_ms', '')} ms</td></tr>"
            )
        body = f"""
<h2>Available</h2>
{index_note}
<table><thead><tr><th>name</th><th>version</th><th>transport</th><th>needs</th><th>state</th></tr></thead>
<tbody>{available_rows or '<tr><td colspan="5" class="muted">nothing in the index</td></tr>'}</tbody></table>
<h2>Installed</h2>
<p class="muted">Installed with a decision, hashed at install time, and run in a sibling
container through the same queue a unit uses. {len(servers)} server(s).</p>
<table><thead><tr><th>name</th><th>version</th><th>transport</th><th>sha256</th><th>approved by</th></tr></thead>
<tbody>{server_rows or '<tr><td colspan="5" class="muted">none installed</td></tr>'}</tbody></table>
<h2>Recent calls</h2>
<table><thead><tr><th>when</th><th>agent</th><th>server</th><th>unit</th><th>exit</th><th>duration</th></tr></thead>
<tbody>{call_rows or '<tr><td colspan="6" class="muted">no calls yet</td></tr>'}</tbody></table>"""
        return Page("MCP", body, "mcp")

    def page_memory(self) -> Page:
        """What long-term memory holds, read straight from the graph.

        Read-only by construction: the only statements this page sends are reads, and
        a test refuses any other verb in this module. When the database is not
        configured or not reachable, the page says so instead of showing an empty
        table that would read as "there is no memory".
        """
        from .memory import Neo4jLongTerm
        from .neo4j_store import Neo4jError, client_from_env

        client = client_from_env(dict(_os.environ))
        if client is None:
            return Page(
                "Memory",
                '<p class="muted">No memory database is configured:'
                " set ORCH_NEO4J_URL and ORCH_NEO4J_PASSWORD.</p>",
                "memory",
            )
        try:
            store = Neo4jLongTerm(client)
            entries = store.entries()
            intact = store.verify()
        except Neo4jError as error:
            return Page(
                "Memory",
                f'<p class="muted">The memory database is unreachable:'
                f" {esc(str(error))}</p>",
                "memory",
            )
        superseded = {entry.supersedes for entry in entries if entry.supersedes}
        current = [entry for entry in entries if entry.id not in superseded]
        entities, themes, relations, membership = [], [], [], []
        mentions: list[dict[str, str]] = []
        try:
            from .knowledge import KnowledgeGraph

            knowledge = KnowledgeGraph(client)
            entities = knowledge.entities()
            themes = knowledge.themes()
            relations = knowledge.relations()
            membership = knowledge.membership()
            mentions = knowledge.mentions()
        except Exception:  # the page must still show the entries when the graph is empty
            entities, themes, relations, membership, mentions = [], [], [], [], []
        about: dict[str, list[str]] = {}
        for mention in mentions:
            about.setdefault(mention["memory"], []).append(mention["entity_name"])
        rows = "".join(
            f"<tr><td><span class=\"mono\">{esc(entry.id)}</span></td><td>{esc(entry.scope)}</td>"
            f"<td>{esc(entry.text[:160])}</td><td>{esc(', '.join(about.get(entry.id, [])) or '-')}</td>"
            f"<td><span class=\"mono\">{esc(entry.source)}</span></td>"
            f"<td>{esc(entry.ts)}</td>"
            f"<td>{'superseded' if entry.id in superseded else 'current'}</td></tr>"
            for entry in sorted(entries, key=lambda item: item.ts, reverse=True)
        )
        chains = ""
        for entry in current:
            trail = store.history(entry.id)
            if len(trail) < 2:
                continue
            steps = " &rarr; ".join(
                f'<span class="mono">{esc(step.id)}</span> <span class="muted">{esc(step.ts)}</span>'
                for step in trail
            )
            chains += f"<li>{steps}</li>"
        graph = self._memory_graph_svg(current, entries, mentions)
        alarm = (
            '<p class="muted">verify: every entry still hashes to what it claims.</p>'
            if intact
            else '<p><strong>verify failed:</strong> an entry no longer matches its digest. '
            "The store was edited outside the orchestrator.</p>"
        )
        # The catalogue is only asked how many refusals it recorded: a memory page without one
        # still has the graph, the entries and the verify result to show (#245).
        refusals = 0
        refusals_catalog = self._catalog_or_none()
        if refusals_catalog is not None:
            try:
                refusals = sum(
                    1
                    for exchange in refusals_catalog.exchanges()
                    if str(getattr(exchange, "kind", "")) == "memory_refused"
                )
            finally:
                refusals_catalog.close()
        counted = f"{len(entries)} {'entry' if len(entries) == 1 else 'entries'}"
        knowledge_sections = self._knowledge_sections(entities, themes, relations, membership)
        body = f"""
<p class="muted">{counted}, {len(current)} current, read from the graph.
Every entry carries its source; a correction supersedes the entry it replaces and the
old one stays readable.</p>
{alarm}
<p class="muted">{refusals} write(s) refused by the memory layer.</p>
<table><thead><tr><th>id</th><th>scope</th><th>text</th><th>about</th><th>source</th><th>when</th><th>state</th></tr></thead>
<tbody>{rows or '<tr><td colspan="7" class="muted">nothing remembered yet</td></tr>'}</tbody></table>
<h2>Correction chains</h2>
<ul>{chains or '<li class="muted">no corrections yet</li>'}</ul>
<h2>Graph</h2>
<p class="muted">Entries, the corrections that replaced them, and the entities they are about
(dashed): two entries about the same entity meet at it.</p>
{graph}
{knowledge_sections}"""
        return Page("Memory", body, "memory")

    def _knowledge_sections(self, entities: list[Any], themes: list[Any], relations: list[Any],
                            membership: list[dict[str, str]]) -> str:
        """Themes, entities and the relations that carry their own knowledge."""
        if not entities and not relations:
            return (
                '<h2>Knowledge graph</h2><p class="muted">No entity or relation yet: the entries '
                "above are the whole memory.</p>"
            )
        names = {entity.id: entity.name for entity in entities}
        kinds = {entity.id: entity.kind for entity in entities}
        members: dict[str, list[str]] = {}
        for row in membership:
            members.setdefault(row["theme"], []).append(row["entity_name"])
        theme_rows = "".join(
            f"<tr><td>{esc(name)}</td><td>{esc(', '.join(members.get(name, [])) or '-')}</td></tr>"
            for name in (theme.name for theme in themes)
        )
        superseded = {relation.supersedes for relation in relations if relation.supersedes}
        relation_rows = "".join(
            f"<tr><td>{esc(names.get(relation.subject, relation.subject))}</td>"
            f"<td><span class=\"mono\">{esc(relation.predicate)}</span></td>"
            f"<td>{esc(names.get(relation.object, relation.object))}</td>"
            f"<td>{esc(relation.statement)}</td>"
            f"<td><span class=\"mono\">{esc(relation.source)}</span></td>"
            f"<td>{esc(relation.ts)}</td>"
            f"<td>{'superseded' if relation.id in superseded else 'current'}</td></tr>"
            for relation in relations
        )
        entity_rows = "".join(
            f"<tr><td>{esc(entity.name)}</td><td>{esc(entity.kind)}</td>"
            f"<td>{esc(', '.join(entity.aliases) or '-')}</td><td>{esc(entity.scope)}</td>"
            f"<td><span class=\"mono\">{esc(entity.source)}</span></td><td>{esc(entity.ts)}</td></tr>"
            for entity in entities
        )
        return f"""<h2>Themes</h2>
<table><thead><tr><th>theme</th><th>entities</th></tr></thead>
<tbody>{theme_rows or '<tr><td colspan="2" class="muted">no theme yet</td></tr>'}</tbody></table>
<h2>Entities</h2>
<p class="muted">A merged entity keeps the names it absorbed, so a relation that pointed at a
duplicate still answers.</p>
<table><thead><tr><th>name</th><th>kind</th><th>absorbed</th><th>scope</th><th>source</th><th>when</th></tr></thead>
<tbody>{entity_rows or '<tr><td colspan="6" class="muted">no entity yet</td></tr>'}</tbody></table>
<h2>Relations</h2>
<p class="muted">A relation is a statement with two ends, sourced like an entry:
the predicate is on the arrow; the sentence, the source and the state are in the table.</p>
<table><thead><tr><th>subject</th><th>relation</th><th>object</th><th>what it says</th>
<th>source</th><th>when</th><th>state</th></tr></thead>
<tbody>{relation_rows or '<tr><td colspan="7" class="muted">no relation yet</td></tr>'}</tbody></table>
<h2>Knowledge graph</h2>
{self._knowledge_svg(entities, relations, kinds)}"""

    def _knowledge_svg(self, entities: list[Any], relations: list[Any], kinds: dict[str, str]) -> str:
        """Entities as nodes, relations as labelled arrows, all inline."""
        if not entities:
            return '<p class="muted">nothing to draw</p>'
        ordered = sorted(entities, key=lambda entity: entity.name)
        positions: dict[str, tuple[int, int]] = {}
        for index, entity in enumerate(ordered):
            column, row = index % 3, index // 3
            positions[entity.id] = (40 + column * 300, 40 + row * 130)
        width = 40 + min(3, len(ordered)) * 300
        height = 40 + ((len(ordered) - 1) // 3 + 1) * 130
        superseded = {relation.supersedes for relation in relations if relation.supersedes}
        edges = ""
        for relation in relations:
            start = positions.get(relation.subject)
            end = positions.get(relation.object)
            if start is None or end is None:
                continue
            dash = ' stroke-dasharray="6 4"' if relation.id in superseded else ""
            edges += (
                f'<line x1="{start[0]}" y1="{start[1]}" x2="{end[0]}" y2="{end[1]}"'
                f' stroke="#3f4757" stroke-width="1.5"{dash} marker-end="url(#karrow)">'
                f"<title>{esc(relation.predicate)}: {esc(relation.statement)} "
                f"(source {esc(relation.source)})</title></line>"
            )
            mid_x = (start[0] + end[0]) // 2
            mid_y = (start[1] + end[1]) // 2
            edges += (
                f'<text x="{mid_x}" y="{mid_y - 4}" fill="#8ab4ff" font-size="10"'
                f' font-family="monospace">{esc(relation.predicate)}</text>'
            )
        nodes = "".join(
            f'<g><rect x="{positions[entity.id][0] - 20}" y="{positions[entity.id][1] - 16}"'
            f' rx="6" width="170" height="34" fill="#1b1f27" stroke="#3f4757"/>'
            f'<text x="{positions[entity.id][0] - 12}" y="{positions[entity.id][1] + 3}"'
            f' fill="#e6e8ee" font-size="11">{esc(entity.name)}</text>'
            f'<text x="{positions[entity.id][0] - 12}" y="{positions[entity.id][1] + 15}"'
            f' fill="#a7adba" font-size="9">{esc(kinds.get(entity.id, ""))}</text></g>'
            for entity in ordered
        )
        return (
            f'<svg viewBox="0 0 {width} {height}" width="100%" height="{height}" role="img"'
            ' aria-label="knowledge graph">'
            '<defs><marker id="karrow" markerWidth="8" markerHeight="8" refX="6" refY="3" orient="auto">'
            '<path d="M0,0 L6,3 L0,6 z" fill="#3f4757"/></marker></defs>'
            f"{edges}{nodes}</svg>"
        )

    def _memory_graph_svg(self, current: list[Any], entries: list[Any],
                          mentions: list[dict[str, str]] | None = None) -> str:
        """The current chains and the entities their entries mention, drawn inline: no script, no external asset.

        An entity two entries mention is drawn once, so the two meet at it.
        """
        if not entries:
            return '<p class="muted">nothing to draw</p>'
        by_id = {entry.id: entry for entry in entries}
        superseded = {entry.supersedes for entry in entries if entry.supersedes}
        roots = [entry for entry in current if entry.id not in superseded]
        positions: dict[str, tuple[int, int]] = {}
        for column, root in enumerate(roots):
            trail = [root]
            walker = by_id.get(root.id)
            seen = {root.id}
            while walker is not None and walker.supersedes and walker.supersedes in by_id:
                if walker.supersedes in seen:
                    break
                seen.add(walker.supersedes)
                walker = by_id[walker.supersedes]
                trail.append(walker)
            for row, entry in enumerate(trail):
                positions[entry.id] = (60 + column * 220, 40 + row * 70)
        per_column: dict[int, int] = {}
        for x, _ in positions.values():
            per_column[x] = per_column.get(x, 0) + 1
        rows_needed = max(per_column.values(), default=1)
        drawn = [mention for mention in mentions or [] if mention["memory"] in positions]
        named: dict[str, tuple[str, str]] = {}
        for mention in drawn:
            named.setdefault(mention["entity"], (mention["entity_name"], mention["kind"]))
        ordered = sorted(named, key=lambda entity_id: (named[entity_id][0].casefold(), entity_id))
        entity_y = 40 + rows_needed * 70 + 60
        spots = {entity_id: (60 + index * 220, entity_y) for index, entity_id in enumerate(ordered)}
        width = max(240, 60 + max(len(roots), len(ordered)) * 220)
        height = entity_y + 50 if ordered else max(100, 50 + rows_needed * 70)
        edges = ""
        for entry in entries:
            if not entry.supersedes or entry.id not in positions or entry.supersedes not in positions:
                continue
            x1, y1 = positions[entry.id]
            x2, y2 = positions[entry.supersedes]
            edges += (
                f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" stroke="#3f4757" stroke-width="1.5"'
                ' marker-end="url(#arrow)"/>'
            )
        for mention in drawn:
            x1, y1 = positions[mention["memory"]]
            x2, y2 = spots[mention["entity"]]
            edges += (
                f'<line x1="{x1 + 30}" y1="{y1 + 16}" x2="{x2 + 30}" y2="{y2 - 18}" stroke="#3fb950"'
                ' stroke-width="1.2" stroke-dasharray="4 3" marker-end="url(#mention)">'
                f"<title>{esc(mention['memory'])} mentions {esc(mention['entity_name'])}</title></line>"
            )
        nodes = "".join(
            f'<g><rect x="{x - 45}" y="{y - 16}" rx="6" width="150" height="32" fill="#1b1f27"'
            f' stroke="{"#8ab4ff" if entry.id in superseded else "#3f4757"}"/>'
            f'<text x="{x - 38}" y="{y + 4}" fill="#e6e8ee" font-size="11" font-family="monospace">'
            f"{esc(entry.id)}</text>"
            f'<text x="{x - 38}" y="{y + 26}" fill="#a7adba" font-size="10">{esc(entry.scope)}</text></g>'
            for entry in entries
            for x, y in [positions.get(entry.id, (0, 0))]
            if entry.id in positions
        )
        nodes += "".join(
            f"<g><title>{esc(name)}</title>"
            f'<rect x="{x - 45}" y="{y - 16}" rx="16" width="150" height="32" fill="#14261d" stroke="#3fb950"/>'
            f'<text x="{x - 34}" y="{y + 4}" fill="#e6e8ee" font-size="11">'
            f"{esc(name) if len(name) <= 22 else esc(name[:21]) + '&hellip;'}</text>"
            f'<text x="{x - 34}" y="{y + 30}" fill="#a7adba" font-size="10">{esc(kind)}</text></g>'
            for entity_id, (x, y) in spots.items()
            for name, kind in [named[entity_id]]
        )
        return (
            f'<svg viewBox="0 0 {width} {height}" width="100%" height="{height}" role="img"'
            ' aria-label="memory chains">'
            '<defs><marker id="arrow" markerWidth="8" markerHeight="8" refX="6" refY="3" orient="auto">'
            '<path d="M0,0 L6,3 L0,6 z" fill="#3f4757"/></marker>'
            '<marker id="mention" markerWidth="8" markerHeight="8" refX="6" refY="3" orient="auto">'
            '<path d="M0,0 L6,3 L0,6 z" fill="#3fb950"/></marker></defs>'
            f"{edges}{nodes}</svg>"
        )

    # -- routing ------------------------------------------------------------
    def render(self, path: str) -> tuple[int, str]:
        """A page, or the reason there is nothing to show yet.

        Every page reads the catalogue, and the console no longer creates one: before the first
        run has written it, the console says so rather than showing empty tables that read like
        a bug.
        """
        try:
            return self._render(path)
        except CatalogUnavailable as exc:
            return 200, self._shell(Page(
                "No catalogue yet",
                f'<p class="muted">{esc(str(exc))}</p>'
                '<p class="muted">Start a run, then reload this page.</p>',
            ))
        except sqlite3.DatabaseError as exc:
            # A catalogue that exists and is not a database used to leave the handler raising,
            # which closes the connection on the person (#364). It is a page, and it says what
            # it knows: the file, the reason, and that nothing on it can be trusted.
            return 200, self._shell(Page(
                "Catalogue unreadable",
                f'<p class="alarm">The catalogue at {esc(catalog_path(self.workspace))} cannot be '
                f"read: {esc(str(exc))}. Nothing on this page is a statement about your "
                "runs.</p>",
            ))

    def _render(self, path: str) -> tuple[int, str]:
        route = unquote(urlparse(path).path).rstrip("/") or "/"
        if route == "/":
            # The chat is the front door (#354): a person arriving here wants to talk to the
            # team, not to read a dashboard. The flight deck is one click away, at /deck.
            page = self.page_chat(query=urlparse(path).query)
            assert page is not None  # the list page always renders
            return 200, self._shell(page)
        if route == "/deck":
            return 200, self._shell(self.page_home())
        if route == "/runs":
            return 200, self._shell(self.page_runs(urlparse(path).query))
        if route == "/api/runs":
            return 200, self._api_runs(urlparse(path).query)
        if route == "/analytics":
            return 200, self._shell(self.page_analytics())
        if route == "/api/analytics":
            from .console_stats import analytics

            return 200, json.dumps(analytics(self.workspace).as_dict(), indent=2)
        if route == "/chat":
            page = self.page_chat()
            assert page is not None  # the list page always renders
            return 200, self._shell(page)
        if route.startswith("/chat/"):
            page = self.page_chat(route.split("/", 2)[2])
            if page is None:
                return 404, self._shell(Page("Not found", "<p>no conversation for this run</p>"))
            return 200, self._shell(page)
        if route == "/api/chat":
            from .console_stats import conversations

            return 200, json.dumps(
                [item.as_dict() for item in conversations(self.workspace)], indent=2
            )
        if route.startswith("/api/chat/"):
            from .chat_markdown import render_markdown

            found = self._merged(route.split("/", 3)[3])
            if found is None:
                return 404, json.dumps({"error": "no conversation for this run"})
            payload = found.as_dict()
            # The script that appends a new turn shows what the page shows: one renderer, and the
            # HTML is escaped there before it is decorated (#368).
            for turn in payload["turns"]:
                turn["html"] = render_markdown(turn["text"])
            return 200, json.dumps(payload, indent=2)
        if route == "/catalog":
            return 200, self._shell(self.page_catalog())
        if route == "/api/catalog":
            from .console_stats import catalog_view

            return 200, json.dumps(catalog_view(self.workspace).as_dict(), indent=2)
        if route in REDIRECTS:
            # A route that moved keeps working for anyone whose bookmark is older than the
            # move; the handler sends the Location, and a test reads the same answer here.
            return 308, ""
        if route.startswith("/start/"):
            page = self.page_start(route.split("/", 2)[2])
            if page is None:
                return 404, self._shell(Page("Not found", "<p>no such task</p>"))
            return 200, self._shell(page)
        if route.startswith("/runs/"):
            run_id = route.split("/", 2)[2]
            page = self.page_session(run_id)
            if page is None:
                return 404, self._shell(Page("Not found", "<p>unknown run</p>"))
            return 200, self._shell(page)
        if route == "/api/overview":
            from .console_stats import overview

            return 200, json.dumps(overview(self.workspace).as_dict(), indent=2)
        if route == "/live":
            return 200, self._shell(self.page_live())
        if route == "/agents":
            return 200, self._shell(self.page_agents())
        if route == "/skills":
            return 200, self._shell(self.page_skills())
        if route == "/web":
            return 200, self._shell(self.page_web())
        if route == "/memory":
            return 200, self._shell(self.page_memory())
        if route == "/mcp":
            return 200, self._shell(self.page_mcp())
        if route == "/schedules":
            return 200, self._shell(self.page_schedules())
        if route == "/credentials":
            return 200, self._shell(self.page_credentials())
        if route == "/chain":
            return 200, self._shell(self.page_chain())
        if route.startswith("/session/"):
            page = self.page_session(route.split("/", 2)[2])
            if page is None:
                return 404, self._shell(Page("Not found", "<p>unknown session</p>"))
            return 200, self._shell(page)
        if route.startswith("/pages/"):
            return self._published_page(route.split("/", 2)[2])
        if route.startswith("/api/"):
            return 200, json.dumps(self.api(route), indent=2)
        return 404, self._shell(Page("Not found", "<p>no such page</p>"))

    def _api_runs(self, query_string: str) -> str:
        """The runs table as JSON: the same filters, the same rows, asserted by tests."""
        from .console_stats import RunsQuery, runs

        params = urllib.parse.parse_qs(query_string, keep_blank_values=False)

        def one(name: str, default: str = "") -> str:
            return (params.get(name) or [default])[0]

        def number(name: str, default: int) -> int:
            try:
                return int(one(name, str(default)) or default)
            except ValueError:
                return default

        rows, total = runs(self.workspace, RunsQuery(
            text=one("q"), status=one("status"), model=one("model"), since=one("since"),
            until=one("until"), errors_only=one("errors") in {"1", "true", "yes"},
            min_tokens=number("min_tokens", 0), min_duration_s=float(number("min_duration", 0)),
            sort=one("sort", "started"), limit=number("limit", 25), offset=number("offset", 0),
        ))
        return json.dumps({
            "total": total,
            "count": len(rows),
            "runs": [
                {"id": r.id, "task": r.task, "status": r.status, "started_at": r.started_at,
                 "duration_s": round(r.duration_s, 3), "units_total": r.units_total,
                 "units_accepted": r.units_accepted, "attempts": r.attempts,
                 "tokens": r.tokens, "models": r.models, "running": r.running}
                for r in rows
            ],
        }, indent=2)

    def _published_page(self, run_id: str) -> tuple[int, str]:
        """Serve a page the run published, fetched from the store on demand.

        The store is never exposed: the person opens one loopback URL, the console asks
        the store for the object, and the page comes back exactly as it was rendered.
        """
        from .publish import PublishError, S3Client, StoreUnavailable, config_from_env

        if not run_id or "/" in run_id:
            return 404, self._shell(Page("Not found", "<p>unknown page</p>"))
        try:
            store = config_from_env(dict(os.environ))
        except PublishError as exc:
            # Configured and unusable is not the same as absent (#332): the first sends a
            # person to the credentials they set, the second to the store they never set.
            return 503, self._shell(
                Page("Pages", "<p>the page store is configured but not usable: "
                              f"{html.escape(str(exc))}</p>")
            )
        if store is None:
            return 404, self._shell(
                Page("Pages", "<p>no page store is configured, so nothing has been published</p>")
            )
        try:
            page = S3Client(store).get(f"runs/{run_id}/index.html").decode("utf-8", "replace")
        except StoreUnavailable as exc:
            return 503, self._shell(
                Page("Pages", f"<p>the page store did not answer: {html.escape(str(exc))}</p>")
            )
        except PublishError as exc:
            # The store answered, and said no: 404 only when it said the object is not there.
            # A refused signature or a forbidden bucket is the store failing, not the page.
            missing = "HTTP 404" in str(exc)
            return (404 if missing else 503), self._shell(
                Page("Not found" if missing else "Pages", f"<p>{html.escape(str(exc))}</p>")
            )
        # The page is already a complete document: it is returned as it was rendered, not
        # wrapped in the console shell, so what a person sees is what the run published.
        return 200, page

    def api(self, route: str) -> Any:
        if route == "/api/schedules":
            # Schedules live in their own directory, not in the catalogue: this answer does not
            # depend on a run having happened.
            from . import scheduler as sched

            schedule_dir = Path(self.schedule_dir) if self.schedule_dir else None
            fired_dir = Path(self.fired_dir) if self.fired_dir else None
            return [
                {
                    **schedule.as_dict(),
                    "last_fired_at": sched.last_fired(fired_dir, schedule.id) if fired_dir else 0.0,
                }
                for schedule in (sched.load_all(schedule_dir) if schedule_dir else [])
            ]
        catalog = self._catalog_or_none()
        if catalog is None:
            # "Nothing has run" and "the file is not there" are the same fact, and an empty
            # answer says it without pretending the console is broken.
            if route in {"/api/sessions", "/api/agents", "/api/skills"}:
                return []
            if route == "/api/chain":
                return {"intact": True, "rows": 0, "head": "", "broken_at": None, "reason": ""}
            return {"error": "no catalogue yet"}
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
            # A static page never refreshes: there is no live catalog behind it.
            target.write_text(self._shell(Page(page.title, page.body, page.active)), encoding="utf-8")
            written.append(target)

        chat_page = self.page_chat()
        if chat_page is not None:
            write("index.html", chat_page)
        write("deck.html", self.page_home())
        write("catalog.html", self.page_catalog())
        write("agents.html", self.page_agents())
        write("skills.html", self.page_skills())
        write("chain.html", self.page_chain())

        catalog = self._catalog_or_none()
        session_ids = []
        if catalog is not None:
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
            text = re.sub(r'href="/runs/([^"]+)"', r'href="session-\1.html"', text)
            text = text.replace('href="/catalog"', 'href="catalog.html"')
            text = text.replace('href="/agents"', 'href="agents.html"')
            text = text.replace('href="/skills"', 'href="skills.html"')
            text = text.replace('href="/chain"', 'href="chain.html"')
            text = text.replace('href="/memory"', 'href="memory.html"')
            text = text.replace('href="/live"', 'href="index.html"')
            text = text.replace('href="/"', 'href="index.html"')
            path.write_text(text, encoding="utf-8")
        return written


#: How many files one request may carry (#415). A first message is not a delivery, but a person
#: who has three documents should not have to start three runs to send them.
MAX_START_ATTACHMENTS = 10


def _start_attachments(items: Any) -> list[dict[str, Any]]:
    """The files a person attached to a request, cleaned before they reach the queue (#415).

    A key is only kept when it is under the ``pending/`` prefix this console itself writes: a
    form that named a run's key would make the lead fetch a file that belongs to another run,
    which is exactly what the per-run prefixes exist to prevent.
    """
    from .attachments import PENDING

    kept: list[dict[str, Any]] = []
    for item in list(items or [])[:MAX_START_ATTACHMENTS]:
        if not isinstance(item, dict):
            continue
        key = str(item.get("key") or "")
        if not key.startswith(f"{PENDING}/"):
            continue
        try:
            size = int(item.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        kept.append(
            {
                "key": key,
                "name": str(item.get("name") or "file")[:200],
                "size": size,
                "content_type": str(item.get("content_type") or "")[:100],
            }
        )
    return kept


#: The start form's one script: attach the files first, then send the words (#415). Without
#: JavaScript the form still starts a run; it just cannot carry a file.
START_JS = """
(function () {
  var form = document.getElementById("start-form");
  var picker = document.getElementById("start-file");
  var held = document.getElementById("start-attachments");
  var note = document.getElementById("start-note");
  if (!form || !picker || !held) { return; }
  function say(why) { if (note) { note.textContent = why; } }
  function token() {
    var field = form.querySelector("input[name=csrf]");
    return field ? field.value : "";
  }
  function one(file) {
    var data = new FormData();
    data.append("file", file);
    data.append("csrf", token());
    return fetch("/runs/new/attach", {method: "POST", body: data,
                  headers: {"Accept": "application/json"}})
      .then(function (response) {
        return response.json().then(function (body) { return {ok: response.ok, body: body}; });
      })
      .then(function (result) {
        if (!result.ok || !result.body || !result.body.key) {
          var why = (result.body && result.body.reason) ? result.body.reason
                                                        : "the console did not say why";
          throw new Error(file.name + ": " + why);
        }
        return result.body;
      });
  }
  // One file at a time, in order, and nothing is kept when one of them fails: a half-attached
  // set is worse than a clear refusal, because the person cannot see which ones made it.
  picker.addEventListener("change", function () {
    var files = Array.prototype.slice.call(picker.files || []);
    if (!files.length) { held.value = ""; return; }
    say("Attaching " + files.length + (files.length === 1 ? " file..." : " files..."));
    var refs = [];
    files.reduce(function (chain, file) {
      return chain.then(function () { return one(file); }).then(function (body) {
        refs.push({key: body.key, name: body.name, size: body.size,
                   content_type: body.content_type});
      });
    }, Promise.resolve()).then(function () {
      held.value = JSON.stringify(refs);
      say("Attached " + refs.length + (refs.length === 1 ? " file: " : " files: ")
          + refs.map(function (ref) { return ref.name; }).join(", ")
          + ". They go into the run's inputs before your first message.");
    }).catch(function (error) {
      held.value = "";
      picker.value = "";
      say("Nothing was attached. " + error.message);
    });
  });
})();
"""


class _Handler(BaseHTTPRequestHandler):
    console: Console

    def do_POST(self):  # noqa: N802
        """The one write the console accepts: asking for a run (#243).

        Two things make this safe enough to exist. The form carries a token only this server
        issued, and the origin is checked against the Host header: a page on another origin can
        neither read the token nor pass the check. A refusal is a page that says why.
        """
        route = unquote(urlparse(self.path).path).rstrip("/") or "/"
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if route.startswith("/chat/") and route.endswith("/attach"):
            # A shared file (#372). Its own branch, before the message route, because the body is
            # a file and not a form: it is read as bytes and its size limit is the store's, not
            # the 64 KB a form gets.
            self._post_attachment(route, length, self.headers.get("Content-Type") or "")
            return
        if route == "/runs/new/attach":
            # A file attached to a request that has not started yet (#415). Its own branch, for
            # the same reason a conversation's upload has one: the body is a file, not a form.
            self._post_start_attachment(length, self.headers.get("Content-Type") or "")
            return
        if length > 64_000:
            self._send(413, "text/html", "<p>that form is too large</p>")
            return
        body = self.rfile.read(length).decode("utf-8", "replace") if length else ""
        form = urllib.parse.parse_qs(body, keep_blank_values=True)

        def one(name: str) -> str:
            return (form.get(name) or [""])[0]

        if route.startswith("/chat/") and len(route) > len("/chat/"):
            run_id = route.split("/", 2)[2]
            accepted, detail = self.console.submit_message(
                run_id=run_id,
                text=one("text"),
                token=one("csrf"),
                origin=self.headers.get("Origin", ""),
                host=self.headers.get("Host", ""),
            )
            if accepted:
                self.send_response(303)
                self.send_header("Location", f"/chat/{_header_safe(urllib.parse.quote(run_id))}")
                self.send_header("Content-Length", "0")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return
            if self._wants_json():
                # The page asks for the reason as data. It used to search the HTML for a phrase,
                # and found that phrase in its own script, so every refusal read the same (#386).
                self._send(400, "application/json",
                           json.dumps({"accepted": False, "reason": detail}))
                return
            page = self.console.page_chat(run_id)
            rendered = self.console._shell(page) if page is not None else "<p>unknown run</p>"
            reason = (
                '<p class="pill warn">The message was not sent.</p>'
                f'<p class="muted">{html.escape(detail)}</p>'
            )
            self._send(400, "text/html", rendered.replace("<main>", f"<main>{reason}", 1))
            return
        if route == "/runs/new":
            try:
                held = json.loads(one("attachments") or "[]")
            except ValueError:
                held = []
            accepted, detail = self.console.submit_task(
                task=one("task"),
                attachments=held,
                token=one("csrf"),
                origin=self.headers.get("Origin", ""),
                host=self.headers.get("Host", ""),
            )
            if accepted:
                self.send_response(303)
                self.send_header("Location", f"/start/{urllib.parse.quote(detail)}")
                self.send_header("Content-Length", "0")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return
            page = self.console.render("/")
            reason = (
                '<p class="pill warn">The run was not started.</p>'
                f'<p class="muted">{html.escape(detail)}</p>'
            )
            self._send(400, "text/html", page[1].replace("<main>", f"<main>{reason}", 1))
            return
        self._send(404, "text/html", "<p>no such action</p>")

    def _wants_json(self) -> bool:
        """Whether the caller can read a reason as data, rather than as a page."""
        return "application/json" in (self.headers.get("Accept") or "")

    def _drain(self, length: int) -> None:
        """Read and discard a body too large to keep, so the browser can read the answer."""
        remaining = length
        while remaining > 0:
            chunk = self.rfile.read(min(65536, remaining))
            if not chunk:
                break
            remaining -= len(chunk)

    def _post_start_attachment(self, length: int, content_type: str) -> None:
        """Keep a file attached to a request that has not started, and answer with its key (#415).

        The page attaches the file first and sends the words afterwards, so the answer is data:
        the key goes into the form's hidden field. A refusal says which one it was, rather than
        letting the page guess from a page body (#386).
        """
        from .attachments import MAX_BYTES
        from .uploads import MultipartError, one_file, parse_multipart, text_field

        def answer(status: int, payload: dict) -> None:
            self._send(status, "application/json", json.dumps(payload))

        if length <= 0:
            answer(400, {"ok": False, "reason": "that upload carried nothing"})
            return
        if length > MAX_BYTES + 64_000:
            self._drain(length)
            answer(
                413,
                {"ok": False,
                 "reason": f"that file is larger than the {MAX_BYTES // (1024 * 1024)} MB a "
                           "message takes"},
            )
            return
        body = self.rfile.read(length)
        try:
            parts = parse_multipart(body, content_type)
        except MultipartError as exc:
            answer(400, {"ok": False, "reason": str(exc)})
            return
        part = one_file(parts)
        if part is None:
            answer(400, {"ok": False, "reason": "that upload carried no file"})
            return
        accepted, detail = self.console.stash_attachment(
            filename=part.filename,
            content_type=part.content_type,
            data=part.data,
            token=text_field(parts, "csrf"),
            origin=self.headers.get("Origin", ""),
            host=self.headers.get("Host", ""),
        )
        if not accepted:
            answer(400, {"ok": False, "reason": detail})
            return
        answer(200, {"ok": True, **detail})

    def _post_attachment(self, route: str, length: int, content_type: str) -> None:
        """Store a file a person shared, then put them back in the conversation (#372)."""
        from .attachments import MAX_BYTES
        from .uploads import MultipartError, one_file, parse_multipart, text_field

        run_id = route[len("/chat/"):-len("/attach")]
        if length <= 0:
            self._send(400, "text/html", "<p>that upload carried nothing</p>")
            return
        if length > MAX_BYTES + 64_000:
            # Drain what the browser is still sending before answering: closing the socket on a
            # body this size makes the browser report a network failure, and the person never
            # reads the sentence that says why. The bytes are discarded, not kept.
            self._drain(length)
            self._send(
                413, "text/html",
                f"<p>that file is larger than the {MAX_BYTES // (1024 * 1024)} MB a conversation "
                "takes.</p>",
            )
            return
        body = self.rfile.read(length)
        try:
            parts = parse_multipart(body, content_type)
        except MultipartError as exc:
            self._send(400, "text/html", f"<p>{html.escape(str(exc))}</p>")
            return
        part = one_file(parts)
        if part is None:
            self._send(400, "text/html", "<p>that upload carried no file</p>")
            return
        accepted, detail = self.console.attach(
            run_id=run_id,
            filename=part.filename,
            content_type=part.content_type,
            data=part.data,
            token=text_field(parts, "csrf"),
            origin=self.headers.get("Origin", ""),
            host=self.headers.get("Host", ""),
        )
        if accepted:
            self.send_response(303)
            self.send_header("Location", f"/chat/{urllib.parse.quote(run_id)}")
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return
        page = self.console.page_chat(run_id)
        rendered = self.console._shell(page) if page is not None else "<p>unknown run</p>"
        reason = (
            '<p class="pill warn">The file was not kept.</p>'
            f'<p class="muted">{html.escape(detail)}</p>'
        )
        self._send(400, "text/html", rendered.replace("<main>", f"<main>{reason}", 1))

    def _send(self, status: int, content_type: str, body: str) -> None:
        payload = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", f"{content_type}; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):  # noqa: N802
        route = unquote(urlparse(self.path).path).rstrip("/") or "/"
        if route.startswith("/chat/") and "/attachment/" in route:
            run_id, _, tail = route[len("/chat/"):].partition("/attachment/")
            found = self.console.attachment(run_id, tail)
            if found is None:
                self._send(404, "text/html", "<p>no such file in this conversation</p>")
                return
            content_type, payload = found
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header(
                "Content-Disposition", f'inline; filename="{_header_safe(tail)}"'
            )
            self.send_header("Cache-Control", "private, max-age=60")
            self.end_headers()
            self.wfile.write(payload)
            return
        # A task that has become a run has a conversation, and that is where the person asked to
        # be: the waiting page answers with a redirect the moment the supervisor records the run
        # id (#346). Nothing else redirects here.
        target = self.console.redirect_for(route)
        if target:
            self.send_response(303)
            self.send_header("Location", target)
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return
        status, body = self.console.render(self.path)
        payload = body.encode("utf-8")
        self.send_response(status)
        content_type = "application/json" if self.path.startswith("/api/") else "text/html"
        self.send_header("Content-Type", f"{content_type}; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        if status in {301, 302, 307, 308} and route in REDIRECTS:
            query = urlparse(self.path).query
            self.send_header("Location", REDIRECTS[route] + (f"?{query}" if query else ""))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):  # keep the terminal readable
        pass


def serve(workspace: Path, host: str = "127.0.0.1", port: int = 8080) -> ThreadingHTTPServer:
    import os as _os

    schedule_dir = _os.environ.get("ORCH_SCHEDULE_DIR", "").strip()
    fired_dir = _os.environ.get("ORCH_SCHEDULE_FIRED_DIR", "").strip()
    mcp_dir = _os.environ.get("ORCH_MCP_DIR", "").strip()
    mcp_index = _os.environ.get("ORCH_MCP_INDEX", "").strip()
    queue_dir = _os.environ.get("ORCH_QUEUE_DIR", "").strip()
    console = Console(
        workspace,
        schedule_dir=Path(schedule_dir) if schedule_dir else None,
        fired_dir=Path(fired_dir) if fired_dir else None,
        mcp_dir=Path(mcp_dir) if mcp_dir else None,
        mcp_index=Path(mcp_index) if mcp_index else None,
        queue_dir=Path(queue_dir) if queue_dir else None,
    )
    # No catalogue yet is not a reason to refuse to start: the console opens what exists, shows
    # a page that says so, and picks the catalogue up when the first run writes it (#245).
    handler = type("ConsoleHandler", (_Handler,), {"console": console})
    return ThreadingHTTPServer((host, port), handler)


def catalog_stats(workspace: Path) -> dict[str, Any]:
    """Used by the CLI to print a summary without rendering HTML."""
    path = catalog_path(Path(workspace))
    if not path.is_file():
        return {"error": "no catalog yet"}
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        counts = {
            table: connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]  # noqa: S608
            for table in ("exchanges", "sessions", "agents", "skills")
        }
    finally:
        connection.close()
    catalog = open_catalog(Path(workspace), readonly=True)
    try:
        chain = catalog.verify()
    finally:
        catalog.close()
    return {"counts": counts, "chain": chain.as_dict()}
