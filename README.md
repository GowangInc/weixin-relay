# weixin-relay

A single-process personal WeChat assistant: send links, get the video; send
text, get an answer from your own coding agent; send a voice note, get heard.

```
WeChat ⇄ iLink bot API ⇄ relay (poll → work → deliver) ⇄ omp (Astra turn)
                                              ⇄ yt-dlp / Instagram CDN
```

Built after deliberately deleting ~2.5k lines of safeguards from an earlier
design: no held-message flows, no cutover state machines, no request-mode
taxonomy, no soundtrack classification. What survived is the small set of
invariants that make a messaging relay trustworthy:

- **Owner-only inbound** — messages from anyone else are dropped at the poll.
- **Receipt-acknowledged sends** — an outbox row is marked `sending` *before*
  the API call; only an exact acknowledgement advances it.
- **Terminal unknown** — an ambiguous submission outcome (crash, unclear API
  result) is *terminal*: it is never blindly replayed. Captions never follow
  a file whose delivery is unresolved.
- **Committed replay-safe cursor** — the poll position commits atomically
  with ingested messages; a crash can reprocess nothing twice.
- **Atomic staging** — reply rows are staged inside one transaction.

## What it does

| You send | It does |
| --- | --- |
| an Instagram / YouTube / Facebook link | downloads the media (no soundtrack gate — the downloaded copy decides: no audio track or unplayable is reported honestly), sends the file, then one caption line (handle + description) |
| any other text | one turn of your coding agent (`omp`) with session continuity — sessions auto-rotate after 6 h idle, on detected topic changes, or `/new` |
| a voice note | one agent turn with the audio attached natively; if that fails, a read-only transcription hop to a GPU host via `VOICE_HOST` (**never** a second agent turn — a failed turn may have already acted) |
| `/remind in 30m take cookies out` · `/remind daily 9:00 meds` · `/remind tomorrow 9:30 call back` | a real scheduler; reminders arrive as proactive messages, daily ones re-arm |
| `/send ~/path/file.pdf` | sends any document/image/audio/video (≤ 20 MiB, type-checked) from the host |
| `/bg <task>` | runs the task as a detached agent turn (own session, survives relay restarts) and messages you the result when it finishes |
| `/push <host>` | copies the live conversation into another machine's agent-session store so you can resume it in a terminal UI there (targets via `RELAY_PUSH_HOSTS`) |
| `/tab` | opens the conversation as a **live Tern pane** on the relay host: the pane runs the agent in RPC mode with a private bridge extension, so WeChat replies render in the tab in real time while you keep typing from the phone |

One-writer discipline for shared sessions: before resuming, the relay checks
`omp session lease`; if a Tern pane holds the conversation, the relay
continues in a fresh session instead of clobbering it.

## Layout

```
relay.py            poll → work → deliver loop, commands, scheduler, jobs
ilink.py            WeChat iLink bot API client (direct TLS, no proxies/cookies/retries)
media_v1.py         metadata child + CDN fetch, 3-attempt transient retry
media_links.py      link parsing, download, encode verification, captions
attachments.py      voice decode (pilk), image/doc extraction, media conversion
voice.py            voice bridge: wav streamed over SSH stdin to a GPU host
bridge.ts          Tern-pane bridge extension (RPC session ↔ relay unix socket)
gpu-transcribe.py  faster-whisper (large-v3-turbo) transcription script
context_policy.py   screening helpers
weixin-relay.service    systemd user unit
test_relay.py       49 offline tests (socket fail-closed; no live traffic)
```

## Setup

1. Get a WeChat iLink bot token and your owner ID; put the token in a
   0600 `.env` next to `relay.py` as `ILINK_BOT_TOKEN=…`.
2. Seed the state (the cursor prevents replaying old messages):

   ```sh
   RELAY_STATE=~/.local/state/weixin-relay python3 -B relay.py init 'OWNER_ID' 'CURSOR'
   ```

3. Install the unit (it carries the proxy environment the media lane needs —
   without it every CDN fetch fails while interactive shells work), then:

   ```sh
   systemctl --user enable --now weixin-relay.service
   ```

4. Optional extras, configured through the unit environment (defaults are
   neutral names — set `VOICE_HOST` and `RELAY_PUSH_HOSTS` to your machines):
   - Voice bridge: install `pilk` for SILK decoding; on the GPU host run
     `gpu-transcribe.py`'s expectations — faster-whisper with a pinned local
     model, no network at runtime (`HF_HUB_OFFLINE=1`).
   - Live Tern pane (`/tab`): Tern installed on the relay host and a Tern
     window running there; `bridge.ts` is loaded as a trusted extension.

## Tests

```sh
python3 -B -m unittest test_relay
```

All tests are offline and synthetic: every media test class patches
`socket.socket.connect` to fail closed on real addresses, and downloader
lookup is mocked, so the suite never touches the network.

## Honest limits

- Instagram serves licensed-music reels **without the audio stream** to
  logged-out viewers on every route; those download and truthfully report
  "no audio track". Sound for such posts requires an authenticated session
  (cookies) — deliberately not wired.
- A send that crashes exactly between submission and acknowledgement is
  unknowable from this side; the row is terminal `unknown` and stays in the
  outbox for manual resolution rather than risking a duplicate.
- The `omp` brain runs with `--approval-mode yolo` in the relay owner's home
  directory — this is a personal tool for a host you control, not a
  multi-tenant service.
