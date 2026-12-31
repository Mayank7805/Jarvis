# Jarvis — Final Report (2026-11-20)

The starting point is described in `AUDIT.md`. Commits on `main` after `6dd36b5`:
`ad698f5` audit → `a6e9b36` backend rebuild → `386892d` tests → `e4be164` latency →
`bc4c87a` HUD/supervisor/launcher → `3c790a4` docs/fixes → `5cd0a26` launcher/news fixes.

## Status at a glance

| Requirement | Status |
|---|---|
| Tests pass | ✅ **174 passed** (`venv\Scripts\python -m pytest`) |
| 10-minute soak, no unhandled exceptions | ✅ 602 s, 47 commands, **0 request errors, 0 restarts, 0 ERROR/Traceback lines** in `jarvis.log` (only handled Gemini 429/503 failovers) |
| `launch_jarvis.bat` starts everything | ✅ Verified in two runs: (1) started the supervised backend, which reached `/health ok`; (2) with the backend already up, built and opened the HUD, and the HUD connected (`ws_clients: 1`). It found and fixed a real launcher bug along the way. |
| Wake → first word < 2.5 s | ⚠️ **Partly.** Measured 2.37 s and 2.85 s when Gemini is responsive, and 5.8 s on turns where Google's API was slow. Local stages are fast (below); the variable part is Gemini. |

## What was built

**Fixes from your list**
- **Gemini models:** a config-driven chain (`llm.gemini_models`, `llm.vision_models`) with a 12 s timeout.
  404 drops the model for the session, 429/5xx puts it on a short cooldown, SDK retries are off
  (fail fast), the fastest healthy model is tried first, and all models are probed in parallel at
  startup. The old `gemini-2.0-flash` returns 404 and is skipped automatically.
- **Screen reading:** "read my screen", "solve the question on screen" and "screen pe kya hai" now
  send a downscaled JPEG to Gemini Vision. Answers are ≤ 2 sentences ("explain in detail" allows ≤ 6).
- **Compound commands:** planned as ordered steps by a local regex planner (offline, instant),
  with a Gemini JSON planner as fallback. "open notepad and type hello" runs `open_app` →
  `new_document` → `type_text`.
- **Notes:** separate read / write / clear intents, whole-word matching ("notepad" is no longer a note).
- **Volume:** all pycaw calls run on one COM thread; media keys are the fallback.
- **Mic:** auto-calibrated threshold (median ambient × multiplier). A shared audio state stops all
  listening while Jarvis speaks, plus an echo guard (`audio.echo_guard_ms`). Wake, clap and silence
  thresholds are configurable. There's also a no-speech timeout and device retry.
- **Conversation history:** kept across turns and wake sessions (fixes the duplicated user turn);
  resets after 15 min idle or on "reset".
- **World Monitor:** the YouTube embed (error 153) is replaced by news thumbnails.
- **RAM:**
  - torch / sentence-transformers removed by switching to ONNX MiniLM (vectors identical, verified),
    with fast embeddings (4 ms instead of 300–800 ms).
  - One shared Gemini client and one shared embedder; Ollama is lazy with `keep_alive` 2 min.
  - The indexer runs without the ONNX memory arena (measured retained growth 454 → 315 MB).
- **Latency logging:** `data/logs/timings.log`, one line per turn with per-stage times.

**Build items**
1. **World Dashboard:**
   - Headline cards with images, dark Leaflet map with markers (Esri keyless tiles; CARTO now needs a
     key), NIFTY/SENSEX/BTC sparklines, sports, weather and ticker.
   - "Tell me more about the second news" gives a Gemini summary and expands the card; "close" returns.
   - Each widget fails independently (error boundaries plus "unavailable" states).
2. **Skills:**
   - Gmail via IMAP/SMTP: summarize, draft (saved to Gmail Drafts), send only after confirmation.
   - Google Calendar via OAuth REST: today/tomorrow schedule, add event after confirmation.
   - Semantic file search over configured folders; OneDrive cloud-only files are skipped.
   - Dev tools: git status, open project in VS Code, start a project server.
   - Message drafting (copied to clipboard, never sent).
   - Music via yt-dlp + VLC streaming, ducked while Jarvis speaks.
   - Reliable typing: Unicode via clipboard paste, never into the HUD, new-document guard.
3. **Agent v2:** a JSON-schema tool registry with 41 tools at **safe / confirm / blocked** levels.
   - `run_shell` / `run_python` are blocked; all model-generated `exec` was removed.
   - The executor retries flaky tools, re-plans once via Gemini, refuses to type if the target
     window can't be verified, and pauses for spoken "yes/no" (English and Hindi/Hinglish).
   - Every call is logged to `tools.jsonl`, and you get a one-sentence report.
4. **Proactive:**
   - Once-a-day briefing (weather, calendar, unread mail).
   - Battery, RAM (names the top process) and CPU alerts with per-type cooldowns, plus break reminders.
     Idle time counts as a break.
   - Coding mode: minimal HUD, non-critical alerts become banners only.
   - Never interrupts a conversation; stale alerts are dropped.
   - Routine learning: a command repeated on ≥ 3 days at the same hour becomes a suggestion (ChromaDB).
5. **HUD:**
   - Boot sequence and a state-aware orb (incl. understanding/offline states).
   - Live streaming transcript, stacked alert banners and error toasts, typed command bar.
   - Listen button; click the orb or press Esc to stop speech.
   - Context card for music, screenshot, timer, draft and files.
   - Voice UI modes (dark/minimal/normal/hidden) and tray (show/minimal/hide/reload/quit).
   - Ctrl+Shift+J, falling back to Ctrl+Alt+J if another app owns it.
   - Single instance, auto-reconnect with backoff and heartbeat, renderer crash auto-reload.
6. **Hardening:**
   - Rotating logs (`data/logs/*`) and a `/health` endpoint.
   - Pydantic config validation that names the bad key and exits with code 2 (no restart loop).
   - `supervisor.py` restarts the backend on crash or hang (verified by killing it: back in 2 s, healthy at 24 s).
   - Single `launch_jarvis.bat`; the server is now bound to 127.0.0.1.
7. **Docs and cleanup:**
   - README: architecture diagram, setup, demo script, troubleshooting. Plus `docs/MANUAL_TEST.md`,
     `requirements.txt` (each dependency explained) and `.env.example`.
   - Removed: old exec-based agent, duplicate skills, unused UI components, `electron-builder`,
     `launch_jarvis.ps1`.
   - `.env` is gitignored, and personal data (ChromaDB memory, notes, screenshots) is now untracked too.

**New dependencies (all small):** `python-vlc` (music independent of TTS), `pypdf` (PDF search),
`google-auth-oauthlib` (one-time Calendar consent), `pytest`. Removed: torch / sentence-transformers
usage and `electron-builder`.

## Verified by running it (evidence)

| What | Result |
|---|---|
| Gemini chain live | 404 / 429 / 503 / timeouts all failed over to the next model during runs and the soak |
| Voice pipeline with synthesized speech | STT 0.30–0.38 s; TTS first audio 1.1–1.3 s (was ≈1.9 s before streaming playback); Gemini first sentence 0.7–1.2 s normally, 4 s+ under load |
| STT model choice | `tiny.en` 0.5 s with 8 threads. Multilingual `base` was 3× slower and wrote Hindi in **Urdu script**, so `tiny.en` stays. It writes Hindi as Roman script ("Bharat ki rajdhani…"). A Hinglish prompt fixed "Yarmachay egg jokes now" → "Yaj mujhe ek joke sunao". |
| Languages | English, Hinglish and Devanagari Hindi replies all came back in the same language |
| Follow-ups | "and its population?" / "who discovered it first?" resolved from history |
| Vision | A synthetic maths question was answered correctly ("60 km/h") via the fallback chain |
| Volume | 4 concurrent threads, pycaw get/set with no COM errors (set to the current level, nothing audible changed) |
| HUD | Off-screen renders checked: idle HUD, transcript + agent step, full dashboard, expanded story card with Gemini summary |
| File search | 3,000 files indexed; "ML notes" → the two ML PDFs; "jarvis wake word" → `wake_word.py` |
| Memory | Steady 550 MB after startup; 745 MB after the first full file index (session-release fix added afterwards, not re-measured). Embeddings 4 ms. |

## Needs your manual testing (`docs/MANUAL_TEST.md`)

The real microphone and wake word, clap thresholds in your room, echo behaviour on your speakers,
and the audible seam in the streamed first sentence. Also the live "open notepad and type": its
logic is unit-tested and the new-document guard is in place, but I didn't re-run it on your
desktop after the first attempt (see below). Brightness, music playback, power actions, and
proactive alerts in real use.

## Needs credentials from you

- **Gmail:** the current `GMAIL_APP_PASSWORD` is **rejected by Google** (`AUTHENTICATIONFAILED`,
  and it is 8 characters; app passwords are 16). Create one at
  https://myaccount.google.com/apppasswords. Optionally add `data/contacts.json`.
- **Google Calendar:** put an OAuth *Desktop* client at `data/google/credentials.json`, then run
  `venv\Scripts\python -m skills.google_calendar --auth`.
- **Gemini quota:** `gemini-2.5-flash` hit its free-tier daily quota during my testing, so today
  Jarvis is using the lite models. It resets daily; a paid key removes this as a latency source.

## Things you should know

- **Incident during testing:** my first live "open notepad and type" test typed into Windows 11
  Notepad, which had restored your `pg_hba.conf` tab and was showing its Settings page. I checked
  Notepad's saved tab state: the text did **not** land in `pg_hba.conf`, and I minimized Notepad
  again. This is why the `new_document` guard now exists. Later, one UI check ran "open notepad",
  which brought Notepad forward again; I minimized it. Please glance at that tab to be sure.
- I played some test audio (TTS replies) through your speakers, and the backend ran with your mic
  and wake word active for several minutes. Today's morning briefing was marked as delivered during
  testing.
- I removed all memory entries my tests created; ChromaDB is back to your 83 October entries.
  A "Jarvis AI" Desktop shortcut was created by the existing first-run logic.
- `data/memory`, `data/screenshots` and `data/notes.txt` are untracked now, but they **remain in
  earlier git history** (screenshots of your desktop included). Rewriting history is your call.
- Voice barge-in ("stop" while Jarvis talks) is intentionally not possible, because the mic is
  ignored while speaking (your rule). Use the orb click or Esc instead.
- The latency target depends on Gemini. With a responsive model it's met or close (2.4–2.9 s);
  under API load it isn't.
