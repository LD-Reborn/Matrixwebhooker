# MatrixWebhooker

A self-hosted **Matrix bot gateway** with support for **multiple bot accounts**:

- **Webhook → Matrix** — send an alert to `POST /webhook` and it shows up in a
  Matrix room as a message from the bot identified by the API key you used.
- **Triggers (Matrix → OpenCode)** — incoming room messages fire configurable
  actions on an OpenCode server; the answer is posted back to the room.
- **Voice calls** — answers MatrixRTC (Element Call) calls with whisper + TTS,
  and can place them too (`POST /call`, MCP `place_call`).
- **E2EE** — decrypts room messages (libolm), including stuck-key recovery.
- **MCP server** — exposes Matrix tools (`send_message`, `wait_for_reply`,
  `read_messages`, `react`) to OpenCode agents.

```
Grafana, CI, ... ──HTTP──▶ MatrixWebhooker ──Matrix API──▶ per-bot Matrix room
                               │    ▲                     (one entry per bot)
                               ▼    └── messages, calls
                         OpenCode server (AI actions)
```

## See also

- [SafeApprovalMCP](https://github.com/LD-Reborn/SafeApprovalMCP) —
  human-in-the-loop approvals (single-use HTTPS link + E2EE password) and a
  memory-only secret relay for coding agents; its root daemon uses this
  gateway to post approval requests into your Matrix room.
- [BitwardenMCP](https://github.com/LD-Reborn/BitwardenMCP) — Bitwarden /
  Vaultwarden lookups for agents that never reveal a secret in chat: values
  become single-use SafeApproval handles, and releasing one (or unlocking
  the vault) runs an approval round through SafeApproval — which posts to
  your Matrix room via this gateway.

## Setup

1. Copy and fill in the config files:

   ```sh
   cp .env.example .env          # shared settings (no secrets)
   cp bots.example.json bots.json   # bot roster (secrets — stays out of git)
   ```

   - `.env` — `MATRIX_HOME_SERVER`, `MATRIX_INVITE_USER` (invited into
     auto-created rooms), `HOST`/`PORT`.
   - `bots.json` — **one entry per bot account**:

     ```json
     {
       "bots": [
         {
           "name": "grafana_bot",
           "user": "grafana_bot",
           "password": "...",
           "api_key": "...",
           "room_id": null,
           "room_name": null
         }
       ]
     }
     ```

     - `api_key` — the secret this bot must present on `/webhook`
       (`X-API-Key` or `Authorization: Bearer`). One per bot, all unique.
       Generate: `python3 -c 'import secrets; print(secrets.token_urlsafe(24))'`
     - `room_id` — pinned target room. `null` (default): the bot uses its
       remembered room, or creates one (`room_name` or "<Bot Name> Alerts")
       and invites `MATRIX_INVITE_USER` — the room ID is then cached,
       never re-created.
     - Adding a bot = registered Matrix account + one new entry. Restart to
       pick it up.

2. Run:

   ```sh
   pip install -r requirements.txt
   python3 server.py
   ```

   **Or with Docker (recommended for always-on use):**

   ```sh
   docker compose up -d --build
   docker compose logs -f        # follow logs
   docker compose down           # stop (state in the named volume is kept)
   ```

   The container runs as an unprivileged user and `restart: unless-stopped`
   brings it back after crashes *and* host reboots — until you explicitly
   stop it. Per-bot access tokens and remembered room IDs live in the
   `matrix-webhooker-state` volume, so restarts don't re-login (the server
   rate-limits logins hard) and don't re-create rooms.
   `.env` and `bots.json` are bind-mounted read-only, never baked in.
   Login is **lazy**: a bot logs in on its first use, so starting the
   container never triggers a login storm.

   > Tip: for a homeserver on the *same* host (e.g. Synapse in Docker with
   > port 8008), you may prefer
   > `MATRIX_HOME_SERVER=http://host.docker.internal:8008` to stay on the
   > LAN instead of public DNS.

   **Or as a systemd service (bare Linux, no Docker):** run the one-time
   deploy script once — it sets up a virtualenv, installs
   `/etc/systemd/system/matrix-webhooker.service`, then enables and starts
   it (same `restart: unless-stopped` semantics as above):

   ```sh
   sudo bash linux_systemd_deploy.sh
   systemctl status matrix-webhooker
   journalctl -u matrix-webhooker -f        # follow logs
   ```

   It runs `server.py` directly as the deploying user with the working
   directory set to the app directory — `.env` and `bots.json` are picked
   up from there. If the `opencode` CLI is installed it *also* writes an
   `opencode.service` unit (headless `opencode serve` on
   `http://127.0.0.1:4096`, password generated into `.env`) — that is what
   trigger/call actions run on.
   The unit's `PATH` puts `~/.local/bin` and `~/.opencode/bin` ahead of
   `/usr/bin`, so tools pick up user-installed versions.
   Re-running the script while the service is running applies the updated
   unit and **restarts** the service (a bare `enable --now` on an already
   running unit would leave the old process in place).
   To pick up `bots.json` / `.env` / code changes: `systemctl restart matrix-webhooker`.
   Uninstall: `systemctl disable --now matrix-webhooker
   && rm -f /etc/systemd/system/matrix-webhooker.service`.

## OpenCode server (what actions run on)

Triggers and calls do not spawn a CLI per message — they talk to one
long-lived headless OpenCode instance:

```sh
OPENCODE_SERVER_PASSWORD=… opencode serve --hostname 127.0.0.1 --port 4096
```

Configure it in `.env`: `OPENCODE_SERVER_URL` (default
`http://127.0.0.1:4096`) and `OPENCODE_SERVER_PASSWORD` (HTTP Basic auth,
user `opencode`; without the env var `opencode serve` prints a random
password at start). The systemd deploy script sets up an `opencode.service`
unit for exactly this and generates the password into `.env`.

Per action the server gets a **fresh session per message**: create
(`POST /api/session` with model/agent/location), attach the system prompt
(instruction entry), send the prompt, poll until the session is idle, take
the final assistant text. Tool use runs headless (the default config asks
no permission questions). A succeeded run's session stays open as the
room's live conversation (see
[`Room sessions`](#room-sessions-auto-continue)); a *failed* run keeps its
session so you can inspect the turn in the TUI.

## Triggers (incoming messages)

Beyond pushing alerts *into* Matrix, a bot can **react to messages it
receives**. Each trigger runs an **action** on the OpenCode server and
posts the final answer back into the room. Add `triggers` to a bot entry
in `bots.json` — and optionally named **templates** at the top level that
triggers reference (and can override field by field):

```json
{
  "peer_bots": ["@other-bot:domain"],
  "templates": {
    "helper": {
      "model": "ollama/bonsai-2:27b",
      "system": "Du bist ein hilfreicher Assistent. Antworte sachlich auf Deutsch.",
      "timeout": 300
    }
  },
  "bots": [
    {
      "name": "grafana_bot",
      "user": "grafana_bot",
      "password": "...",
      "api_key": "...",
      "room_id": "!...:domain",
      "triggers": [
        {
          "room": "Grafana Bot Alerts",
          "action": {
            "template": "helper",
            "prompt": "Neue Nachricht in {{channel}} von {{sender}}:\n{{msg}}\nFasse kurz zusammen oder antworte, wenn eine Frage darin steckt."
          },
          "context": 25
        },
        { "room": "!...:domain", "action": { "template": "helper", "model": "ollama/bonsai-2:2b" } }
      ]
    }
  ]
}
```

- `room` — the channel to listen in: the room's **display name**
  (case-insensitive) or a **room id** (`!…`). Use a room id for DMs (they
  have no display name). One bot can have many triggers.
- `templates` — top-level object of named action objects; reference one
  with `"action": {"template": "name"}`, inline keys override it.
- `peer_bots` — optional top-level list of bot user ids run by *other*
  webhookers (another machine); like the roster's own bots they only fire
  triggers when this bot is tagged in the message (see “Mention gate”).
- `action` — what runs on the OpenCode server:
  - `prompt` — the user turn; placeholders are inserted **literally**
    (there is no shell any more, so no quoting worries):
    - `{{channel}}` — the room's display name (or id if it has none)
    - `{{msg}}` — the last `context` messages of the room, one per line,
      newest last, e.g. `[2026-10-04 12:01:22] @user: deploy done`
    - `{{sender}}` — the sender of the new message
    - `{{room}}` — the room id
  - `system` — system prompt (attached as a session instruction entry)
  - `model` — `providerID/modelID` (like `opencode run -m`); empty = the
    server's default model
  - `agent` — OpenCode agent id (empty = the default agent)
  - `directory` — where the session runs; default is the **app directory**,
    so the project's `opencode.json` applies (copy `opencode.example.json`
    and adjust the paths) — including the matrix MCP tools (`send_message`,
    `wait_for_reply`, `read_messages`, …)
  - `timeout` — seconds to wait for the answer (default 300)
  - `keep_session` — keep the session after a *successful* run too
    (default false). Such sessions are never deleted by the webhooker;
    they still become the room's live session (see *Room sessions*).
- `context` — how many messages `{{msg}}` holds (default `25`, max `100`).
- **The answer is posted by the webhooker itself** — the final assistant
  text becomes a room message. The agent can *additionally* use the matrix
  MCP tools mid-run (e.g. to ask a clarifying question and
  `wait_for_reply` for the answer).
- A trigger fires only for a message **from someone else** — messages the
  bot itself sent are always skipped (no loops).
- If a client is **waiting** for that room at the moment (see below), the
  message goes to the waiting client *instead of* the triggers.
- Runs in a background thread; long model turns (the watcher only polls
  and waits) don't block the watcher. Restart the server after editing
  `bots.json` to load changes.

### Mention gate (tagged someone else?)

In rooms where several bots (or humans) listen, a message that *tags*
someone is meant for that person, not for the whole room. A bot
therefore reacts once **it is tagged too** — alone or among others:

| message | bot `@du` reacts? |
|---|---|
| `wer hat Zeit?` (tags nobody) | yes — addressed to the whole room |
| `@du kann das gehen?` | yes — it is tagged |
| `@jemandanderes blablabla und bitte @du mach blablabla` | yes — tagged among others |
| `@jemandanderes mach das mal` | **no** — clearly not for the bot |
| `@room Hilfe!` | yes — a broadcast tags everyone |

"Tagged" means the client's `m.mentions` property (mention pills), a
literal `@user:server`, or a bare `@name` in the text — the bare form
resolves against the bot's own homeserver (`@bot1` is
`@bot1:matrix.example.com` for a local bot; cross-server names need the
full MXID). Quoted reply fallback lines (`> <@user:server> …`) do not
count as a tag. The gate covers the whole
pipeline — no trigger fires and a message is not handed to a waiting
client either. Commands (`stop`, `/help`, `/status`, `/effort`, `/btw`,
`/new`, `/end`, `/revert`, `/mute`, `/unmute`) are unaffected, and
the bot's own messages are skipped anyway. (`/prune` is the deliberate
exception: being destructive, it *requires* an explicit mention — see
"Pruning old messages".)

**Bot ↔ bot silence.** Two agents that each answer every untagged room
message echo each other forever, no matter what the models say. So a
second gate applies to the roster's *other* bots (the bot users from
`bots.json`): their messages fire triggers **only when this bot is
tagged** in them. Bots that another webhooker runs (a second machine) are
listed at the top level of `bots.json` — `"peer_bots":
["@other-bot:domain", …]`. Human messages keep working exactly as above.

**Talking to nobody.** A run can also end silently on purpose: when the
model's final text is exactly `NO_REPLY` (punctuation/case tolerated),
nothing is posted into the room. Put that in your prompt, e.g.
`Antworte nur, wenn du etwasbeitragen kannst; sonst antworte exakt: NO_REPLY`.

### Waiting for a reply

Ask a question and block for the answer instead of firing a trigger:

- **MCP tool** `wait_for_reply(room, bot="", timeout=120)` — blocks up to
  `timeout` seconds (max 600) for the next message in the room that is not
  from the bot itself: `{"received": {"sender", "body", "ts", ...}}`, or
  `{"received": null}` on timeout. Natural pattern for a conversational
  trigger: the action's agent can `send_message` a clarifying
  question, then `wait_for_reply` for the human's answer — and that answer
  is handed to it directly, never re-triggering the bot.
- **HTTP** `POST /wait` with `{"room_id": "!…", "timeout": 120}` — same
  semantics, auth with the bot's API key (names the bot that waits).

Both are served by the long-lived `server.py` (which owns the watcher and
the trigger/wait registry), so `wait_for_reply` needs `server.py` running —
the other MCP tools work without it. `MATRIX_WEBHOOKER_URL` points the tool
at the server (default `http://localhost:8080`).

### Wrench feedback (🔧)

While the bot is **handling** a message it reacts to it with the wrench
emoji, and removes the reaction again as soon as that handling is done:

- a message that **fires a trigger** gets 🔧 as soon as the action starts;
- a message **delivered to a model that is waiting** (`wait_for_reply`) also
  gets 🔧 while the run it belongs to is still in flight.

The wrench is removed (the reaction event is redacted) when the trigger
action(s) finish, the run is stopped, or the room's pending wait is
released — so in the room you can always tell which messages the bot is
still working on.

A run that ends **without an answer** never leaves the room silent (unless
you stopped it): the bot posts a short notice instead —

- `⚠️ The action failed after …` — with the OpenCode server's error message
  (HTTP status, model/context complaints, …) and the session id kept for
  inspection;
- `⏳ The action timed out after …` — the run exceeded `action.timeout`;
- `🤔 The action ran to its end, but the model produced no text.`

Full details always go to the service log (`journalctl -u matrix-webhooker`).
In voice calls the same rule holds: when the answer action fails, the
caller hears `call.error_line` (default *"Da ist gerade etwas
schiefgegangen, frag bitte nochmal."*) instead of silence — `sorry_line`
already covers timeouts.

### Stopping a run

To interrupt the current execution in a room, just send a bare **`stop`**
(any capitalization, optional leading `/`, trailing punctuation is fine —
`stop`, `/stop`, `STOP`, `STOP!!!`). It contains no whitespace, which is the
whole rule: a sentence that merely starts with "stop" such as
`stop ollama.service` is a normal message, *not* a stop. On `stop` the bot:

1. interrupts the running action (OpenCode `session/<id>/interrupt` — the
   model turn ends and no answer is posted);
2. releases any model blocked in `wait_for_reply` for that room
   (`POST /wait` returns `{"stopped": true, "received": null}`);
3. removes every wrench reaction it added for that room;
4. acks **by reacting** to the stop message itself — 🛑 when something was
   actually stopped, ⭕ when nothing was running. There is deliberately no
   text confirmation: in multi-bot rooms a text ack re-triggers the other
   bots (which stop nothing and text back), an echo loop of nothing.

> Since actions run inside the OpenCode server (nothing is spawned per
> message), stopping is an API interrupt — the old `opencode run
> --standalone` process-group caveat is gone.

### Reasoning effort (`/effort`)

`/effort` in a room lists the effort levels (and what the room currently
uses); `/effort <level>` sets one **for that room** — the leading `/` is
required, the whole message must be the command:

| level | OpenCode model variant |
|-----------|------------------------|
| `default` | the model's own default (resets the override) |
| `low` | `low` |
| `mid` | `medium` |
| `high` | `high` |
| `xhigh` | `xhigh` |

The setting is remembered per room (in the bot's state dir, so it survives
restarts) and becomes the model `variant` of every action run started in
that room afterwards — trigger runs and voice-call actions alike (voice-call
actions default to `medium` even without an override, see "Voice calls"). If
the action pins no `model`, the server's default model for the session's
directory is resolved (`GET /api/model/default`) so the variant can still
be applied.

### Interjections (`/btw`)

`/btw <text>` is a Zwischenruf for the action(s) **currently running** in
the room: instead of starting a new run (or feeding a `wait_for_reply`
client), the text is admitted to the running OpenCode session as a `steer`
prompt, so the model sees it mid-turn. If nothing is running the bot says
so; the message gets the usual 🔧 while it is being handed over. (Unlike a
plain "btw …" in chat, which stays a normal message, the `/` is required.)

### Commands (`/help`)

`/help` posts the command menu into the room:

| command | what it does |
|---|---|
| `stop` | interrupt the action running in this room (acked by reaction) |
| `/help [command]` | this menu — or the details on one command (`/help prune`) |
| `/status` | what the bot is doing right now (thinking / running a tool / writing) + code version, session, effort, mute |
| `/effort [default\|low\|mid\|high\|xhigh]` | show / set the reasoning effort for this room |
| `/btw <text>` | interject into the action currently running here |
| `/new [text]` | close the room's session; with text, start a fresh run right away |
| `/end` | close the room's session (ack only — next message is fresh) |
| `/revert [text]` | re-run this room's last trigger message in a fresh session — with `text`, on the updated message instead |
| `/mute [@bot] [minutes]` | mute this bot here (no minutes = permanent; `/mute 0` unmutes) |
| `/unmute [@bot]` | end the mute |
| `@bot /prune <retention> [@user]` | the named bot(s) redact their own (or one named user's) older messages (needs your redact power) |

As with every command here: the leading `/` is required, the message must
be the command — or the command **behind leading mentions**, so in a group
chat `@bot1 /status` or `@bot1 @bot2 stop` addresses only the tagged
bots and the others stay silent (case and trailing punctuation are
ignored). Commands work regardless of the mention gates. `stop`, `/help`
and `/status` also work while the room is muted.

### Room sessions (auto-continue)

A **succeeded** run leaves its OpenCode session open as the room's *live
conversation*. The next message of that room within **120 minutes** (a
message is anything that would fire the room's trigger) is admitted to that
same session as a continuation — the model still has the whole previous run
in context — and re-arms the window, so an ongoing back-and-forth keeps
using one session. Only after the window closes (or after `/new`, `/end`
or `/revert`) does the next message start a fresh session.

- On a continuation the prompt's `{{msg}}` carries **only the new message**
  (the session already knows the rest); a fresh run gets the full
  `context` history as before.
- An unused, expired session is deleted by a sweep on every sync round.
- `/new <text>` and `/end` close the live session immediately; `/new <text>`
  then runs the text as a prompt in a brand-new session (using the room's
  trigger action, so its persona/placeholders still apply). `/revert`
  closes the live session and re-fires the room's last trigger message
  fresh — with a text, the trigger retries on the **updated message**
  (the recorded original line in `{{msg}}` history is replaced by it).
- Only *succeeded* runs become the live session; a *failed* run keeps its
  session for TUI inspection as usual, and timeouts / `stop` delete it.
  Sessions of `keep_session` actions stay the live session but are never
  deleted by the webhooker.
- A room's live session and its `/mute` state survive a restart (bot state
  dir, `room_sessions.json` / `mute.json`).

### Muting a bot (`/mute`, `/unmute`)

`/mute [@bot] [minutes]` mutes the bot in that room — it then ignores
everything (triggers, waits, `/effort`, `/btw`, `/new`, `/revert`) except
`stop`, `/help`, `/status`, `/mute` and `/unmute`. Omit the minutes for a
**permanent** mute; `/mute 0` or `/unmute` ends it. With an `@name`, only
the bot it matches acts and the others ignore the command silently, so
`/mute @bot1 15` in a shared room mutes just bot1 — and without an
`@name` every bot mutes *itself*, so `/mute 15` mutes all. Word order is
free (`/mute 15 @bot` too), and the leading-mention form
`@bot1 @bot2 /mute 15` addresses the command to those bots.
Mutes persist across restarts.

### Pruning old messages (`/prune`)

Long-lived rooms (especially a bot consortium) fill up with history.
`@bot /prune <retention>` makes every **mentioned** bot redact its **own**
messages older than the retention window; adding a user mention points the
same walk at **that user's** messages instead:

```
@bot1 /prune 50            # keep bot1's last 50 messages
@bot1 @bot2 /prune 2 weeks
@bot1 /prune 10.11.2026    # keep everything from Nov 10 on
@bot1 /prune 25 @alice  # keep alice's last 25 messages
```

- **It must name its bot(s).** Destructive: an untagged `/prune` in a
  multi-bot room would wipe every bot, so a leading mention (or mention
  pill) is required — a bot that is not named ignores the command, and an
  untagged `/prune` is refused with a usage note.
- **You need the room's redact power** (your level in
  `m.room.power_levels` against the level required for `m.room.redaction`,
  default 50; room-version-12 *creators* count too — they hold PL 100
  implicitly and the server even refuses to list them in the `users`
  map, so the check consults `m.room.create` when the map looks empty).
  Without a user mention the bot only touches its own
  messages, which any sender could redact anyway; with one, the bot acts
  as your hands, and the server refuses unless you hold that power.
- **The user scope is exactly one mention.** It goes anywhere in the
  retention text (`/prune 25 @alice`, `/prune @alice 10.11.2026`),
  as a plain MXID, a bare `@name` (completed with the bot's own server) or
  an Element pill. Two mentions, `@room` or `@here` are refused — the
  retention still has to be there, so `/prune @alice` alone is a usage
  note, not a wipe.
- Retention forms: a count (`50`, `50 messages`), a span (`50 days`,
  `2 weeks`, `3 months`, `1 year`, `30 min` — also `min/h/d/w/mo/y`) or a
  date: `10.11.2026` / `10.11.` (European, day first), `11/10/2026` /
  `11/10` (US, month first), `2026-11-10` (ISO). A missing year means
  this year; an obviously swapped day/month is accepted by swapping.
- The walk (newest→oldest via `/messages`) runs as a cancellable room
  session: 🔧 on the command, `stop` ends it, `/status` shows it.
  Redaction is rate-limited (`429` → the server's `retry_after_ms`), so
  the walk is bounded by page/redaction/time budgets — a huge room simply
  ends in *"run /prune again to continue"*, and since already-redacted
  messages are neither kept nor counted, the next run resumes exactly
  where this one stopped. Long walks report progress (a note every ~50
  redactions, at most every few minutes), so a big room never looks
  stuck — and the summary note waits out the rate limit the redactions
  themselves cause instead of vanishing into a 429.

### Invisible messages (bot echo safety)

A message whose body **starts with a zero-width character** (`U+200C` or
`U+FEFF`) is completely ignored by the bots — no trigger, no command, no
reaction, not handed to a waiting model. The bot prefixes every status text
it posts (`/help`, `/status`, acks, ⚠️/⏳/🤔 notices) with `U+200C`, so two
bots in one room never answer each other's notices even if `peer_bots` is
not configured on every host. Real model answers are never marked. (Both
characters were confirmed to survive the Matrix wire untouched and to
render as nothing.)

## Voice calls (MatrixRTC / Element Call)

A bot can answer the calls your Matrix client places in a room: it joins the
call, listens, and answers out loud.

```
you ──WebRTC──▶ LiveKit SFU ──▶ bot: whisper (STT) ──▶ OpenCode action ──▶ TTS ──▶ you
```

Per bot in `bots.json` (needs `requirements-call.txt` installed and the
`VOICE_*` settings in `.env` — see `.env.example`):

```json
"call": {
  "enabled": true,
  "action": {
    "template": "voice",
    "prompt": "Gehörte Frage: {{transcript}}",
    "timeout": 90
  },
  "greeting": "Hallo, ich bin der Bot.",
  "rooms": ["Some Room"],        // optional; default: every room the bot is in
  "max_seconds": 600,
  "language": "de"
}
```

What has to be true for a call to work:

- **Your client places MatrixRTC calls** (Element Call — the default in
  current Element). The homeserver advertises the LiveKit transport in
  `.well-known` (`org.matrix.msc4143.rtc_foci`) and Synapse needs
  `msc4143_enabled` + a JWT service.
- **Power level ≥ 50 in that room — for you *and* the bot.** Starting or
  joining a call means sending a call-membership *state* event, and
  `state_default` is 50. Greyed-out call buttons in a room where you sit at
  `users_default: 0` come from exactly this (rooms an old bot account created:
  `_fix_power_levels.py` repairs them).
- The bot mirrors the caller's membership event — state key
  (`_@user_device_m.call` in current Element Call), `call_id`, `foci_preferred`,
  intent and expiry — and swaps in its own identity
  (`org.matrix.msc3401.call.member` / `org.matrix.msc4143.rtc.member`). It then
  exchanges an OpenID token for a LiveKit JWT and joins the SFU. No TURN server
  is needed — media goes through the SFU.
- **The LiveKit identity has to be the one the dialect implies.** For the
  MSC3401 shape that is `userId:deviceId`, obtained from the JWT service's
  older `/sfu/get`; the bot publishes the same string as `membershipID`. If the
  two ever disagree, the call still "works" — the bot hears you, answers in
  text — but your client has no membership to attach the bot's audio track to,
  so **you hear nothing**. The log line says both:
  `joined … as @bot:host:DEVICE (state key '_@bot:host_DEVICE_m.call')`.

How it behaves:

- Each utterance (energy VAD: `vad_threshold`, `silence_end`, `min_speech`,
  `max_utterance`) is sent to whisper. The action's prompt gets the usual
  placeholders plus **`{{transcript}}`**, and its **final assistant text is
  what gets spoken** — keep answers short, TTS costs roughly 3× the audio
  length.
- While the action runs, the model **narrates** what it does (default on,
  `speak_interim: false` turns it off): a turn is think → output → tool call,
  often repeating — every finished *output* segment (the text between the
  think and tool phases) is spoken as soon as the model moves on, so the
  caller hears "ich schaue kurz in die Config …" instead of waiting for the
  final result in silence; reasoning and tool phases are never spoken, and
  the final answer then only speaks what has not been spoken yet; the
  `thinking_cue` only comes while nothing has been narrated yet. Every
  call prompt gets a tail appended telling the model exactly that (its
  interim text is read aloud too — so it should narrate) and which language
  to speak (the configured `language`, the one whisper transcribes in).
- Call actions run at **medium reasoning effort** by default (`call.effort`:
  `low`/`mid`/`high`/`xhigh`, or `default`/`""` for the model's own default)
  — the room's `/effort` always wins (see "Reasoning effort").
- Turn taking: while the bot speaks, incoming audio has to be
  `echo_factor` (default 2.5) times louder than `vad_threshold` to count —
  that is its own voice coming back through your microphone. Speak clearly
  over it for `barge_in` seconds (default 0.4) and the bot stops talking and
  listens. 0.8 s of audio before every utterance is kept, so an interruption
  that begins mid-greeting does not lose its first words. The greeting is
  skipped when you started speaking first.
- Voice: `VOICE_TTS_INSTRUCTION` (default `Professionell, deutsch.`) goes to
  qwen3-tts as `instructions`, `VOICE_LANGUAGE` as an ISO `language` code.
  The greeting and the thinking cue are synthesized once and cached
  (`VOICE_CACHE_DIR`, default `<state dir>/voice-cache`): synthesizing them at
  join time costs ~9 s, long enough for the caller to have asked their
  question already — which is exactly what it used to sound like.
- Where the time goes: tts on this gateway takes **~3.5× the length of what it
  speaks**, does not stream (the first byte arrives once the clip is finished)
  and serializes — two concurrent requests take exactly as long as two in a
  row.  So the length of the answer *is* the latency: `max_answer_chars`
  (default 220) clips it and the action's prompt should ask for one short
  sentence.  Every stage logs its own timing:

  ```
  [speech] stt: 2.1s of audio -> 52 chars in 2.4s
  [call:…] heard: Wie viel Grad Celsius ist es gerade in Gelsenkirchen?
  [call:…] agent answered in 41.2s
  [speech] tts: 118 chars -> 7.9s of audio in 27.4s (first byte 27.3s, 380 KB)
  [call:…] speaking 7.9s: Aktuell sind es 12 Grad. (+71.0s after the caller)
  ```

  The agent is usually the slow part (it may search the web), so
  `action.timeout` (default 90) interrupts an action that runs longer and
  speaks `sorry_line` instead of leaving the caller in silence.
  The prompt is plain text — placeholders are inserted literally, there is
  no shell quoting to think about.
- A bare `stop` in the room hangs the call up; so does the last other
  participant leaving, the MatrixRTC slot closing, or `max_seconds`.
- `GET /health` lists the active calls per bot.
- No client needed to test it: `python3 _call_selftest.py` runs a fake caller
  against the real code in a throw-away room the bot creates itself.
- Media encryption: the bot joins the SFU without MatrixRTC media keys, so
  calls work in rooms **without** end-to-end encryption (which is also what
  the rest of this bridge assumes).

## Outgoing calls (the bot calls *you*)

The same `call` config also lets a bot **place** the call:

- **HTTP** `POST /call` with the bot's API key — body:
  `{"room_id": "!…"(optional, default the bot's room), "note": "text spoken when picked up", "ring_seconds": 5..300, "invite": ["@user:domain", …] (default: every other room member)}`
- **MCP tool** `place_call(room="", bot="", note="", ring_seconds=30)` — so a
  trigger action's agent (or a Grafana alert behind it) can dial you.

What happens: the bot publishes its *own* call membership (legacy MSC3401
session shape — empty `call_id`, which is the SFU slot current clients use)
**in exactly the shape Element X creates for its own calls**: the
`foci_preferred` entries must carry the `"type": "livekit"` discriminant
and `livekit_alias` — rust-sdk parses focuses through a `type`-tagged enum
and silently ignores entries (and therefore the whole membership, and the
notification that references it) without it. Then it sends a
`org.matrix.msc4075.rtc.notification` **room event** (MSC4075: mentions the
room, `m.reference` to the membership event, 30 s lifetime — deliberately
without `slot_id`/sticky key, matching what Element X itself sends), plus
the older MSC4184 `m.call.notify` to-device event (focus entries need the
`"type": "livekit"` discriminant there too). Your Element/Element X shows
an incoming call; once you pick up the bot speaks the `note` (else the
`greeting`) and the normal listen/answer pipeline takes over. If nobody
picks up within `ring_seconds` the bot hangs up and posts
`no_answer_message` to the room (both are bots.json `call` keys).
`call_message` additionally posts a visible timeline note with a **call
link** when the bot calls out — the reliable fallback: to-device ringing
only reaches *running* clients, there is no push for closed apps yet (that
is Sygnal territory / MSC4184 push, not in Synapse 1.163). Clients that
predate MSC4143 *slot* events show the slot state event as a "Custom
event" tile and never consult it — set `call.ring_slot` to `false` to stop
publishing it (current receivers demand an open slot, so leave it `true`
once your clients are up to date). `GET /health` marks sessions
`outgoing`/`answered`.

    curl -X POST http://localhost:8080/call -H "X-API-Key: $BOT_KEY" \
      -H "Content-Type: application/json" \
      -d '{"note": "Deploy ist durch.", "ring_seconds": 60}'

`python3 _call_out_test.py` runs both sides without Element: the script
joins the SFU as a fake callee (with its **own** LiveKit identity — the
legacy `/sfu/get` token carries `userId:deviceId`, and LiveKit makes two
same-identity participants invisible to each other, which is why this
matters in scripts, never with real clients), records what the bot
speaks, asks a question and transcribes the answer.

## API

Auth header for every request: `X-API-Key: <api_key of the bot>` (or
`Authorization: Bearer <key>`).

### `POST /webhook` — send a message

```sh
curl -X POST http://localhost:8080/webhook \
  -H "X-API-Key: $GRAFANA_KEY" \
  -H "Content-Type: application/json" \
  -d '{"text": "High CPU on web-1"}'
```

| field     | required | description                                              |
|-----------|----------|----------------------------------------------------------|
| `text`    | yes      | plain-text message (alias: `msg`)                        |
| `msgtype` | no       | `m.text` (default) or `m.notice`                         |
| `html`    | no       | optional HTML body (rendered as `formatted_body`)        |
| `room_id` | no       | send to another room instead of the bot's default        |

Response: `{"ok": true, "bot": "grafana_bot", "room": "!...:domain", "event_id": "$..."}`

### `GET /me` — which bot is this key?

With an API key: `{"bot": "grafana_bot", "user": "@grafana_bot:...", "room": "..."}`.
Useful to check which key you're holding.

### `GET /rooms` — rooms the bot is in

With the bot's API key: `{"bot": "...", "rooms": [{"room_id": "!...:domain", "name": "..."}]}`.

### `GET /rooms/<room_id>/messages` — read a room

Most recent room messages (default `?limit=50`, max `100`), oldest first:

```json
{"bot": "grafana_bot", "room": "!...:domain", "messages": [
  {"event_id": "$...", "sender": "@grafana_bot:...", "msgtype": "m.text",
   "body": "High CPU on web-1", "ts": 1790723107085}
]}
```

### `GET /health` — no auth

Service status plus per-bot state (`connected`, `room`).

## MCP server (optional)

The same bot model is exposed as an MCP server (`mcp_server.py`) with seven
tools — `list_bots`, `list_rooms`, `read_messages`, `send_message`, `react`,
`wait_for_reply`, `place_call` — so an
AI assistant can read from and send to your Matrix rooms. `react(event_id,
key, room)` adds an emoji reaction to a specific message (e.g. `key="✅"`),
using the `event_id` returned by `read_messages`. It talks to the
homeserver **directly**, so the HTTP server does not need to be running —
*except* `wait_for_reply`, which blocks on a message and is served by
`server.py` (which owns the triggers); see "Waiting for a reply" above.
Same config (`.env` + `bots.json`); optional `MCP_BOT` env sets the default
bot for tool calls without a `bot` argument.

```sh
pip install -r requirements-mcp.txt     # adds the 'mcp' package
python3 mcp_server.py                   # stdio MCP server (for manual inspection)
```

Register with OpenCode (global = available in every project):

```sh
opencode mcp add matrix --global -- python3 /path/to/MatrixWebhooker/mcp_server.py
opencode mcp list                       # ✓ matrix  connected
```

After that, in any session you can just ask: *“list the rooms the grafana bot
is in”*, *“read the last 20 messages of the Grafana Alerts room”*, *“tell
webhook_bot that the deploy is done”*. Generic MCP client config (Claude
Desktop & friends):

```json
{ "mcpServers": { "matrix": {
    "command": "python3",
    "args": ["/path/to/MatrixWebhooker/mcp_server.py"] } } }
```

## Notes & limitations

- **The room has to be unencrypted for a bot to read it.** Decryption itself
  is implemented (`crypto.py`: Olm sessions, Megolm import, room-key
  requests) — but a key request is only answered by a client that *trusts*
  the bot's device, and Element does not share room keys with unverified
  devices at all. An encrypted room therefore stays unreadable: the watcher
  logs `no megolm session … (room key never shared yet)`, sends key
  requests and gives up — no trigger ever fires. **Element encrypts group
  DMs automatically**, so invite the bot into a *normal* room instead (let
  the bot create it: then it holds the power levels and encryption stays
  off, which also keeps the room fixable later).
- If a bot isn't in the room but has a pending invitation, it auto-joins.
- Access tokens are cached per bot (state volume/file); on a 401 the bot
  re-logs in and retries once.
- A bot that runs from more than one place (container + MCP server) caches a
  separate token/login per place — that's one Matrix device each, both stay
  valid in parallel.

## License

GPL-3.0-only — see [LICENSE](LICENSE).
