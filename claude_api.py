#!/usr/bin/env python3
"""Claude Code CLI backend for trigger / call actions.

An action whose ``model`` starts with ``claude/`` runs through the Claude Code
CLI in print mode instead of an OpenCode server::

    "action": {"model": "claude/sonnet", "system": "...", "prompt": "..."}

``claude/<model>`` passes ``<model>`` to ``claude --model`` (an alias such as
``sonnet`` / ``opus`` / ``fable`` or a full model name); ``claude/default``
uses the CLI's default model.

Per run: ``claude -p --output-format json`` with the prompt on stdin,
``--session-id`` for a fresh session or ``--resume`` to continue the room's
live session, ``--append-system-prompt`` for the action's system prompt and
``--effort`` for the room's ``/effort`` variant.  The final ``result`` of the
JSON answer is the reply.

Environment (all optional except the credentials):

- ``CLAUDE_CODE_OAUTH_TOKEN`` (from ``claude setup-token``) or
  ``ANTHROPIC_API_KEY`` — credentials, passed through to the CLI
- ``CLAUDE_BIN``      CLI executable (default ``claude``)
- ``CLAUDE_TOOLS``    built-in tools the bot may use, comma-separated
  (default ``WebSearch,WebFetch``; empty = no tools at all). Anything else is
  unavailable, and anything that would need a permission prompt is denied
  (``--permission-prompts none``) — nobody is there to answer it.
- ``CLAUDE_OWNERS``   comma-separated MXIDs whose messages may use every tool
  in ``CLAUDE_TOOLS`` without asking
- ``CLAUDE_CONSENT_TOOLS`` tools that need the PC user's consent when anybody
  else asks (default ``PowerShell,Bash,Edit,Write,NotebookEdit``): such calls
  go to the consent dialog (``consent_mcp.py``, ``--permission-prompt-tool``)
  — "once" or "this sender for the next 10 minutes"
- ``CLAUDE_CONSENT_DIALOG`` ``1``/``0``: dialog available (default: Windows
  only); without it those calls are denied
- ``CONSENT_TIMEOUT`` seconds the dialog waits before it counts as denied
  (default 300)
- ``CONSENT_TITLE``   window title of the dialog, ``{bot}`` = the asking bot's
  name (default ``"{bot}: approve command"``)
- ``CLAUDE_HOME``     HOME for the CLI (config + session transcripts;
  default: unchanged on Windows, ``$MATRIX_STATE_DIR/claude-home`` elsewhere)
- ``CLAUDE_WORKDIR``  working directory of the sessions (default
  ``$MATRIX_STATE_DIR/claude-workspace``). An action's ``directory`` is used
  instead when it exists here and is not the app directory (which holds
  ``bots.json``).

The client mirrors ``OpenCodeClient``'s interface (``run``,
``continue_session``, ``interrupt``, ``steer``, ``delete_session``,
``session_activity``) so the watcher can use either; ``BackendRouter`` picks
the backend per action (model prefix) and per session id (``claude-`` prefix).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

from opencode_api import ActionResult, OpenCodeError

#: prefix of the session ids this backend hands out (``claude-<uuid>``)
SESSION_PREFIX = "claude-"

#: model prefix that routes an action to this backend
MODEL_PREFIX = "claude/"

#: ``/effort`` variants the CLI understands as ``--effort``
EFFORTS = {"low", "medium", "high", "xhigh", "max"}

POLL_SECONDS = 0.5

APP_DIR = Path(__file__).resolve().parent


def _kill_tree(proc: subprocess.Popen) -> None:
    """Stop a CLI run including its children (MCP servers, an open consent
    dialog): on Windows ``kill`` would only end ``claude.exe`` itself."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                       capture_output=True, check=False)
    if proc.poll() is None:
        proc.kill()


def is_claude_model(model: str) -> bool:
    return (model or "").strip().casefold().startswith(MODEL_PREFIX)


def is_claude_session(session_id: str) -> bool:
    return (session_id or "").startswith(SESSION_PREFIX)


class ClaudeCliClient:
    """Runs actions through ``claude -p`` (thread-safe)."""

    def __init__(self, bot_name: str = "") -> None:
        #: the bot this client runs for (shown in the consent dialog)
        self.bot_name = bot_name
        state = Path(os.environ.get("MATRIX_STATE_DIR", str(APP_DIR)))
        self.bin = os.environ.get("CLAUDE_BIN", "claude").strip() or "claude"
        self.tools = os.environ.get("CLAUDE_TOOLS", "WebSearch,WebFetch").strip()
        # On Windows the CLI runs as the logged-in user with that user's (and
        # the managed) settings and hooks — leave HOME alone unless asked to.
        # In a container HOME is not writable, so default to the state dir.
        home = os.environ.get("CLAUDE_HOME", "").strip()
        self.home: Path | None = (Path(home) if home
                                  else None if os.name == "nt"
                                  else state / "claude-home")
        self.workdir = Path(os.environ.get("CLAUDE_WORKDIR", "").strip()
                            or state / "claude-workspace")
        self.state = state
        # who may use every tool without asking (comma-separated MXIDs)
        self.owners = {o.strip() for o in
                       os.environ.get("CLAUDE_OWNERS", "").split(",") if o.strip()}
        # tools that need the PC user's consent when anybody else asks
        self.consent_tools = [t.strip() for t in os.environ.get(
            "CLAUDE_CONSENT_TOOLS", "PowerShell,Bash,Edit,Write,NotebookEdit").split(",")
            if t.strip()]
        # consent dialog available? (needs a desktop: default on Windows only)
        self.consent_dialog = os.environ.get(
            "CLAUDE_CONSENT_DIALOG", "1" if os.name == "nt" else "0").strip() == "1"
        self.consent_timeout = os.environ.get("CONSENT_TIMEOUT", "300").strip() or "300"
        self.consent_title = os.environ.get("CONSENT_TITLE", "").strip()
        self._lock = threading.Lock()
        self._running: dict[str, subprocess.Popen] = {}
        self._cwd: dict[str, str] = {}        # session id -> its working dir
        self._meta: dict[str, tuple[str, str, str]] = {}  # sid -> (model, variant, room)

    # -- helpers ------------------------------------------------------------------

    def _env(self) -> dict:
        env = dict(os.environ)
        if self.home is not None:
            self.home.mkdir(parents=True, exist_ok=True)
            env["HOME"] = str(self.home)
        env.setdefault("DISABLE_AUTOUPDATER", "1")
        # never let the bot's runs inherit the webhooker's own secrets
        for key in ("OPENCODE_SERVER_PASSWORD",):
            env.pop(key, None)
        return env

    def _cwd_for(self, session_id: str, directory: str = "") -> str:
        with self._lock:
            known = self._cwd.get(session_id)
        if known:
            return known
        cwd = self.workdir
        if directory:
            cand = Path(directory)
            try:
                if cand.is_dir() and cand.resolve() != APP_DIR:
                    cwd = cand
            except OSError:
                pass
        cwd.mkdir(parents=True, exist_ok=True)
        with self._lock:
            self._cwd[session_id] = str(cwd)
        return str(cwd)

    def _trusted(self, sender: str) -> bool:
        """Owner, or a sender the PC user approved for the next minutes."""
        if sender and sender in self.owners:
            return True
        from consent_mcp import has_grant   # noqa: PLC0415 - optional dependency
        return has_grant(sender, self.state / "consent_grants.json")

    def _permission_args(self, sender: str, room: str) -> list[str]:
        tools = [t.strip() for t in self.tools.split(",") if t.strip()]
        if self._trusted(sender):
            allowed, ask = tools, []
        else:
            allowed = [t for t in tools if t not in self.consent_tools]
            ask = [t for t in tools if t in self.consent_tools]
        # "manual": never inherit the user's own default mode (e.g. auto)
        args = ["--permission-mode", "manual", "--tools", ",".join(tools)]
        if allowed:
            args += ["--allowedTools", ",".join(allowed)]
        if ask and self.consent_dialog:
            consent_env = {"CONSENT_SENDER": sender, "CONSENT_ROOM": room,
                           "CONSENT_BOT": self.bot_name,
                           "CONSENT_TIMEOUT": self.consent_timeout,
                           "MATRIX_STATE_DIR": str(self.state),
                           "PYTHONUTF8": "1"}
            if self.consent_title:
                consent_env["CONSENT_TITLE"] = self.consent_title
            server = {"mcpServers": {"consent": {
                "command": sys.executable,
                "args": [str(APP_DIR / "consent_mcp.py")],
                "env": consent_env}}}
            args += ["--strict-mcp-config", "--mcp-config", json.dumps(server),
                     "--permission-prompts", "host",
                     "--permission-prompt-tool", "mcp__consent__approve"]
        else:
            # nobody to ask: anything that would prompt is denied
            args += ["--strict-mcp-config", "--permission-prompts", "none"]
        return args

    def _args(self, *, model: str, system: str, variant: str,
              session_uuid: str, resume: bool, sender: str = "",
              room: str = "") -> list[str]:
        args = [self.bin, "-p", "--output-format", "json",
                *self._permission_args(sender, room)]
        mid = (model or "")[len(MODEL_PREFIX):].strip() if is_claude_model(model) else ""
        if mid and mid.casefold() != "default":
            args += ["--model", mid]
        if variant and variant in EFFORTS:
            args += ["--effort", variant]
        if system:
            args += ["--append-system-prompt", system]
        args += (["--resume", session_uuid] if resume
                 else ["--session-id", session_uuid])
        return args

    # -- the interface the watcher uses -------------------------------------------

    def run(self, *, title: str, prompt: str, system: str = "", model: str = "",
            agent: str = "", directory: str = "", variant: str = "",
            timeout: float = 300.0, cancel=None, keep_session: bool = False,
            on_session=None, log=None, sender: str = "") -> ActionResult:
        log = log or (lambda m: print(m, file=sys.stderr, flush=True))
        sid = SESSION_PREFIX + str(uuid.uuid4())
        if on_session:
            on_session(sid)
        result = ActionResult(session_id=sid)
        room = title.split(" ", 2)[-1] if title.startswith("MatrixWebhooker ") else title
        with self._lock:
            self._meta[sid] = (model, variant, room)
        cwd = self._cwd_for(sid, directory)
        args = self._args(model=model, system=system, variant=variant,
                          session_uuid=sid[len(SESSION_PREFIX):], resume=False,
                          sender=sender, room=room)
        return self._execute(result, args, prompt, cwd, timeout, cancel,
                             keep_session, log)

    def continue_session(self, session_id: str, *, prompt: str,
                         timeout: float = 300.0, cancel=None,
                         keep_session: bool = False, log=None,
                         model: str = "", variant: str = "",
                         sender: str = "") -> ActionResult:
        log = log or (lambda m: print(m, file=sys.stderr, flush=True))
        result = ActionResult(session_id=session_id)
        with self._lock:
            known_model, known_variant, room = self._meta.get(
                session_id, ("", "", ""))
        model = model or known_model
        variant = variant or known_variant
        cwd = self._cwd_for(session_id)
        args = self._args(model=model, system="", variant=variant,
                          session_uuid=session_id[len(SESSION_PREFIX):],
                          resume=True, sender=sender, room=room)
        return self._execute(result, args, prompt, cwd, timeout, cancel,
                             keep_session, log)

    def interrupt(self, session_id: str) -> None:
        with self._lock:
            proc = self._running.get(session_id)
        if proc is not None and proc.poll() is None:
            _kill_tree(proc)

    def steer(self, session_id: str, text: str) -> None:
        raise OpenCodeError("/btw is not supported by the Claude CLI backend "
                            "(a print-mode run cannot take input mid-turn)")

    def delete_session(self, session_id: str) -> None:
        """Forget the session and remove its transcript (best effort)."""
        self.interrupt(session_id)
        with self._lock:
            self._cwd.pop(session_id, None)
            self._meta.pop(session_id, None)
        name = session_id[len(SESSION_PREFIX):] + ".jsonl"
        home = self.home or Path.home()
        try:
            for path in (home / ".claude" / "projects").glob(f"*/{name}"):
                path.unlink(missing_ok=True)
        except OSError:
            pass

    def session_activity(self, session_id: str) -> str:
        with self._lock:
            proc = self._running.get(session_id)
        if proc is None:
            return "idle"
        return "thinking" if proc.poll() is None else "idle"

    # -- one CLI run ----------------------------------------------------------------

    def _execute(self, result: ActionResult, args: list[str], prompt: str,
                 cwd: str, timeout: float, cancel, keep_session: bool,
                 log) -> ActionResult:
        sid = result.session_id
        try:
            proc = subprocess.Popen(args, cwd=cwd, env=self._env(),
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, text=True,
                                    encoding="utf-8", errors="replace",
                                    creationflags=getattr(subprocess,
                                                          "CREATE_NO_WINDOW", 0))
        except OSError as exc:
            result.outcome = "error"
            result.error = f"could not start {self.bin}: {exc}"
            return result
        with self._lock:
            self._running[sid] = proc
        out: dict = {}

        def _talk() -> None:
            out["stdout"], out["stderr"] = proc.communicate(prompt)

        talker = threading.Thread(target=_talk, daemon=True)
        talker.start()
        deadline = time.monotonic() + timeout
        try:
            while talker.is_alive():
                if cancel is not None and cancel():
                    _kill_tree(proc)
                    talker.join(5)
                    result.outcome = "interrupted"
                    return result
                if time.monotonic() > deadline:
                    log(f"[claude] no answer after {timeout:.0f}s: stopping {sid}")
                    _kill_tree(proc)
                    talker.join(5)
                    result.outcome = "timeout"
                    return result
                talker.join(POLL_SECONDS)
            self._parse(result, proc.returncode, out.get("stdout") or "",
                        out.get("stderr") or "")
            if result.outcome != "succeeded":
                log(f"[claude] run {sid} {result.outcome}: {result.error[:300]}")
            return result
        finally:
            with self._lock:
                self._running.pop(sid, None)
            if not keep_session and result.outcome != "failed":
                self.delete_session(sid)

    @staticmethod
    def _parse(result: ActionResult, rc: int, stdout: str, stderr: str) -> None:
        data = None
        for line in reversed(stdout.strip().splitlines()):
            line = line.strip()
            if line.startswith("{"):
                try:
                    data = json.loads(line)
                    break
                except ValueError:
                    continue
        if not isinstance(data, dict):
            msg = (stderr.strip() or stdout.strip() or f"exit code {rc}")[-500:]
            result.outcome = "error"
            # an unknown --resume id: let the watcher start a fresh session
            if "no conversation found" in msg.casefold():
                msg = f"404 session not found: {msg}"
            result.error = msg
            return
        text = str(data.get("result") or "").strip()
        if data.get("is_error") or data.get("subtype") not in (None, "success"):
            result.outcome = "failed"
            result.error = text or str(data.get("subtype") or "error")
            if "no conversation found" in result.error.casefold():
                result.outcome = "error"
                result.error = f"404 session not found: {result.error}"
            return
        result.outcome = "succeeded"
        result.text = text


class BackendRouter:
    """Looks like an ``OpenCodeClient``; sends ``claude/…`` actions and
    ``claude-…`` sessions to the Claude CLI, everything else to OpenCode."""

    def __init__(self, opencode, claude: ClaudeCliClient):
        self.opencode = opencode
        self.claude = claude

    def _for_session(self, session_id: str):
        return self.claude if is_claude_session(session_id) else self.opencode

    def run(self, **kwargs) -> ActionResult:
        if is_claude_model(kwargs.get("model", "")):
            return self.claude.run(**kwargs)
        kwargs.pop("sender", None)            # OpenCode does not use it
        return self.opencode.run(**kwargs)

    def continue_session(self, session_id: str, **kwargs) -> ActionResult:
        if is_claude_session(session_id):
            return self.claude.continue_session(session_id, **kwargs)
        kwargs.pop("sender", None)
        return self.opencode.continue_session(session_id, **kwargs)

    def interrupt(self, session_id: str) -> None:
        self._for_session(session_id).interrupt(session_id)

    def steer(self, session_id: str, text: str) -> None:
        self._for_session(session_id).steer(session_id, text)

    def delete_session(self, session_id: str) -> None:
        self._for_session(session_id).delete_session(session_id)

    def session_activity(self, session_id: str) -> str:
        return self._for_session(session_id).session_activity(session_id)

    def __getattr__(self, name):          # anything else: OpenCode as before
        return getattr(self.opencode, name)
