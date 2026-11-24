#!/usr/bin/env python3
"""Minimal client for the OpenCode HTTP server (``opencode serve``).

Replaces the old ``opencode run`` trigger commands: instead of spawning a
CLI per message, the watcher talks to a long-lived ``opencode serve``
instance — ``OPENCODE_SERVER_URL`` (default ``http://127.0.0.1:4096``),
Basic auth as user ``opencode`` with ``OPENCODE_SERVER_PASSWORD`` (the
password ``opencode serve`` prints when the env var is not set).

Flow per action (verified against opencode v2.1.4):

  1. ``POST /api/session``            create a fresh session (title, model
     ``{providerID, id[, variant]}`` — the variant is the room's ``/effort``,
     agent, location ``{directory}``);
  2. ``PUT /api/experimental/session/<id>/instructions/entries/<key>``
     attach the system prompt (a durable instruction entry);
  3. ``POST /api/session/<id>/prompt``  admit the user text (async);
  4. poll ``GET /api/session/<id>/message`` (newest first) until an ``idle``
     message appears — its ``outcome`` is succeeded/failed/interrupted; the
     answer is the text of the newest assistant message; permission asks
     are auto-approved in between (``GET/POST /api/session/<id>/permission``)
     so a headless session can never block on an invisible prompt.  While
     the turn runs, an ``on_text`` callback already receives every *output*
     segment the model finishes — the text parts of *completed* step
     messages (a tool call ends a step; parts stay empty until their
     message completes), never reasoning or tool parts — so a voice call
     can speak those instead of making the caller wait for the final
     answer;
  5. ``POST /api/session/<id>/interrupt`` stops a running turn (the room's
     bare ``stop``), ``DELETE /api/session/<id>`` cleans up.

Sessions are not disposable by default: a *succeeded* run's session stays
open as the room's live conversation — ``continue_session`` admits the next
prompt to it (the watcher does this automatically while the room's session
window is open, see ``SESSION_WINDOW_SECONDS`` in ``triggers.py``) and waits
for the answer exactly like ``run``.  Otherwise the old rules hold: a
*failed* run keeps its session for inspection in the OpenCode TUI,
``keep_session`` keeps sessions always.  The webhooker's watcher manages
session lifetimes (delete after timeout/interrupt, close via ``/new``,
``/end`` or window expiry), so it always calls with ``keep_session=True``
and deletes according to the outcome.
"""

from __future__ import annotations

import os
import sys
import time
from dataclasses import dataclass, field

import requests

#: key of the instruction entry that carries the action's system prompt
INSTRUCTION_KEY = "matrixwebhooker"

#: how long one HTTP request to the server may block (the prompt itself is
#: admitted asynchronously, so nothing here needs long timeouts)
REQUEST_TIMEOUT = 30.0

#: pause between polls of the session's message list
POLL_SECONDS = 1.5


class OpenCodeError(RuntimeError):
    """The OpenCode server answered with an error / was unreachable."""


@dataclass
class ActionResult:
    """Outcome of one action run.

    ``outcome``: ``succeeded`` | ``failed`` | ``interrupted`` | ``timeout``
    | ``error`` (client/server problem). ``text`` is the newest assistant
    message (empty unless succeeded), ``error`` the server's error note.
    ``texts`` is that message's text parts individually — a streaming
    caller (a voice call) that already spoke the leading segments can
    speak just the rest.
    """
    text: str = ""
    outcome: str = "error"
    error: str = ""
    session_id: str = ""
    texts: list[str] = field(default_factory=list)


def server_path(directory: str) -> str:
    """Absolute location for the OpenCode server.

    The server may run on another OS than the webhooker (e.g. webhooker in a
    Linux container, ``opencode serve`` on the Windows host): a Windows path
    (``C:\\...``, ``C:/...``, ``\\\\server\\share``) is already absolute there
    and must not go through the local ``os.path.abspath``, which would turn it
    into ``/app/C:\\...``.
    """
    if (len(directory) > 2 and directory[1] == ":" and directory[0].isalpha()
            and directory[2] in "\\/") or directory.startswith("\\\\"):
        return directory
    return os.path.abspath(directory)


def split_model(spec: str) -> tuple[str, str]:
    """``ollama/bonsai-2:2b`` -> ``('ollama', 'bonsai-2:2b')`` (like ``-m``)."""
    provider, _, model = spec.partition("/")
    if not provider or not model:
        raise ValueError(f"model must be 'providerID/modelID', got {spec!r}")
    return provider, model


def _idle_key(m: dict):
    """Stable identity of an idle event (falls back to its timestamp —
    see the turn-matching in ``_await_turn``)."""
    return m.get("id") or m.get("messageID") or ("t", m.get("time_created"))


class OpenCodeClient:
    """Talks to one ``opencode serve`` instance (thread-safe: requests.Session)."""

    def __init__(self, base_url: str, password: str):
        self.base = base_url.rstrip("/")
        self.http = requests.Session()
        self.http.auth = ("opencode", password)

    def _req(self, method: str, path: str, body: dict | None = None,
             params: dict | None = None) -> dict:
        try:
            resp = self.http.request(method, self.base + path, json=body,
                                     params=params, timeout=REQUEST_TIMEOUT)
        except requests.RequestException as exc:
            raise OpenCodeError(f"{self.base}{path}: {exc}") from exc
        if resp.status_code >= 400:
            try:
                payload = resp.json()
                detail = payload.get("message") or payload.get("error") or payload
            except ValueError:
                detail = resp.text[:300]
            raise OpenCodeError(f"HTTP {resp.status_code} {method} {path}: {detail}")
        if not resp.content:
            return {}
        try:
            return resp.json()
        except ValueError:
            return {}

    # -- single steps -----------------------------------------------------------

    def default_model(self, directory: str = "") -> tuple[str, str]:
        """The server's default model for a location -> ``(providerID, id)``."""
        params = ({"location[directory]": server_path(directory)}
                  if directory else None)
        data = self._req("GET", "/api/model/default", params=params).get("data") or {}
        provider = data.get("providerID")
        mid = data.get("modelID") or data.get("id")
        if not provider or not mid:
            raise OpenCodeError(f"default model lookup returned no model: {data}")
        return str(provider), str(mid)

    def create_session(self, title: str, model: str = "", agent: str = "",
                       directory: str = "", variant: str = "") -> str:
        body: dict = {"title": title}
        provider = mid = ""
        if model:
            provider, mid = split_model(model)
        elif variant:
            # a variant needs an explicit model ref: pin the server default
            provider, mid = self.default_model(directory)
        if provider:
            ref: dict = {"providerID": provider, "id": mid}
            if variant:
                ref["variant"] = variant
            body["model"] = ref
        if agent:
            body["agent"] = agent
        if directory:
            # the API insists on an absolute location
            body["location"] = {"directory": server_path(directory)}
        data = self._req("POST", "/api/session", body).get("data") or {}
        sid = data.get("id")
        if not sid:
            raise OpenCodeError(f"session create returned no id: {data}")
        return sid

    def set_system_prompt(self, session_id: str, text: str) -> None:
        self._req("PUT", f"/api/experimental/session/{session_id}"
                        f"/instructions/entries/{INSTRUCTION_KEY}",
                  {"value": {"text": text}})

    def send_prompt(self, session_id: str, text: str) -> None:
        self._req("POST", f"/api/session/{session_id}/prompt", {"text": text})

    def steer(self, session_id: str, text: str) -> None:
        """Interject into a running turn (inbox ``steer`` delivery).

        Raises ``OpenCodeError`` if the session is gone / not running —
        unlike ``interrupt`` this caller needs to know whether it landed.
        """
        self._req("POST", f"/api/session/{session_id}/prompt",
                  {"text": text, "delivery": "steer"})

    def approve_permissions(self, session_id: str, seen: set,
                            log) -> None:
        """Auto-approve pending permission asks (headless: nobody to ask).

        A rule that resolves to ``ask`` blocks the session until a client
        replies — with no client attached that turn just hangs until the
        run times out, so every request is approved with ``once``.
        ``seen`` tracks already-answered request ids; the global config
        blanket-allow normally means this list stays empty anyway.
        """
        try:
            reqs = self._req("GET",
                             f"/api/session/{session_id}/permission").get("data") or []
        except OpenCodeError:            # session already gone
            return
        for req in reqs:
            rid = req.get("id")
            if not rid or rid in seen:
                continue
            seen.add(rid)
            what = f"{req.get('action')} {' '.join(req.get('resources') or [])}"
            log(f"[opencode] auto-approving permission {rid}: {what[:200]}")
            try:
                self._req("POST",
                          f"/api/session/{session_id}/permission/{rid}/reply",
                          {"decision": "once"})
            except OpenCodeError as exc:  # already answered / session gone
                log(f"[opencode] permission reply failed: {exc}")

    def interrupt(self, session_id: str) -> None:
        """Best-effort: a session that already finished answers 404/no-op."""
        try:
            self._req("POST", f"/api/session/{session_id}/interrupt")
        except OpenCodeError:
            pass

    def delete_session(self, session_id: str) -> None:
        try:
            self._req("DELETE", f"/api/session/{session_id}")
        except OpenCodeError:
            pass

    def turn_baseline(self, session_id: str) -> tuple[str, frozenset]:
        """``(newest assistant id, existing idle ids)`` — what the history
        holds *before* a new prompt goes in: the newest assistant message is
        an earlier turn's answer (interim reporting must never re-read it)
        and the idle events are the earlier turns' endings (this turn's
        wait must not accept one as its own, see ``_await_turn``)."""
        messages = self._req(
            "GET", f"/api/session/{session_id}/message").get("data") or []
        baseline = next((str(m.get("id") or "") for m in messages
                         if m.get("type") == "assistant"), "")
        return baseline, frozenset(_idle_key(m) for m in messages
                                   if m.get("type") == "idle")

    def session_activity(self, session_id: str) -> str:
        """One-shot snapshot of what a running session is doing (``/status``).

        Reads the message list once and classifies the newest assistant
        turn: ``thinking`` (no output yet / last step was a finished tool
        call), ``running tool <name> — awaiting its result`` (an unfinished
        tool part), ``writing the answer`` (streaming text) or ``idle``.
        Unreachable sessions answer ``unknown`` — this must never raise.
        """
        try:
            messages = self._req(
                "GET", f"/api/session/{session_id}/message").get("data") or []
        except OpenCodeError:
            return "unknown"
        for m in messages:                       # newest first: whichever
            if m.get("type") == "idle":          # of the two comes first,
                return "idle"                    # decides busy or not —
            if m.get("type") == "assistant":     # a continued turn keeps
                break                            # the older idles in history
        assistant = next((m for m in messages
                          if m.get("type") == "assistant"), None)
        parts = [p for p in ((assistant or {}).get("content") or [])
                 if isinstance(p, dict)]
        if not parts:
            return "thinking"
        last = parts[-1]
        ptype = str(last.get("type") or "").casefold()
        if "tool" in ptype:
            done = ("result" in ptype
                    or last.get("result") is not None
                    or last.get("output") is not None
                    or str(last.get("status") or "").casefold()
                    in ("completed", "complete", "done", "success", "error"))
            if done:
                return "thinking"
            name = str(last.get("toolName") or last.get("name")
                       or last.get("tool") or "").strip()
            if len(name) > 30:
                name = name[:30] + "…"
            return f"running tool {name} — awaiting its result" if name \
                else "awaiting a tool result"
        if ptype == "text" and str(last.get("text") or "").strip():
            return "writing the answer"
        return "thinking"

    # -- the orchestrated run -----------------------------------------------------

    def run(self, *, title: str, prompt: str, system: str = "", model: str = "",
            agent: str = "", directory: str = "", variant: str = "",
            timeout: float = 300.0, cancel=None, keep_session: bool = False,
            on_session=None, on_text=None, log=None) -> ActionResult:
        """Create a fresh session, prompt it, wait for the answer.

        ``variant`` is the model's reasoning-effort variant (the room's
        ``/effort``); empty = the model's default. ``cancel`` is polled
        between requests — when it turns True the run is interrupted (the
        room's ``stop``). ``on_session`` receives the session id as soon as
        it exists, so a stop can interrupt it even before the first poll
        and a ``/btw`` can steer it while it runs. ``on_text`` receives
        every output segment the model finishes *while the turn is still
        running* (see ``_report_interim``) — the voice call speaks those
        instead of only the final answer.
        """
        log = log or (lambda m: print(m, file=sys.stderr, flush=True))
        result = ActionResult()
        try:
            result.session_id = self.create_session(title, model, agent,
                                                    directory, variant)
            if on_session:
                on_session(result.session_id)
            if system:
                self.set_system_prompt(result.session_id, system)
            self.send_prompt(result.session_id, prompt)
        except OpenCodeError as exc:
            result.outcome = "error"
            result.error = str(exc)
            return result
        except ValueError as exc:            # bad model spec etc.
            result.outcome = "error"
            result.error = str(exc)
            return result
        return self._await_turn(result, timeout, cancel, keep_session, log,
                                on_text=on_text)

    def continue_session(self, session_id: str, *, prompt: str,
                         timeout: float = 300.0, cancel=None,
                         keep_session: bool = False, on_text=None,
                         log=None) -> ActionResult:
        """Send another prompt to an *existing* session (the room's live
        conversation) and wait for the answer exactly like ``run``.

        No session is created and no system prompt attached — only the
        prompt is admitted to the kept session.  An unreachable / already
        deleted session answers as ``outcome="error"``.  Session lifetime
        follows the same rules as ``run`` (see ``_await_turn``).
        """
        log = log or (lambda m: print(m, file=sys.stderr, flush=True))
        result = ActionResult(session_id=session_id)
        try:
            # both baselines in one read: the newest assistant message is an
            # earlier turn's *answer* (interim reporting must never re-read
            # it) and the existing idle events are earlier turns' *endings*
            # (this turn's wait must not accept one as its own, _await_turn)
            baseline, prior_idle = self.turn_baseline(session_id)
            self.send_prompt(session_id, prompt)
        except OpenCodeError as exc:
            result.outcome = "error"
            result.error = str(exc)
            return result
        return self._await_turn(result, timeout, cancel, keep_session, log,
                                prior_idle, on_text=on_text,
                                baseline_id=baseline)

    @staticmethod
    def _report_interim(messages, on_text, reported: set, baseline_id: str,
                        log) -> None:
        """Hand the running turn's *finished* output segments to ``on_text``.

        Reality of the message list (probed against a live server): a turn
        spans several assistant messages — one per step, the ones ending in
        a tool call carry ``finish="tool-calls"`` — and a streaming
        message's parts stay EMPTY until the message itself completes; the
        narration only becomes readable the moment its step ends, while
        the next step (or the tool) is still running.  So: walk every
        assistant message newer than ``baseline_id`` (the kept session's
        previous answer), take the text parts of *completed* messages
        (reasoning and tool parts are never reported), and skip the last
        text part of the newest one — that is the answer the turn ends
        with, and it arrives whole with the idle as ``result.text``.
        ``reported`` already-delivered (message id, part index) pairs.
        """
        first = True
        for m in messages:                       # newest first
            if m.get("type") != "assistant":
                continue
            mid = str(m.get("id") or "")
            if mid == baseline_id:
                break                            # everything older: past turns
            parts = [p for p in m.get("content") or [] if isinstance(p, dict)]
            is_first, first = first, False
            finish = str(m.get("finish") or "")
            if not finish:
                continue                         # streaming: parts hold no text yet
            texts = [(i, p) for i, p in enumerate(parts)
                     if str(p.get("type") or "").casefold() == "text"]
            if is_first and texts and finish != "tool-calls":
                # the newest message may be ending the turn right here —
                # its last text part is the answer, arriving with the idle
                # whole as ``result.text`` (finish="tool-calls" proves more
                # steps follow, so there every text part is narration)
                texts = texts[:-1]
            for i, part in texts:
                if (mid, i) in reported:
                    continue
                reported.add((mid, i))
                text = str(part.get("text") or "").strip()
                if not text:
                    continue
                try:
                    on_text(text)
                except Exception as exc:  # noqa: BLE001 - a bad callback must not kill the run
                    log(f"[opencode] on_text failed: {exc!r}")

    def _await_turn(self, result: ActionResult, timeout: float, cancel,
                    keep_session: bool, log, prior_idle=frozenset(),
                    on_text=None, baseline_id: str = "") -> ActionResult:
        """Poll ``result``'s session until the turn ends; fills in the
        result's ``outcome``/``text``/``error``.  With ``on_text`` set,
        every output segment the model finishes before the turn ends is
        reported there (``baseline_id`` = the kept session's previous
        answer, see ``_report_interim``).

        Only an idle whose id is not in ``prior_idle`` (the idle events
        that were already in the history when this prompt went in) ends
        the wait — the history keeps *every* turn's idle, so a
        continuation that accepts any idle reads the previous turn's
        ending on its very first poll: the room then gets the last
        answer posted again, or a 🤔 "produced no text" while the model
        has barely started. A fresh session passes no prior idles: it
        cannot have one yet.

        Afterwards the session is deleted unless it *failed* (kept for
        inspection in the TUI) or ``keep_session`` was set — the caller
        takes over lifetime management then (see the module docstring).
        """
        try:
            seen_perms: set = set()
            reported: set = set()
            deadline = time.monotonic() + timeout
            while True:
                if cancel is not None and cancel():
                    self.interrupt(result.session_id)
                    result.outcome = "interrupted"
                    return result
                if time.monotonic() > deadline:
                    log(f"[opencode] no answer after {timeout:.0f}s: interrupting "
                        f"{result.session_id}")
                    self.interrupt(result.session_id)
                    result.outcome = "timeout"
                    return result
                time.sleep(POLL_SECONDS)
                self.approve_permissions(result.session_id, seen_perms, log)
                messages = self._req(
                    "GET", f"/api/session/{result.session_id}/message").get("data") or []
                idle = next((m for m in messages
                             if m.get("type") == "idle"
                             and _idle_key(m) not in prior_idle), None)
                if idle is None:
                    if on_text is not None:
                        self._report_interim(messages, on_text, reported,
                                             baseline_id, log)
                    continue
                result.outcome = idle.get("outcome") or "failed"
                error = idle.get("error")
                if isinstance(error, dict):
                    result.error = str(error.get("message") or error)
                elif error:
                    result.error = str(error)
                if result.outcome == "failed" and not result.error:
                    # a turn that dies mid-request (e.g. model not found)
                    # sometimes reports the error only on its assistant
                    # message — the idle note comes bare, so dig it out here
                    # instead of answering the room with "unknown error".
                    for m in messages:
                        err = m.get("error")
                        if isinstance(err, dict):
                            result.error = str(err.get("message") or err)
                        elif err:
                            result.error = str(err)
                        if result.error:
                            break
                if result.outcome == "succeeded":
                    # messages come newest first: the first assistant message
                    # is the final answer of this turn
                    for m in messages:
                        if m.get("type") != "assistant":
                            continue
                        parts = [c.get("text", "") for c in m.get("content") or []
                                 if c.get("type") == "text"]
                        result.texts = [p.strip() for p in parts if p and p.strip()]
                        result.text = "\n".join(p for p in parts if p).strip()
                        break
                return result
        except OpenCodeError as exc:
            result.outcome = "error"
            result.error = str(exc)
            return result
        finally:
            if result.session_id and not keep_session and result.outcome != "failed":
                self.delete_session(result.session_id)


def _log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


if __name__ == "__main__":  # tiny manual smoke test: python3 opencode_api.py "text"
    import os
    client = OpenCodeClient(os.environ.get("OPENCODE_SERVER_URL", "http://127.0.0.1:4096"),
                            os.environ.get("OPENCODE_SERVER_PASSWORD", ""))
    text = sys.argv[1] if len(sys.argv) > 1 else "Antworte genau mit einem Wort: PONG"
    r = client.run(title="opencode_api smoke test", prompt=text,
                   directory=os.getcwd(), timeout=120, log=_log)
    print(f"outcome={r.outcome} session={r.session_id}")
    if r.error:
        print(f"error: {r.error}")
    print(r.text)
