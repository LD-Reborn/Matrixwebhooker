#!/usr/bin/env python3
"""Matrix Webhooker — tiny multi-bot HTTP API for alerting into Matrix.

Each request is authenticated with the API key of the bot account it should
act as (X-API-Key header or ``Authorization: Bearer``). See ``bots.json``.

Endpoints:
    POST /webhook    send a message as the requesting bot
         body: {"text": "...",
                "msgtype": "m.text (default) | m.notice",
                "html": "optional HTML body",
                "room_id": "optional override of the bot's default room"}
         A Grafana/Alertmanager alert payload (no "text", but an "alerts"
         list) is rendered into a readable 🔴/✅ message automatically.
    POST /wait       block for the bot's next message in a room; that message
                     skips the bot's triggers (body: {"room_id": "!...", "timeout": 120})
    POST /call       place an outgoing MatrixRTC voice call in a room the bot
                     is in (body: {"room_id": "optional !...", "note": "optional text
                     spoken when picked up", "ring_seconds": optional,
                     "invite": optional list of user ids})
    GET  /me         which bot this API key belongs to (+ its triggers)
    GET  /rooms      the requesting bot's joined rooms (id + name)
    GET  /rooms/<room_id>/messages
                     recent messages of the bot's room (?limit=50, max 100)
    GET  /health     service + per-bot status (no auth)
    GET  /           usage hints (no auth)


Message watching / triggers:
    One watcher thread per bot (triggers.py) long-polls /sync and, for every
    room message the bot receives (not from itself):
      * a bare "stop" keyword (stop / /stop / STOP / STOP!!! -- starts with
        "stop", no whitespace) stops the current execution for that room:
        interrupts the running OpenCode action, releases waiting models,
        removes the wrench reactions, and replies with a short confirmation;
      * otherwise it either hands the message to a client waiting via /wait,
        or fires the bot's configured triggers -- an "action" per room that
        runs on the OpenCode server with {{channel}}/{{msg}}/{{sender}}/{{room}}
        in its prompt and posts the answer back into the room.
    While a message is being handled the bot reacts to it with 🔧 and
    removes that reaction again as soon as handling is finished.
Config: ``.env`` (shared settings) + ``bots.json`` (bot roster, secrets).
"""

import hmac
import os
import sys

from dotenv import load_dotenv
from flask import Flask, jsonify, request

from matrixbot import BASE_DIR, Bot, ConfigError, MatrixError, load_settings
from triggers import MAX_WAIT_SECONDS, MessageWatcher, WaitRegistry
from version import app_version

load_dotenv(BASE_DIR / ".env")

try:
    settings = load_settings()
except ConfigError as exc:
    print(f"ERROR: {exc}", file=sys.stderr)
    sys.exit(2)

BOTS: dict[str, Bot] = {cfg.name: Bot(cfg, settings) for cfg in settings.bots}

# Voice calls (MatrixRTC / Element Call): only for bots that enable them.
try:
    from calls import CallManager
except ImportError as exc:                      # pragma: no cover
    CallManager = None
    _CALL_IMPORT_ERROR = exc
else:
    _CALL_IMPORT_ERROR = None
for _bot in BOTS.values():
    if _bot.cfg.call.enabled:
        if CallManager is None:
            print(f"WARNING: bot '{_bot.name}' has calls enabled but the call "
                  f"support cannot be imported: {_CALL_IMPORT_ERROR}", file=sys.stderr)
        else:
            _bot.calls = CallManager(_bot, _bot.cfg.call)

#: Pending reply waiters (POST /wait); incoming messages matching a waiter
#: are delivered there and are NOT fired as triggers.
WAITERS = WaitRegistry()

app = Flask(__name__)


def _key_matches(candidate: str, stored: str) -> bool:
    if not candidate.isascii():
        return False
    try:
        return hmac.compare_digest(candidate, stored)
    except (TypeError, ValueError):
        return False


def _authed_bot() -> Bot | None:
    """Identify the bot by its API key (constant-time compare per key)."""
    key = request.headers.get("X-API-Key", "")
    if not key:
        auth = request.headers.get("Authorization", "")
        if auth.lower().startswith("bearer "):
            key = auth[7:].strip()
    if not key:
        return None
    for bot in BOTS.values():
        if _key_matches(key, bot.cfg.api_key):
            return bot
    return None


@app.get("/")
def index():
    return jsonify({
        "service": "matrix-webhooker",
        "bots": [b.name for b in BOTS.values()],
        "endpoints": {
            "POST /webhook": {
                "auth": "header X-API-Key: <that bot's api_key>",
                "body": {"text": "alert message",
                         "msgtype": "m.text (default) | m.notice",
                         "html": "optional HTML body",
                         "room_id": "optional override of the bot's default room",
                         "edit": "optional event_id: edits that message in place (m.replace) instead of sending a new one"},
            },
            "POST /wait": {
                "auth": "same API key (names the bot that waits)",
                "body": {"room_id": "!...:domain",
                         "timeout": "seconds, default 120, max 600"},
                "note": "blocks until the next message in that room (not from "
                        "the bot itself); that message is delivered here and "
                        "skips the bot's triggers; timeout -> received=null; "
                        "stopped=true if a 'stop' command released it first",
            },
            "GET /me": "which bot an API key belongs to (with its triggers)",
            "GET /rooms": "the requesting bot's joined rooms",
            "GET /rooms/<room_id>/messages": "recent messages (?limit=50, max 100)",
            "POST /call": {
                "auth": "same API key (names the bot that calls)",
                "body": {"room_id": "optional !... (default: the bot's room)",
                         "note": "optional text the bot speaks when picked up",
                         "ring_seconds": "optional, 5..300 (bots.json call.ring_seconds)",
                         "invite": "optional [\"@user:domain\", ...] (default: every "
                                   "other member of the room)"},
                "note": "publishes the bot's MatrixRTC membership, sends an MSC4184 "
                        "m.call.notify so Element clients ring, and answers the call "
                        "once picked up (voice settings from bots.json \"call\")",
            },
            "GET /health": "service + per-bot status, no auth",
        },
        "matrix": settings.homeserver,
    })


@app.get("/health")
def health():
    bots_status = [b.status() for b in BOTS.values()]
    ok = bool(BOTS)
    return jsonify({"ok": ok, "bots": bots_status, "matrix": settings.homeserver}), \
        (200 if ok else 503)


@app.get("/me")
def me():
    bot = _authed_bot()
    if bot is None:
        return jsonify({"error": "unauthorized: send a valid bot API key as "
                                 "X-API-Key (or Authorization: Bearer ...)"}), 401
    return jsonify({"bot": bot.name, "user": bot.user_id,
                    "room": bot.room_id_cached_or_pinned(),
                    "triggers": [{"room": t.room, "context": t.context,
                                  "model": t.action.model or "(default)",
                                  "timeout": t.action.timeout}
                                 for t in bot.cfg.triggers]})


@app.get("/rooms")
def rooms():
    bot = _authed_bot()
    if bot is None:
        return jsonify({"error": "unauthorized: send a valid bot API key as "
                                 "X-API-Key (or Authorization: Bearer ...)"}), 401
    try:
        joined = bot.client.list_rooms()
    except MatrixError as exc:
        return jsonify({"error": f"matrix list rooms failed: {exc}"}), 502
    return jsonify({"bot": bot.name, "rooms": joined})


@app.get("/rooms/<room_id>/messages")
def messages(room_id: str):
    bot = _authed_bot()
    if bot is None:
        return jsonify({"error": "unauthorized: send a valid bot API key as "
                                 "X-API-Key (or Authorization: Bearer ...)"}), 401
    try:
        limit = request.args.get("limit", 50, type=int)
        events = bot.client.read_messages(room_id, limit=limit, crypto=bot.crypto)
    except MatrixError as exc:
        return jsonify({"error": f"matrix read failed: {exc}"}), 502
    return jsonify({"bot": bot.name, "room": room_id, "messages": events})


def _render_grafana_alerts(data: dict) -> str | None:
    """Render a Grafana/Alertmanager webhook payload as plain text.

    Matches the body Grafana's ``webhook`` contact point posts (an "alerts"
    list, no "text"), one line per alert: status icon, alertname and the
    summary/description annotation. Returns None if this is not such a
    payload.
    """
    alerts = data.get("alerts")
    if not isinstance(alerts, list) or not alerts:
        return None
    lines: list[str] = []
    for alert in alerts:
        if not isinstance(alert, dict):
            continue
        labels = alert.get("labels") or {}
        annotations = alert.get("annotations") or {}
        icon = "🔴" if alert.get("status") == "firing" else "✅"
        name = labels.get("alertname") or "alert"
        text = (annotations.get("description") or annotations.get("summary")
                or " ".join(f"{k}={v}" for k, v in labels.items()
                            if k not in ("alertname", "grafana_folder")))
        lines.append(f"{icon} {name}: {text}")
    return "\n".join(lines) or None


@app.post("/webhook")
def webhook():
    bot = _authed_bot()
    if bot is None:
        return (jsonify({"error": "unauthorized: send a valid bot API key as "
                                  "X-API-Key (or Authorization: Bearer ...)"}),
                401)
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "body must be a JSON object"}), 400

    text = data.get("text") or data.get("msg") or _render_grafana_alerts(data)
    if not isinstance(text, str) or not text.strip():
        return jsonify({"error": "missing required field 'text'"}), 400

    msgtype = data.get("msgtype") or "m.text"
    if msgtype not in ("m.text", "m.notice"):
        return jsonify({"error": "msgtype must be m.text or m.notice"}), 400

    payload: dict = {"msgtype": msgtype, "body": text}
    if data.get("html"):
        if not isinstance(data["html"], str):
            return jsonify({"error": "'html' must be a string"}), 400
        payload["format"] = "org.matrix.custom.html"
        payload["formatted_body"] = data["html"]

    # optional in-place edit (Matrix m.replace): "edit" carries the
    # event_id of a message this bot sent earlier; the room shows one
    # message whose content is replaced instead of a new notification.
    edit = data.get("edit")
    if edit is not None:
        if not isinstance(edit, str) or not edit.strip():
            return jsonify({"error": "'edit' must be an event id string"}), 400
        new_content: dict = {"msgtype": msgtype, "body": text}
        if data.get("html"):
            new_content["format"] = "org.matrix.custom.html"
            new_content["formatted_body"] = data["html"]
        payload = {"msgtype": msgtype, "body": "* " + text,
                   "m.new_content": new_content,
                   "m.relates_to": {"rel_type": "m.replace",
                                    "event_id": edit}}

    try:
        room_id = data.get("room_id") or bot.ensure_room()
        event = bot.client.send_message(room_id, payload)
    except MatrixError as exc:
        return jsonify({"error": f"matrix operation failed: {exc}"}), 502
    return jsonify({"ok": True, "bot": bot.name, "room": room_id,
                    "event_id": event.get("event_id")})


@app.post("/wait")
def wait_reply():
    """Block until the bot's next message in a room (or timeout).

    The message is delivered here and is therefore NOT fired through the
    bot's triggers (see ``triggers.py`` / the MCP ``wait_for_reply`` tool).
    """
    bot = _authed_bot()
    if bot is None:
        return (jsonify({"error": "unauthorized: send a valid bot API key as "
                                  "X-API-Key (or Authorization: Bearer ...)"}),
                401)
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "body must be a JSON object"}), 400
    room_id = str(data.get("room_id") or "").strip()
    if not room_id.startswith("!"):
        return jsonify({"error": "'room_id' must be a Matrix room id (!...)"}), 400
    try:
        timeout = float(data.get("timeout", 120))
    except (TypeError, ValueError):
        return jsonify({"error": "'timeout' must be a number of seconds"}), 400
    timeout = max(1.0, min(timeout, MAX_WAIT_SECONDS))

    waiter = WAITERS.register(bot.name, room_id)
    if waiter.event.wait(timeout):
        return jsonify({"ok": True, "bot": bot.name, "room": room_id,
                        "received": waiter.message, "stopped": waiter.stopped})
    return jsonify({"ok": True, "bot": bot.name, "room": room_id,
                    "received": None, "stopped": False})


@app.post("/call")
def call_out():
    """Place an outgoing MatrixRTC voice call as the requesting bot.

    Requires the bot's ``"call"`` config (bots.json) — the call is answered
    with the same speech pipeline as incoming ones.
    """
    bot = _authed_bot()
    if bot is None:
        return (jsonify({"error": "unauthorized: send a valid bot API key as "
                                  "X-API-Key (or Authorization: Bearer ...)"}),
                401)
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"error": "body must be a JSON object"}), 400
    room_id = str(data.get("room_id") or "").strip()
    if room_id and not room_id.startswith("!"):
        return jsonify({"error": "'room_id' must be a Matrix room id (!...)"}), 400
    note = data.get("note", "")
    if not isinstance(note, str):
        return jsonify({"error": "'note' must be a string"}), 400
    invite = data.get("invite")
    if invite is not None and (not isinstance(invite, list)
                               or not all(isinstance(u, str) and u.startswith("@")
                                          for u in invite)):
        return jsonify({"error": "'invite' must be a list of \"@user:domain\" ids"}), 400
    try:
        ring_seconds = int(data.get("ring_seconds")
                           or (bot.cfg.call.ring_seconds))
    except (TypeError, ValueError):
        return jsonify({"error": "'ring_seconds' must be an integer"}), 400
    ring_seconds = max(5, min(ring_seconds, 300))

    calls = getattr(bot, "calls", None)
    if calls is None:
        return (jsonify({"error": f"bot '{bot.name}' has no call support active — "
                                  "needs \"call\": {\"enabled\": true} in bots.json "
                                  "and the livekit/voice requirements installed"}),
                503)
    try:
        room_id = room_id or bot.ensure_room()
        room_name = bot.client.get_room_name(room_id)
    except MatrixError as exc:
        return jsonify({"error": f"matrix operation failed: {exc}"}), 502
    err = calls.place_call(room_id, room_name, note=note, invite=invite,
                           ring_seconds=ring_seconds)
    if err:
        return jsonify({"ok": False, "error": err, "bot": bot.name,
                        "room": room_id}), 409
    return jsonify({"ok": True, "bot": bot.name, "room": room_id,
                    "ring_seconds": ring_seconds})


def main() -> None:
    #: every bot user of this roster plus configured peers from other
    #: webhookers — a watcher only acts on a sibling bot's message when it
    #: is tagged in it explicitly (no bot↔bot echoes)
    peer_ids = frozenset(
        [b.user_id for b in BOTS.values() if b.user_id]
        + list(settings.peer_bots))
    watchers: list[MessageWatcher] = []
    for bot in BOTS.values():
        trig = [t.room for t in bot.cfg.triggers]
        act = bot.cfg.call.action
        call = (f"call=on({(act.model if act and act.model else 'default model')})"
                if bot.cfg.call.enabled else "call=off")
        print(f"bot: {bot.name} ({bot.user_id}) on {bot.homeserver} "
              f"room={bot.room_id_cached_or_pinned() or '(resolved on first use)'} "
              f"triggers=[{', '.join(trig) or 'none'}] {call}")
        w = MessageWatcher(bot, WAITERS, peer_ids=peer_ids)
        w.start()
        watchers.append(w)
    servers = ", ".join(sorted({b.homeserver for b in BOTS.values()}))
    print(f"Webhooker ready: {len(BOTS)} bot(s) on {servers} "
          f"({len(watchers)} watcher(s) active, code {app_version()})")
    app.run(host=settings.host, port=settings.port, debug=False, threaded=True)


if __name__ == "__main__":
    main()
