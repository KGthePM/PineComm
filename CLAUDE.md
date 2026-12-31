# PineComm — walkie-talkie radio (v2.38)

Hold-to-talk voice web app (iPhone-first): voice in → Hermie brain → streamed reply.
Tailnet-only. Never funnel it; never expose ports.

## Architecture
- `server.py` — stdlib `ThreadingHTTPServer` on 127.0.0.1:8790 (no frameworks).
  Served externally via `tailscale serve --https=8447` → 127.0.0.1:8790.
- `index.html` — single-file page, near-black metal; green = Hermie/ready, red = mic live or error, amber = thinking,
  blue + flashing = Hermie is waiting on an answer (v2.19; keep it under 3 flashes a second).
  The talk pad (v2.15) is a canvas that only *reads* `holding`/`busy`/`speakAudio`/`serverPhase`: never let drawing
  code drive recording. Fonts are inlined, no outside requests. Server injects `__TOKEN__`
  at startup: **any edit to server.py or index.html is dead until
  `systemctl --user restart pinecomm`.** After restart, grep the served page
  for the version stamp (in `id="ver">`) to confirm it went live.
- `.venv/` — uv venv on /usr/bin/python3 (3.12). Needs faster-whisper + edge-tts.
- `replies.json` — last 200 turns `{id, ts, transcript, reply}`, plus `error`
  (and `partial`) when a turn failed; server is the
  source of truth, pages sync via `GET /replies?since=<ts>`.
- `conversation.json` (v2.13) — the current conversation sent to the brain. Ends after 2h quiet
  or 24 turns; the next one opens with a recap of the last 6 turns (48h max) from `replies.json`.
  Saying "fresh start" / "new topic" drops it with no recap. Older facts live in Hermes's
  long-term memory (Hindsight), shared with Telegram: don't build a second store here.
- Questions back (v2.17): a reply whose last two sentences hold a "?" (`_asks`) stores that question as `asking` in `conversation.json` ("" when none). The
  question ends the turn and the answer is the next turn: never hold a turn open for it, that blocks the slot. While open, the
  conversation lasts 24h/36 turns in both memory modes, `/status` and `done` carry `asking` (blue `#ask` card, 2h),
  and /say accepts one-word answers and ends the question with "Run me again to answer." (dropped with hands-free, below).
  The page chimes after any read-aloud, then reminds once after 25s (own turns only, follows Sound on/off). A failed turn leaves the question open. The asking rule itself is in the prompt.
- `memory_mode.txt` (v2.14) — `quick` or `deep` (default), set by the page switch, `POST /memory`
  or by saying "quick/deep memory". Quick: current conversation only. Deep: also the recap, plus
  a Hindsight search for each message of 4+ words (~4s, 7s cap, skipped if it's down).
  The search uses budget `low`, sized in Hindsight's own bank config, not in this repo:
  `PATCH 127.0.0.1:9177/v1/default/banks/hermes/config {"updates":{"recall_budget_fixed_low":15}}`
  (its default of 100 is several times slower). `HINDSIGHT_API_RERANKER_LOCAL_BUCKET_BATCHING=true` in
  `~/.hindsight/profiles/hermes.env` halves every search, Telegram included. Telegram uses `mid`, which is untouched.
- `config.env` / `prompt.txt` — private settings and system prompt, both gitignored, read at startup
  (`config.env.example` lists the settings; without `prompt.txt`, `DEFAULT_PROMPT` in server.py is used).
  This repo is public: names, hostnames, IPs and chat ids go in these files or `CLAUDE.local.md`, never in tracked ones.
- Local model (v2.27): the page's Hermie/Local button sends `X-Pinecomm-Brain: local` (`/ask` also takes `brain=local`) and `chat_stream` asks Ollama
  (`PINECOMM_LOCAL_BASE`) with `LOCAL_SYSTEM` and the last 12 messages. Manual, per device, no tools; never switch to it automatically.
  It needs `"reasoning_effort": "none"`: Ollama ignores `"think": false` on `/v1`, and the answer comes back empty after ~40s.
  Its turns join the same conversation and get `brain: "local"` in `replies.json`. `GET /local` lists the installed models; the button stays hidden if there are none.
- Local model picker (v2.28): `_KNOWN_LOCAL` in server.py is the list (first = default); `PINECOMM_LOCAL_MODEL` replaces it (one model, or several with commas).
  Saved per device, sent as `X-Pinecomm-Local-Model` (`/ask`: `model=`); one that isn't listed and installed falls back to the default. While Local is on, the
  picker takes the memory switch's place. Test a model on safety questions before listing it: `qwen3.5:2b`, the v2.27 default, said to go on the roof in a tornado.
  The safety facts in `LOCAL_SYSTEM` are there because every model got some wrong from memory (generator in a closed garage): keep them, and retest after changing them.
- Startup (v2.22): `serve()` binds first (port taken = one line, exit 2), then makes the token, prunes `media/` and starts two
  threads: `check_assistant()` logs one line, and the speech model loads (`PINECOMM_WHISPER_WARM=0` turns that off,
  `PINECOMM_WHISPER_MODEL` picks the model). Importing server.py must stay free of side effects: put startup work in `serve()`.
  `check_assistant()` lists `/v1/models`. Never test the assistant with a chat completion: it runs a real turn.
- PIN lock (v2.31, optional): `server.py set-pin` / `clear-pin` write `pin.json` (salted PBKDF2) and need no restart. With it, `/` and `/guide`
  serve `lock.html` (keypad, no token, no polling; the server adds the version and index.html's fonts) until `POST /unlock` sets the `pc_s` cookie.
  Any new page that contains the token must go out through `_send_page`. Typed once per device: the cookie lasts a year from the last page load,
  `sessions.json` keeps its sha256 and is tied to the PIN's salt, so only `set-pin`, `clear-pin` or deleting cookies ends it. Never put the keypad over a page
  that is already open. 5 wrong PINs stop unlocking for 5 min, doubling up to a day, for everybody (all requests come from 127.0.0.1); unlocked devices carry on,
  and `set-pin` resets it. Token checks (Shortcut, API) are unchanged. `new-token` replaces `token.txt`: restart, reload pages, copy the Shortcut links again.
  Cookies are shared by every app on this hostname whatever its port: keep parsing them by hand, `http.cookies` drops all of them if one is malformed.
- `token.txt` — auth token; all mutating endpoints use `X-Pinecomm-Token` header.

## Key commands
```sh
systemctl --user restart pinecomm          # REQUIRED after any file edit
systemctl --user status pinecomm
journalctl --user -u pinecomm -o cat       # request log + errors
curl -s http://127.0.0.1:8790/health
.venv/bin/python server.py doctor         # checks everything, says how to fix it
curl -sk --resolve <host>:8447:<tailnet-ip> \
  https://<host>:8447/health   # box can't reach its own ts.net name
```

## Several computers (channels)
One PineComm (the hub) talks to the assistants on others (members) by forwarding to their whole PineComm. Conversation, log, busy slot and open
question stay on the member. Not done yet: Siri picking a channel.
- Member: `server.py pair` prints a one-time code (10 min, 5 tries, hash in `pair_code.json`); `POST /hub/pair {"code","hub"}` trades it for a key, kept as a
  hash in `hub_keys.json`. `X-Pinecomm-Hub: <key>` works in place of the token only on `HUB_PATHS`, through `_allowed()`/`_from_hub()`. `unpair` or `POST /hub/unpair` revokes.
  `GET /hub/whoami` gives name, box, version. A `/next` with a hub key must never create the `say_*.flag` files; `X-Pinecomm-Loop: 1` on `/say` stands in for `say_loop.flag`.
- Hub: `server.py add-box ADDRESS CODE [NAME]`, `boxes`, `remove-box N`. `members.json` holds the keys in plain text (0600); ids start at 2, channel 1 is this computer.
  Pairing the same address again keeps its id. NAME is the hub's own label and wins over the member's `PINECOMM_CHANNEL_NAME`.
- `_box_request` connects to the member's tailnet IP (from `tailscale status`) with its ts.net name for the certificate, because the hub may not resolve ts.net names.
- Hub routes (v2.33), page token: `GET /channels` (all channels, 3s cache), `POST /hub/members {"address","code","name"}` (pair from the page), and `/ch/<id>/` +
  `status`, `replies`, `local`, `memory`, `text`, `push`, `media`. `GET /ch/<id>/media/<file>` needs no token, like `/media/`. Channel 1 keeps the plain paths.
  `/ch/<id>/push` transcribes here, then sends text to the member even if the phone has left. `_sending` marks the channel busy until the member has it: always release it in `finally`.
  Never send a turn twice. A member that is off or refuses our key gives 502 with a sentence the page shows as it is.
- Page (v2.34): `cur` is the channel, `chPath()` every call's path, `chKey()` every per-channel storage key (id + `uid`, because a new box can get an old number; channel 1 keeps the old keys).
  Anything that waits on the network and then touches the log or the status must note `cur` first and check `isCur()` after. `switchTo()` never stops a turn: it marks it `gone`, the
  message still goes to its own channel, and the answer comes with that channel's next sync. Names from other computers go in with `textContent` only.
  The Hermie/Local button (v2.38) works on every channel with that computer's own models: `/ch/<id>/local` lists them, `_ch_send` passes the choice on, and
  the choice is saved per channel (`loadBrain()` on a switch). A member older than v2.38 refuses `/local`, so the button stays hidden there. With one channel there is no pill; Settings, or tapping the version number, opens the same panel for pairing.
- Settings on the page (v2.35): `GET /setup`, `POST /setup/pin {"pin","current"}` (empty `pin` removes it), `/setup/code`, `/setup/forget {"id"}`, `/hub/members` and
  `/hub/members/remove {"id"}`. All go through `_owner()`: with a PIN set they need its cookie as well as the token, since devices from before the PIN still have the token.
  Anything a user has to set up belongs here, not only in a terminal command. `#nopin` reminds once per device. `install.sh` asks for a PIN too (`setup_pin`, not with `--yes`).
- Open dialogs with `openSheet()` and close on an outside tap with `tapOut()`, or a double tap closes what it just opened. The update panel is inline on purpose:
  as a bottom sheet over a dimmed page it was missed.

## Install and ops
- `install.sh` (Linux): install or repair by default, `--update`, `--uninstall`, `--reconfigure`; `--help` lists the rest. Named functions
  run in order from `STEPS`; everything up to `check_share` only looks, so a new step that changes things goes after it. It reuses
  server.py (`ours`, `check_result`) for ports, Tailscale and the assistant, so fix those there.
- **Never overwrite** `config.env`, `token.txt`, `pin.json`, `sessions.json`, `hub_keys.json`, `members.json`, `prompt.txt`, `replies.json`, `conversation.json`, `memory_mode.txt`, `media/` or the
  flag files. Only `--reconfigure` and the retry prompt change `config.env`, after copying it to `config.env.bak`. Never use `tailscale funnel`.
- Update button (v2.30): `GET /update` (token; `?force=1` from the refresh button) does a `git fetch` at most every 6h and returns `latest`,
  `notes` (commit titles, so write them for users) and `blocked`; `POST /update` runs `install.sh --update` through `systemd-run`, because a child of
  this service would be killed by its restart. It holds the turn slot meanwhile. Output goes to `update.log`, whose last paragraph is
  the error shown on the page. `go_back` returns to the old commit if the new one doesn't install or start. Every push to main reaches users
  through this button, so bump the stamp and test first.
- Doctor (v2.23): `.venv/bin/python server.py doctor [--json] [--quick]`, exit 1 if anything failed. To add a check, write
  `_check_x(quick)` returning `(status, message, fix)` and list it in `CHECKS`. Checks only read, and never print the key or token.
  `PINECOMM_DOCTOR_SKIP=service,tailscale` leaves checks out. New subcommands go in `COMMANDS`.
- A terminal opened by Hermes exports `PYTHONPATH`, which breaks this venv's numpy: `unset PYTHONPATH` before running things by hand.
- Testing: `python3 tests/fake_api.py --port 9642 --key test` is a stand-in assistant. Use a copy of the repo with an empty `HOME` and its
  own `PINECOMM_PORT`, or a clean container with `./install.sh --yes --no-service --no-tailscale --api-base http://127.0.0.1:9642`.
  Never test against the live files. Lint: `docker run --rm -v "$PWD:/mnt:ro" koalaman/shellcheck:stable install.sh`.

## Endpoints
- `POST /push` — audio upload → whisper → streamed SSE reply (transcript/ack/delta/done/error)
- `POST /text` — plain text, same streamed flow; `POST /media` — attachments
- `POST /ask` or `GET /ask?text=...&token=...` — **async**: returns `{"id"}` instantly
- `GET /reply?id=...&wait=25&token=...` — long-poll an /ask job (max 30s hold);
  `{"status":"pending"}` or `{"status":"done","reply":"..."}` (errors come back as done)
- `GET /say?token=...&text=...` (v2.9) — what the Shortcut uses now (`/guide`): holds
  up to 25s and returns plain speakable text. Slower answers: run again, say "answer".
  Speaks only the text after the last tool call (`TurnJob.spoken`), not work notes.
  A single word is never sent to the brain (likely a sentence cut by a missing URL Encode), unless Hermie just asked something.
- `GET /next?token=...` (v2.11) — called by the Shortcut's Repeat (10x) after /say: the
  answer, a spoken update every ~10s, or a space once done. The first call creates
  `say_loop.flag`, which makes /say return within ~4s; delete the flag if the Repeat is removed.
  An answer the phone hung up on is offered again on silence or a similar question (10 min).
- Hands-free answers (v2.21): the link is `/next?token=...&talk=1`. After a question has been delivered, the next `talk=1`
  call returns "Your turn" once, and the Shortcut's If (contains `Your turn`) runs the Shortcut again to listen. The first such call
  creates `say_talk.flag`, which drops "Run me again to answer." except on the 10th repeat, when no call is left to say "Your turn".
  To undo: put the old link back, remove the If, delete the flag. Don't reword "Your turn" without changing the guide and the Shortcut.
- Old Shortcut loop contract (v2.6, still works): /ask 400 (empty) and 409 (busy) also carry an `id`
  with a speakable reply; every /reply body has `reply`; `bye` is present ONLY when
  the conversation should end (sign-off phrase, silence, unknown id).
  Build guide: `GET /guide` (`shortcut-guide.html`, `__TOKEN__` and `__BASE_URL__` injected per request).
- `POST /stop {"id"}` (v2.36) — stops the running turn if it's that one (no id: whatever is running), returns `{"stopped": bool}`. `stop_turn` shuts the socket to the
  model, which makes Hermes and Ollama drop the work (Ollama finishes its current prompt chunk first, ~10s), and the TurnJob then ends as usual: never free the slot from
  anywhere else. Any new call to a model inside a turn must go through `_open_stoppable`. The turn is saved with `stopped: true`, isn't an error, and stays out of the recap.
  The page picks the turn's id itself (`X-Pinecomm-Turn`), so it can stop one that is still being transcribed. `/ch/<id>/stop` holds back a message that hasn't left the hub, else asks the member.
- `GET /status` — busy state from the in-flight TurnJob (`busy/started/elapsed/phase`) + `memory` + `asking`
- `GET /replies?since=` — sync missed turns; `GET /manifest.json` — PWA manifest
- Busy gate: /push, /text and /ask return 409 while a turn is in flight. Take the slot
  with `_claim_slot` BEFORE transcribing, then hand it to a TurnJob or release it.
- 403 on any bad/missing token. Always drain request bodies (keep-alive corruption).

## Hard-won gotchas
- iOS suspends backgrounded pages hard: JS stops, SSE dies. Long brain calls
  MUST run server-side to completion (TurnJob pattern) — never tie work to the
  client connection.
- The brain call runs in a `TurnJob` thread that always finishes and records.
  It must always call `_release_slot` (in `finally`) or the
  server reports busy forever.
- Hermes derives the session id from system prompt + first user message, and long-term recall
  (~6s, but a turn waits only 3s) lands on the NEXT turn of the same session. Never trim the
  conversation from the front or change its system prompt mid-way: recall silently stops working.
- Never tag or prefix messages sent to the brain: Hermes searches memory with the raw text, and the
  old `[PineComm walkie-talkie]` tag made every recall come back about PineComm itself.
- The brain stream carries named SSE events (`approval.request`, `hermes.status`) that are not
  answer text: only unnamed events are parsed as deltas.
- No sound effect once the mic is open: it would be recorded and transcribed.
- iOS home-screen apps can report their height minus the status bar (dead band at the bottom): `fitHeight` sets `--app-h`.
- The page matches synced turns by `id`, never by text: repeated phrases collide.
- First token flips TurnJob phase `thinking`→`responding` (drives UI + /status).
- `ack` ("On it…", v2.8) fires on the first `hermes.tool.progress` event or after
  `ACK_AFTER_S` of silence. It is page-only: never put it in `job.reply` or replies.json.
- Auto-speak (v2.16, off by default, saved per device in `localStorage`): the page reads its own turns' answers aloud
  (`spoken` from the `done` event, or from /replies if the stream dropped, 10 min max), plus "On it" and a note every 20s of silence.
  iOS only allows sound without a touch on an `Audio` element already played in one: keep the single
  shared `player` and `unlockPlayer`. `start()` must stop speech first, or the mic records it.
- Voice picker (v2.26): `VOICES` in server.py is the only list (first = default), injected into the page as `__VOICES__`; `/speak` takes a
  `voice` key and falls back to the default. Saved per device in `localStorage`. Page read-aloud only: Siri and Telegram have their own voices.
  Previews use the shared `player` too.
- The page aborts after 40s without bytes, so the relay must keep sending `: ping`.
- iOS Shortcuts: Get-Contents-of-URL flipped Method POST→GET unpredictably, so
  /ask accepts both; it also can't hold long connections (hence async /ask).
- iOS Shortcuts cuts a URL at the first space: dictated text MUST go through the
  URL Encode action, or the rest of the text and the token vanish (403).
- The box cannot reach its own ts.net name — test with `curl --resolve` to the
  tailnet IP (<tailnet-ip>).
- `_model_lock` (loading) and `_whisper_lock` (using) are two locks on purpose. In v2.34-v2.36 they shared a name, and every voice message hung forever in `decoding`.
  Tests that replace `transcribe` can't see that: send one real recording to `/push` before every release (an mp3 from `/speak` will do).
- Whisper mishears names: add them to `PINECOMM_HOTWORDS` in `config.env`.
- Never put new files in `media/` — a 30-day prune wipes it at startup.
- House style: bump the version stamp (`id="ver">vX.Y`) on any UI change;
  `py_compile server.py` before restart; verify live with curl after restart.
