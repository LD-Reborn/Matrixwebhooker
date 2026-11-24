#!/usr/bin/env python3
"""Consent dialog for Claude CLI tool use (``--permission-prompt-tool``).

``claude_api`` starts the CLI with ``--permission-prompt-tool
mcp__consent__approve`` for messages from senders who are not owners: every
tool call that is not pre-allowed (e.g. ``PowerShell``) lands here. A desktop
dialog (tkinter) shows the sender, the room, the tool, the command and the
explanation the model gave, plus a choice

  * ``once``                                         — approve this call only
  * ``approve every request from <sender> for …``    — approve, and approve
    every further request of that sender for 10 minutes without asking

Approval grants are stored in ``$MATRIX_STATE_DIR/consent_grants.json``
(``{sender: expiry_epoch}``) so they also cover later runs; ``claude_api``
reads the same file and pre-allows the tools while a grant is active.

Context comes from the environment the CLI passes on: ``CONSENT_SENDER``,
``CONSENT_ROOM``, ``CONSENT_BOT`` (name of the asking bot),
``CONSENT_TIMEOUT`` (seconds until the dialog counts as "denied", default
300), ``MATRIX_STATE_DIR``. ``CONSENT_TITLE`` sets the window title
(``{bot}`` = the bot's name; default ``"{bot}: approve command"``).

Answer format (Claude Code permission prompt tool): JSON text
``{"behavior": "allow", "updatedInput": {...}}`` or
``{"behavior": "deny", "message": "..."}``.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path

from mcp.server.fastmcp import FastMCP

GRANT_SECONDS = 600
GRANTS_FILE = "consent_grants.json"
DEFAULT_TITLE = "{bot}: approve command"

mcp = FastMCP("consent")


# -- grants ---------------------------------------------------------------------

def _grants_path() -> Path:
    return Path(os.environ.get("MATRIX_STATE_DIR", Path(__file__).resolve().parent)) / GRANTS_FILE


def load_grants(path: Path | None = None) -> dict[str, float]:
    path = path or _grants_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    now = time.time()
    return {str(k): float(v) for k, v in data.items()
            if isinstance(v, (int, float)) and v > now}


def has_grant(sender: str, path: Path | None = None) -> bool:
    return bool(sender) and sender in load_grants(path)


def add_grant(sender: str, seconds: int = GRANT_SECONDS) -> None:
    path = _grants_path()
    grants = load_grants(path)
    grants[sender] = time.time() + seconds
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(grants, indent=2), encoding="utf-8")
    os.replace(tmp, path)


# -- dialog ----------------------------------------------------------------------

def _describe(tool_name: str, tool_input: dict) -> tuple[str, str]:
    """(command text, explanation) for the dialog."""
    command = tool_input.get("command")
    if not isinstance(command, str):
        command = json.dumps(tool_input, ensure_ascii=False, indent=2)
    explanation = str(tool_input.get("description") or "").strip() \
        or "(no explanation given)"
    return command, explanation


def window_title(bot: str = "") -> str:
    """``CONSENT_TITLE`` (``{bot}`` = the asking bot's name) or the default."""
    template = os.environ.get("CONSENT_TITLE", "").strip() or DEFAULT_TITLE
    try:
        return template.format(bot=bot or "Matrix bot")
    except (KeyError, IndexError, ValueError):   # stray braces: use it as is
        return template


def ask_user(sender: str, room: str, tool_name: str, tool_input: dict,
             timeout: float, bot: str = "") -> tuple[bool, str]:
    """Show the consent dialog; returns (approved, scope) — scope is
    ``once`` or ``grant``. Closing or timing out counts as denied."""
    import tkinter as tk
    from tkinter import ttk

    command, explanation = _describe(tool_name, tool_input)
    minutes = GRANT_SECONDS // 60
    once = "once"
    grant = (f"approve every request from {sender or 'this sender'} "
             f"for the next {minutes} minutes")
    result = {"ok": False, "scope": "once"}

    root = tk.Tk()
    root.title(window_title(bot))
    root.attributes("-topmost", True)
    root.minsize(640, 420)
    frm = ttk.Frame(root, padding=14)
    frm.pack(fill="both", expand=True)

    ttk.Label(frm, text="A Matrix bot wants to run a command on this computer.",
              font=("Segoe UI", 11, "bold")).pack(anchor="w")
    info = ttk.Frame(frm)
    info.pack(fill="x", pady=(8, 6))
    for row, (label, value) in enumerate((("Bot:", bot or "?"),
                                          ("Sender:", sender or "?"),
                                          ("Room:", room or "?"),
                                          ("Tool:", tool_name))):
        ttk.Label(info, text=label, width=11).grid(row=row, column=0, sticky="w")
        ttk.Label(info, text=value, font=("Segoe UI", 10, "bold")).grid(
            row=row, column=1, sticky="w")

    ttk.Label(frm, text="The bot's explanation:").pack(anchor="w", pady=(6, 0))
    exp = tk.Text(frm, height=3, wrap="word", font=("Segoe UI", 10))
    exp.insert("1.0", explanation)
    exp.configure(state="disabled")
    exp.pack(fill="x")

    ttk.Label(frm, text="Command:").pack(anchor="w", pady=(8, 0))
    cmd_box = tk.Text(frm, height=10, wrap="none", font=("Consolas", 10))
    cmd_box.insert("1.0", command)
    cmd_box.configure(state="disabled")
    cmd_box.pack(fill="both", expand=True)

    bottom = ttk.Frame(frm)
    bottom.pack(fill="x", pady=(10, 0))
    choice = tk.StringVar(value=once)
    combo = ttk.Combobox(bottom, textvariable=choice, values=[once, grant],
                         state="readonly", width=70)
    combo.pack(side="left", fill="x", expand=True)
    countdown = ttk.Label(bottom, text="")
    countdown.pack(side="left", padx=8)

    def approve() -> None:
        result["ok"] = True
        result["scope"] = "grant" if choice.get() == grant else "once"
        root.destroy()

    def deny() -> None:
        root.destroy()

    btns = ttk.Frame(frm)
    btns.pack(fill="x", pady=(10, 0))
    ttk.Button(btns, text="Deny", command=deny).pack(side="right")
    ttk.Button(btns, text="Approve", command=approve).pack(side="right", padx=8)
    root.protocol("WM_DELETE_WINDOW", deny)

    deadline = time.monotonic() + timeout

    def tick() -> None:
        left = int(deadline - time.monotonic())
        if left <= 0:
            deny()
            return
        countdown.configure(text=f"{left // 60}:{left % 60:02d}")
        root.after(1000, tick)

    tick()
    root.lift()
    root.focus_force()
    root.mainloop()
    return result["ok"], result["scope"]


_dialog_lock = threading.Lock()


def _audit(sender: str, room: str, tool_name: str, tool_input: dict,
           decision: str) -> None:
    """One line per request in ``$MATRIX_STATE_DIR/consent.log``."""
    command, _ = _describe(tool_name, tool_input)
    line = json.dumps({"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "sender": sender,
                       "room": room, "tool": tool_name, "command": command[:2000],
                       "decision": decision}, ensure_ascii=False)
    try:
        with open(_grants_path().with_name("consent.log"), "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


@mcp.tool(structured_output=False)
def approve(tool_name: str, input: dict, tool_use_id: str | None = None) -> str:
    """Permission prompt for the Claude CLI: asks the PC's user for consent."""
    # plain text JSON only: a structured {"result": ...} wrapper is not a valid
    # permission answer for the CLI
    sender = os.environ.get("CONSENT_SENDER", "")
    room = os.environ.get("CONSENT_ROOM", "")
    bot = os.environ.get("CONSENT_BOT", "")
    timeout = float(os.environ.get("CONSENT_TIMEOUT", "300") or 300)
    allow = json.dumps({"behavior": "allow", "updatedInput": input})
    if has_grant(sender):
        _audit(sender, room, tool_name, input, "allow (active sender grant)")
        return allow
    with _dialog_lock:                      # one dialog at a time
        if has_grant(sender):               # granted while we waited
            _audit(sender, room, tool_name, input, "allow (active sender grant)")
            return allow
        try:
            ok, scope = ask_user(sender, room, tool_name, input, timeout, bot)
        except Exception as exc:            # noqa: BLE001 - no GUI -> deny
            print(f"[consent] dialog failed: {exc}", file=sys.stderr)
            ok, scope = False, "once"
    if not ok:
        _audit(sender, room, tool_name, input, "deny")
        return json.dumps({"behavior": "deny",
                           "message": "The computer's owner did not approve this "
                                      "command (denied or no answer)."})
    if scope == "grant" and sender:
        add_grant(sender)
    _audit(sender, room, tool_name, input,
           "allow (new sender grant)" if scope == "grant" else "allow (once)")
    return allow


if __name__ == "__main__":
    mcp.run()
