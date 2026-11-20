# Jarvis — Codebase Audit (2026-11-20)

Baseline audited: commit `6dd36b5` plus the uncommitted work-in-progress present on disk
(Ollama-optional router, launcher tweaks, Electron show fallback, static UI mount).
Method: I read every Python/TS file, ran `main.py` for 150 s (in an isolated worktree),
probed the HTTP API, profiled memory per component, and called the Gemini API directly.

## What works (verified by running)

| Area | Evidence |
|---|---|
| Startup pipeline | Whisper `tiny.en`, openWakeWord `hey_jarvis`, ChromaDB (61 memories), 9 skills, TTS, server all load; reaches "Listening for hey_jarvis". |
| Mic calibration | Runs; threshold clamped to 0.005 on this mic. |
| FastAPI server | `/status`, `/world-data` respond. |
| World data APIs | NewsAPI (8 headlines + 5 sports), Yahoo Finance (NIFTY/SENSEX/BTC with 20-point history), OpenWeather (Delhi) all return live data. |
| Ollama | Installed, `phi3.5` and `aura7b` pulled. |
| Gemini key | Valid. `gemini-2.5-flash` ≈1.0 s, `gemini-flash-lite-latest` ≈1.0 s, `gemini-3.1-flash-lite` ≈1.5 s. |

## Broken (confirmed)

1. **Gemini model is dead.** Config/WIP uses `gemini-2.0-flash` → `404 NOT_FOUND`. Every Gemini path fails:
   chat, agent, screen reading, briefing polish (log: `Gemini polish failed ... 404`). Warm-up hides it (`except: pass`).
   Model names are hard-coded in 5 places (`gemini_client.py`, `agent_executor.py`, `screenshot.py`,
   `system_control.py`, `app_launcher.py`). No fallback chain. Newer "flash" models (3.5/3.8) took 50–230 s
   per reply in testing, so a hard request timeout is also needed.
2. **Screen reading never reaches Gemini Vision.** `ScreenshotSkill` only reads the screen for exact phrases
   ("read screen", "what's on screen"); "read my screen" / "solve the question on screen" just save a PNG. The vision
   call also used the dead model.
3. **Compound commands.** "open notepad and type hello" is matched by `NotesSkill` because `"note"` is a
   substring of "notepad" (see `data/notes.txt`: "notepad and write words on your mind" was saved as a note).
   Even when the agent runs, it executes only `function_calls[0]`: no ordering, no waiting for the window.
4. **Notes read/write confusion.** Substring matching ("note", "remember") plus a read list that includes odd phrases
   ("i do not see"). Writes happen when the user meant to read, and vice versa.
5. **Substring keyword matching everywhere.** `"ram"` matches "program", `"times"` matches "sometimes",
   `"screen"` matches any sentence with "screen", `"capture"`, `"after"`, etc.
6. **Volume (pycaw).** `CoInitialize()` is called on every call with no `CoUninitialize`, from arbitrary threads.
   `AudioUtilities.GetSpeakers().EndpointVolume` fails on some pycaw/comtypes combos with COM errors. No fallback.
7. **Mic / echo.**
   - Wake-word listener keeps listening while the proactive monitor speaks → can self-trigger.
   - `TTS._play` sleeps 0.5 s after **every sentence** (adds latency mid-reply) instead of guarding the mic once.
   - Calibrated threshold is computed but the static `audio.silence_threshold` in config is ignored/unclear; wake and clap thresholds partly hard-coded.
   - `record_speech` has no "no speech started" timeout: with no speech it waits the full `max_record_seconds` (20 s).
   - Confirmation beep plays **before** the `is_speaking` check, every loop iteration.
8. **Conversation history.** `main.py` appends the user turn to `conversation_history` *and* passes it to
   `ask_stream`, which appends the prompt again → Gemini sees every user message twice. Skill/agent turns are not
   added to the session history at all.
9. **World Monitor YouTube embed** → error 153 (embedding disabled / missing referrer under `file://`).
10. **`POST /command` does nothing** except broadcast an event; the dashboard's "expand with Gemini summary" relies on
    it, so the summary never loads. No `/health` endpoint.
11. **Morning briefing** runs every launch more than 30 min apart (not once per day) and creates a new Gemini client
    each time.
12. **Safety.** `take_action_with_code` runs model-generated Python via `exec`; `run_command` runs model-generated
    shell with `shell=True`; `SystemControlSkill` and `AppLauncherSkill` have "LLM fallbacks" that execute
    model-generated PowerShell. The block list is substring-based (`"rm"` also blocks "format" but not `Remove-Item -Recurse`
    variants, `rd/s`, `cmd /c del`, etc.). Shutdown/restart execute with no confirmation. Email sends immediately.
13. **Server bound to `0.0.0.0`** with an unauthenticated `/command` endpoint and `allow_origins=*` → any device on
    the LAN could drive the assistant once `/command` works.
14. **Electron reconnect** uses `setInterval(connect)` which can open overlapping sockets; no error toasts; DevTools
    used to open on every launch (fixed in WIP).
15. **Music** downloads `.m4a` and plays it via `pygame.mixer.music`, which SDL_mixer can't decode reliably, and it
    shares the mixer with TTS, so speaking a reply stops the song.
16. **Offline TTS**: edge-tts needs internet; offline, Jarvis goes silent.
17. **Hindi**: `tiny.en` is English-only; replies are always English (prompt hard-codes English behaviour).

## RAM profile (backend process, measured)

| Component | RSS added |
|---|---|
| google-genai import | ~75 MB |
| faster-whisper `tiny.en` (+ctranslate2) | ~265 MB |
| openWakeWord (onnxruntime) | ~126 MB |
| sentence-transformers + torch (`all-MiniLM-L6-v2`) | ~100 MB (+ slow import) |
| **Backend total after startup** | **~650 MB** |

The ~90% system RAM is mostly **outside** the backend: Ollama keeps `phi3.5` (~2.5 GB) resident for 5 min after
any call, and Electron (3–4 processes) adds ~300–400 MB. Inside the backend: torch is loaded only for
embeddings, even though ChromaDB ships an ONNX MiniLM (same model, and onnxruntime is already loaded for the
wake word). Several Gemini clients are created separately (router, agent, briefing per call, screenshot per call,
system_control per call).

## Dead code / leftovers

- `skills/app_launcher.py`: skipped by SkillManager, only its LLM-exec fallback is reachable via nothing.
- `NotesSkill._humanize_note`, `ClapDetector` param `sample_rate` unused, `consecutive_empty` unused in `main.py`,
  `RESET_PHRASES`/duplicate constants comment, `GeminiClient.search_and_answer` unused, `internet_keywords` config unused,
  `LLMRouter.ask()` (non-streaming duplicate of `ask_stream`) unused by main.
- Big duplicated intercept blocks in `router.ask` vs `router.ask_stream`.
- `core/__init__.py` eagerly imports memory (loads torch) on any `import core.*`.
- No `requirements.txt`; `pytest` not installed; no tests.

## Risks

- `.env` is gitignored, but `data/memory/` (ChromaDB with personal conversation history), `data/notes.txt` and
  `data/screenshots/*.png` (4 screenshots of the desktop) **are committed to git**. They will be untracked going forward;
  they remain in existing history (rewriting history is the owner's call).
- `GMAIL_APP_PASSWORD` in `.env` is 8 characters; Google app passwords are 16, so email will likely fail auth.
- Single process: an unhandled exception in the voice loop kills everything (`sys.exit(1)`), and nothing restarts it.
- No log files (print only), so crashes after the console closes leave no trace.

## Plan (keeps STT model and overall architecture)

Keep: faster-whisper, openWakeWord, edge-tts, ChromaDB, FastAPI+WebSocket, Electron/React HUD, skills folder.
Change: config-driven Gemini chain with timeouts → typed config validation → audio state gate (no listen while
speaking, echo guard) → tool registry with safe/confirm/blocked levels replacing exec → planner/executor/verifier
→ session history → fixed skills + new skills → server `/health` + real `/command` → UI fixes → supervisor + logs.
