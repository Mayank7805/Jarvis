# J.A.R.V.I.S — local voice assistant for Windows

A voice assistant in the style of Iron Man's JARVIS that runs on your laptop. Say **"Hey Jarvis"**
or double-clap, speak in English, Hindi or Hinglish, and it answers in about two spoken
sentences. It can control the PC, read your screen, run multi-step tasks, show a live
world dashboard, control your TV and home appliances, take commands from your phone, and keep an eye on
battery, RAM and your work breaks.

- **Runs on CPU** (tested on an i7-1360P with 16 GB RAM). Wake word, memory and file search run locally;
  speech recognition uses Groq Whisper, with a local Whisper model for when you're offline.
- **Cloud brain with fallbacks.** Groq (qwen3.8-27b, gpt-oss-120b, gpt-oss-20b) handles chat, the agent and
  speech-to-text. Optional extra free providers (Cerebras, OpenRouter or any OpenAI-compatible service) come next.
  Gemini is the backup brain and does vision and Google search. If all are offline or out of quota, Ollama (`phi3.5`) takes over. Each request only carries the tool groups it needs, to stay inside
  Groq's 8,000 tokens a minute.
  If the edge-tts voice is unreachable, the built-in Windows voice is used.
- **Safe by design.** Every action is a registered tool marked *safe*, *confirm* or *blocked*.
  Deleting files, shutting down, sending email, non-read-only commands, and clicking anything labelled
  buy / pay / send / delete / submit need a spoken "yes". Trades and unlocking doors need your security code instead. Destructive system commands and model-generated code never run.

---

## Architecture

```mermaid
flowchart LR
    subgraph Voice["Voice loop (core/assistant.py)"]
        MIC[Mic] --> WW[Wake word + clap<br/>openWakeWord]
        WW --> REC[Record until silence<br/>auto-calibrated]
        REC --> STT[Groq Whisper<br/>Gemini, then local Whisper fallback]
    end
    STT --> R
    HUD[Electron HUD<br/>typed commands] -- WebSocket / REST --> API[FastAPI server<br/>/health /command /ws]
    API --> R
    subgraph Brain["Brain (llm/router.py)"]
        R[Router] --> C{pending<br/>confirmation?}
        C --> UI[UI commands<br/>dashboard, modes]
        C --> LP[Local planner<br/>regex, offline]
        C --> SK[Keyword skills]
        C --> AG[Agent loop<br/>think → act → observe]
        C --> CHAT[Chat<br/>Groq, extras, Gemini, Ollama]
        LP --> EX[Executor + verifier<br/>retry / re-plan]
        AG --> REG
        EX --> REG[(Tool registry<br/>safe · confirm · blocked)]
    end
    REG --> TOOLS[Any app via UI Automation, own browser,<br/>commands, vision click, music, Gmail,<br/>Calendar, WhatsApp, research, home, TV,<br/>files, dev, notes]
    R --> MEM[(ChromaDB memory<br/>facts, routines, rewards, file index)]
    R --> TTS[edge-tts streaming<br/>SAPI fallback]
    PRO[Proactive monitor<br/>alerts, briefing, routines] --> TTS
    API -- events --> HUD
    SUP[supervisor.py] -. restarts .-> API
```

| Path | What it does |
|---|---|
| `main.py` | Entry point: validates config, starts the API server, loads models, runs the voice loop |
| `supervisor.py` | Restarts the backend after a crash or hang; logs to `data/logs/supervisor.log` |
| `core/assistant.py` | Voice loop (wake → listen → STT → route → speak) and `process_text()` for the HUD/API |
| `core/turn.py` | Every request, from any channel, is a turn with its own ID and cancel flag. The newest wins; a cancelled turn never starts another tool |
| `core/state.py` | The one state (idle, listening, thinking, running_tool, speaking), worked out from the turn, the mic and the speaker |
| `core/speech.py` | The one speech queue: replies, alerts, timers and beeps never overlap |
| `core/audio_state.py` | Single "is Jarvis speaking" flag: the mic is never open while Jarvis talks, plus an echo guard |
| `core/agent/` | **Agent v3**: `loop.py` is the thinking loop: the model's function calling decides whether to chat or act, says its plan, calls one tool at a time, reads each result and adapts, until done, cancelled from the HUD or out of steps or time (`agent:` in the config). `registry.py` holds the JSON-schema tools with safety levels and logs every call. `planner.py` is the instant regex path for simple commands, with the old one-shot Gemini planner kept for when the agent is disabled. `executor.py` runs regex plans |
| `llm/router.py` | Decides how each utterance is handled. Simple single commands run instantly; everything else goes to the agent loop. If every cloud provider is down, it falls back to Ollama chat, then an apology |
| `llm/brain.py`, `llm/groq_client.py` | The provider chain: Groq, then Cerebras / OpenRouter / your own service if their keys are set, then Gemini. A model that hits its limit cools down while the next one answers. Groq requests share one open connection, and a model with too few tokens left this minute is not tried first |
| `llm/gemini_client.py` | Model fallback chain with timeouts, dead-model detection, quota cooldown and latency-based ordering |
| `core/memory.py`, `core/embeddings.py` | ChromaDB long-term memory, routine learning, fast ONNX MiniLM embeddings |
| `core/proactive_monitor.py`, `core/briefing.py` | Battery/RAM/CPU alerts, break reminders, once-a-day briefing, routine suggestions |
| `skills/` | Tool implementations (apps, system, screenshot/vision, music, email, calendar, file search, dev tools, notes, timer) plus simple keyword skills such as the calculator |
| `core/stt.py` | Speech-to-text: Groq Whisper (`whisper-large-v3`) transcribes English and Hinglish (Hindi in Roman script), then Gemini, then local Whisper `tiny.en` when offline or out of quota |
| `core/tts.py` | Streaming speech: Ava for English, Swara (native Hindi voice) for Hindi and Hinglish, the Windows voice offline. A slow or failed first attempt gets a second one beside it; short lines such as "One moment, sir." are kept in memory |
| `core/barge_in.py`, `core/input_watch.py` | Talking over Jarvis to interrupt it; mouse/keyboard takeover and Esc twice |
| `core/security.py`, `core/voice_id.py` | Security code for trades and unlocking doors, plus optional voice ID as a second lock |
| `core/learning.py` | Learns from your feedback which approach to repeat or avoid |
| `skills/ui_automation.py` | Operates any Windows app through UI Automation: lists windows, reads a window's controls as a numbered list, clicks or types by number or name. `click_on_screen` is a vision fallback for apps without accessible controls |
| `skills/browser.py` | Jarvis's own browser (Playwright driving your installed Edge, separate profile in `data/browser_profile`): open, read the page as text with numbered elements, click, type |
| `skills/shell.py` | `run_command`: read-only commands run directly, anything else needs a "yes", destructive system commands are blocked |
| `skills/research.py` | Web lookups without opening a browser: Tavily, then Gemini with Google Search, then `ddgs` if installed. The answer and its sources show in the World Monitor |
| `skills/directions.py` | Routes and nearby places from OpenStreetMap (no key), drawn on the World Monitor map |
| `skills/home.py` | Home appliances through Home Assistant: lights, fans, AC, geyser, plugs, curtains, locks. Plain commands run without the model |
| `skills/whatsapp.py` | Sends WhatsApp messages from the desktop app. Shows the person and the full text and asks once; then checks the open chat and the text before pressing Enter, and says "sent" only when the message shows in the chat. `python -m skills.whatsapp --check "Name"` tests the chat check without typing or sending |
| `core/agent/send_guard.py` | Any Enter, Send click or typed newline that could send a chat, email or comment needs a "yes" showing recipient and text. In WhatsApp every way except `whatsapp_send` is refused |
| `core/agent/claims.py` | "Sent", "checked", "updated" or a route figure is only spoken if a tool did it in this turn |
| `skills/market.py` | Forex/crypto predictions from your prediction service ([contract](docs/PREDICTOR_API.md)), the watchlist and background signal alerts |
| `skills/tv.py` | The Google TV on whatever WiFi the PC is on (Android TV Remote protocol): finds TVs by itself, pairs by voice, power, volume, apps, plays a title on Netflix (by its own page) or on Prime and others through the TV's own Google Assistant, which it also asks to open an app when the TV refuses the direct request; plain commands run without the model |
| `skills/telegram_bot.py` | Telegram: phone alerts, daily report, and typed or voice-note commands from your chat only; `/screen` sends a screenshot of the PC |
| `predictor_stub/server.py` | Stand-in prediction service (indicator vote, live Binance/Yahoo data) until the real algorithm replaces it |
| `server/app.py` | FastAPI: `/health`, `/command`, `/world-data`, `/news-summary`, `/ws` |
| `server/event_bus.py` | Numbered, ordered events for the HUD; drops late events of replaced turns and gives a (re)connecting HUD a full snapshot |
| `ui/` | Electron + React HUD: orb, live transcript, alerts, World Monitor (in its own window on a second display if there is one), full-screen World Dashboard |

---

## Setup

**Requirements:** Windows 10/11, Python 3.13, Node 22, a microphone, and optionally VLC
(for music) and Ollama (offline brain).

```bat
cd Jarvis
py -3.13 -m venv venv
venv\Scripts\python -m pip install -r requirements.txt
copy .env.example .env          &REM then put your keys in .env
cd ui && npm install && cd ..
```

1. **Keys (`.env`)**: `GROQ_API_KEY` (free at [console.groq.com](https://console.groq.com)) is the main brain and
   speech-to-text. Its free limits differ: about 1,000 requests a day per language model, but only **100 a day** for
   speech-to-text (`whisper-large-v3`). After that Jarvis uses Gemini, then local Whisper, which is much less accurate. `GEMINI_API_KEY` is the backup brain and is needed for
   vision ("read my screen", charts) and Google-grounded search; its free tier is small (about 20 requests a day on Flash). `OPENWEATHER_API_KEY` and
   `NEWS_API_KEY` power the dashboard. `TAVILY_API_KEY` (optional, free tier about 1,000 searches a month) is the
   first choice for web research. Gmail needs `GMAIL_ADDRESS` plus a 16-character
   [App Password](https://myaccount.google.com/apppasswords).
   For more free AI quota, add any of `CEREBRAS_API_KEY`, `OPENROUTER_API_KEY`, or `EXTRA_LLM_URL` / `EXTRA_LLM_KEY` /
   `EXTRA_LLM_MODELS` for another OpenAI-compatible service. They are used when Groq hits its limit, before Gemini.
2. **Offline brain (optional):** install [Ollama](https://ollama.com), then run `ollama pull phi3.5`.
3. **Music (optional):** install [VLC](https://www.videolan.org/). Without it, songs open on YouTube instead.
4. **Google Calendar (optional, one time):**
   - Create an OAuth client of type *Desktop app* in Google Cloud Console and enable the Calendar API.
   - Save the client JSON as `data/google/credentials.json`.
   - Run `venv\Scripts\python -m skills.google_calendar --auth` and approve in the browser.
5. **Contacts for email (optional):** create `data/contacts.json`, e.g. `{"rahul": "rahul@example.com"}`.
   For WhatsApp, tell Jarvis to save someone's number; without one it searches the app's chats by name. Use the full name as WhatsApp shows it: "Amit" won't be sent to "Amit Mehra".
6. **Telegram (optional):** create a bot with [@BotFather](https://t.me/BotFather) and put the token in
   `.env` as `TELEGRAM_BOT_TOKEN`. Message your bot once, then run
   `venv\Scripts\python -m skills.telegram_bot --setup` and copy the printed `TELEGRAM_CHAT_ID` into `.env`.
   Jarvis then sends market alerts and a daily report (21:00) to your phone, and you can message it
   commands, typed or as voice notes (a voice note gets one back). `/screen` sends the PC's screen, and a task on the
   screen ends with a screenshot of the result. It only obeys your own chat ID, and refuses to unlock doors, locks and
   gates from the phone unless you set `telegram.allow_remote_unlock: true`. The PC is kept awake while Jarvis runs
   (`telegram.keep_awake`).
7. **Markets:** run your prediction service (or the stand-in `python -m predictor_stub.server`);
   see [docs/PREDICTOR_API.md](docs/PREDICTOR_API.md). Orders stay off until you set
   `market.trading_enabled: true`, and every order asks for your security code (step 10).
8. **Your folders for file search:** set `skills.file_search_folders` in `config/jarvis.yaml`.
   OneDrive files that are cloud-only are skipped, so indexing never triggers downloads.
9. **TV (optional, any Google TV / Android TV):** nothing to configure. When the PC joins a WiFi, Jarvis looks
   for TVs on it and tells you about a new one. Say **"pair the TV"** and read out the 6-character code the TV
   shows (or run `venv\Scripts\python -m skills.tv --pair`). Each TV is remembered, so it works on whichever
   WiFi you're on. Then: "open Netflix and play Stranger Things", "TV pe YouTube kholo", "play lofi on the TV",
   "TV volume 20", "mute the TV", "switch the TV to HDMI 2", "ask the TV to turn on subtitles".
   With a TV on the WiFi, "open Netflix" goes to the TV unless you say PC or browser (`tv.streaming_on_tv`).
   For "TV on" from standby, turn on the TV's "Network standby" / "Wake on LAN" setting.
10. **Security code (needed for trades and unlocking doors):** run `venv\Scripts\python -m core.security --set-pin` and
    choose 4 to 8 digits. Say it ("one two three four", "ek do teen char") or type it when Jarvis asks. Three wrong codes
    lock these actions for 10 minutes; without a code set they are refused. Only a salted hash is stored, and the
    code is kept out of logs, chat history and memory.
11. **Voice ID (optional second lock):** run
    `venv\Scripts\python -m core.voice_id --enroll` and read 5 sentences aloud (`--test` shows your score, `--remove`
    deletes it). The code is still required, but if the voice is clearly someone else's, even the right code is refused.
12. **Home appliances (optional):** set up [Home Assistant](https://www.home-assistant.io), then put `HASS_URL` and a
    long-lived access token (`HASS_TOKEN`) in `.env`. Check it with `venv\Scripts\python -m skills.home`. Devices are
    matched by their Home Assistant name and room.

**Run:** double-click **`launch_jarvis.bat`**. It starts the supervised backend, waits for
`/health`, builds the HUD and opens it. A Desktop shortcut "Jarvis AI" is created on first run.

Other ways to run:

```bat
venv\Scripts\python -m predictor_stub.server  &REM stand-in prediction service on :8800 (until yours is ready)
venv\Scripts\python main.py --text       &REM no microphone: type commands in the console
venv\Scripts\python -m pytest            &REM run the test suite
cd ui && npm run dev                     &REM HUD with DevTools
```

All settings live in `config/jarvis.yaml` and are validated at startup. A bad value stops the
backend with a message naming the exact key.

---

## Demo script (about 5 minutes)

| Say | What happens |
|---|---|
| "Hey Jarvis" | Beep; the orb turns blue (LISTENING) |
| "What's happening in the world?" | Full-screen dashboard (headlines with images, dark map, NIFTY/SENSEX/BTC sparklines, sports, weather, ticker) and a 2-sentence spoken summary |
| "Tell me more about the second news" | Card 2 expands with a Gemini summary, read aloud |
| "Close" | Back to the HUD |
| "Open notepad and type hello from Jarvis" | Planner makes 3 steps: open app, open a new document, type. Reply: "Opened Notepad and typed it into Untitled - Notepad." |
| "Set volume to 30 and play some lofi" | Two steps; the music ducks whenever Jarvis speaks |
| "Solve the question on my screen" | Screenshot sent to Gemini Vision; answer plus a one-line reason |
| "Yaar mujhe ek joke sunao" | Hinglish reply, spoken by a native Hindi voice and shown in Roman script |
| "Remember that my bike service is on 5th December", then later "what did I tell you about my bike?" | Long-term memory |
| "Shutdown the computer", then "no" | Confirmation required, then cancelled |
| "Coding mode on" | Minimal HUD; non-critical alerts become silent banners |
| "Git status" / "open jarvis project in VS Code" | Developer tools |
| "Bitcoin ka 4 hour prediction batao" | Asks the prediction service; speaks the signal, confidence, price and reason |
| "Watch gold on the daily chart" | Added to the watchlist and shown in the HUD's Market Signals panel; Jarvis alerts you (and your phone) when the signal flips or turns strong |
| "Take this trade", then your security code | Order in the direction of the last prediction with its stop loss and target (needs `market.trading_enabled`) |
| "Open the calculator and work out 37 times 12" | Opens Calculator, reads its buttons, clicks them, reads the display back |
| "Which app is eating my RAM?" | Ranks processes by memory |
| "In your browser, find who created Tony Stark on Wikipedia" | Opens Jarvis's browser, reads the page, answers |
| "Find cafes near me" / "Route to India Gate" | Places or the route drawn on the World Monitor map, with distance and time without traffic |
| "Turn off the bedroom fan" | Switched through Home Assistant. Turning on a geyser or heater, or more than 4 devices at once, asks first |
| "Message Rahul on WhatsApp that I'm running late", then "yes" | Asks "To Rahul: … Send it?", then opens the chat, checks it's Rahul, sends, and says "sent" only if it shows in the chat |
| "Hide the world monitor" | Closes the panel; "open the world monitor" brings it back |
| "Goodbye" | Low beep; back to waiting for the wake word |

More commands: "check my emails", "draft an email to rahul about tomorrow's meeting" (then "send it"),
"what's on my calendar today", "pull up my ML notes", "set a timer for 10 minutes",
"take a screenshot", "brightness 60", "lock the PC", "dark mode", "reset".

---

## How it behaves

- **Thinking:** for a task with several steps Jarvis first says its plan in one sentence, then works step by step. The HUD's AGENT panel shows the plan, each step with its result, and a STOP button. Live facts (scores, prices, news) come from a Google search, not from memory. Simple commands ("volume 30", "open notepad") skip the model and run instantly.
- **Open-ended requests (autonomy):** when nothing fits exactly ("organise my downloads by project",
  "find out why my laptop is slow and fix what's safe"), Jarvis plans the sub-goals (shown live in the AGENT panel
  with its confidence and any assumption), works step by step, checks each result, and retries differently or
  stops with a report. Every step has a risk tier, shown on the HUD:

  | Tier | What | Behaviour |
  |---|---|---|
  | 0 READ | search, read files, observe | acts freely |
  | 1 ACT | open apps, notes, volume | acts, then tells you |
  | 2 SENSITIVE | send email/messages, system commands, running any skill Jarvis wrote for real (new or kept, every time), anything touching secrets | asks for a "yes" |
  | 3 DESTRUCTIVE | delete, shutdown, real-money orders, risky clicks | asks for a "yes" every time, never pre-approved; orders need the security code |

  Budgets per task (`agent:` in the config): steps, time, model calls (the cost cap), files touched and
  failures in a row. Hitting one stops the task and says which.

  | Say | What happens |
  |---|---|
  | "Jarvis, stop" (or the HUD's STOP / Esc) | **Kill switch**: halts the running task, drops a task waiting for a yes, and undoes the reversible steps (volume, brightness, files it created). Works mid-task from the HUD, typed commands and Telegram |
  | Move the mouse or press a key while Jarvis clicks or types | **Takeover**: Jarvis stops at once (mid-word if it was typing) and says the PC is yours. Nothing is undone; "undo that" still can. Only your real hand counts: Windows marks Jarvis's own input as synthetic |
  | Esc twice, in any app | Same as "Jarvis, stop": stops speech, a task or a countdown, whichever window is in front |
  | (after a "yes" to send, delete, order or shut down) | **Last-chance pause**: "Sending it in 3 seconds. Say stop to cancel." Say stop over it, press Esc twice or hit the HUD's Cancel. Not for phone commands |
  | "Undo that" | Rolls back the reversible steps of the last finished task |
  | "Why did you do that?" | Honest answer from the audit log (`data/logs/autonomy.jsonl`), which records the reason given at every step |
  | "Dry run: clean up my desktop" | Plans and simulates: only read-only steps run, the rest are shown as "simulated" with their tier |
  | "No, not like that, …" | Stored as a high-priority lesson that replaces the old approach, then acted on |
  | "Keep that skill" / "Discard that skill" | A skill Jarvis wrote for a missing capability (`skills/_generated/`, sandbox-tested) is kept as a tool, which still asks before each run; otherwise it's deleted when the session ends |

  After each task a short lesson (goal, what worked, what failed) goes to long-term memory and is shown to the
  model the next time a similar request comes up.
- **Learning from feedback:** "good job" / "shabash" tells Jarvis to repeat an approach; "that's wrong", "undo", STOP or
  asking again right away counts against it. Similar requests later use what worked. This changes which approach is tried,
  never the confirmations, and the language model itself isn't retrained.
- **Persona:** a composed British butler with dry wit; addresses you as `user.address` in the config ("sir" by default).
- **Replies:** at most 2 spoken sentences unless you ask for detail ("explain … in detail"). Plain
  speech, no markdown. Same language as you: English is spoken by Ava; Hindi and Hinglish by Swara, and shown in Roman
  script on the HUD and Telegram (`tts.voice`, `tts.hindi_voice`).
- **Latency:** each turn's stage timings go to `data/logs/timings.log`. Measured on the target laptop
  in November 2026, before speech-to-text and the main brain moved to Groq:
  STT about 1.7–2.3 s with cloud transcription (0.35 s with `stt.engine: local`, which is less accurate), first spoken audio about 1.1 s after the first sentence is ready, and Gemini's
  first sentence 0.7–1.2 s when the service isn't overloaded. With local STT that's 2.4–2.9 s from
  the end of your speech to Jarvis's first word; cloud STT adds about 1.5 s.
  On 31 December 2026 the English voice changed from `en-US-AvaMultilingualNeural` to `en-US-AvaNeural`: on new
  sentences the time to the first audio fell from 3.9 s to 1.3 s (medians, voice service only). The whole turn
  has not been measured again since.
- **Conversation:** after the wake word it is a two-way voice chat: keep talking without repeating it,
  and Jarvis asks short questions back when that helps. 20 s of silence (40 s after it asked you
  something) or "goodbye" ends it. History lasts across turns (15 min idle reset; "reset" clears it).
- **Interrupt it:** talk over a reply and Jarvis pauses. If you keep talking it stops and takes what
  you said as the next turn; "ruko" / "stop" just ends the reply; a cough or a door and it carries on.
  A task that has started doing things is not cut off between steps (say "Jarvis, stop" for that).
  Settings are under `conversation:` in `config/jarvis.yaml`.
- **New request during a task:** the newest one wins, whether spoken, typed or from the phone. A step already
  running finishes and is reported; nothing is undone unless you say "Jarvis, stop".
- **Confirmations:** a yes, no or security code counts only for the question that is open, and only from where it was
  asked (the PC's mic and HUD count as one place, the phone as another). Stop, a new request or 45 s without an answer
  closes the question; a late "yes" does nothing, and Jarvis says so. Only a short, clear yes counts, compared as a
  whole reply (`core/answers.py`): "yes", "haan", "haan bhej do", "yes send it", "ok send". Laughter, "ok" alone, mixed
  or longer replies and a badly heard yes run nothing: Jarvis asks once more, then cancels. "No", "stop" and "ruko"
  always cancel. For a message, "yes, but say 3 pm" is read back and asked again.
- **Never interrupts:** proactive alerts wait until you're not talking and Jarvis isn't speaking.
  Critical battery alerts still go through, but never over a reply.
- **Degrades gracefully:** offline uses Ollama and Windows SAPI; a dead or over-quota model
  moves on to the next one; mic errors are retried and logged; with no mic at all you get text
  mode with an "MIC OFF" badge in the HUD. Each dashboard widget fails on its own.

## Logs and health

| File | Contents |
|---|---|
| `data/logs/jarvis.log` | Everything (rotating, 2 MB × 5) |
| `data/logs/timings.log` | One line per turn: `stt`, `first_sentence`, `tts_first_audio` |
| `data/logs/tools.jsonl` | Every tool call: args, status, duration (passwords redacted) |
| `data/logs/supervisor.log` | Backend starts, crashes and restarts |
| `GET http://127.0.0.1:8765/health` | Status of voice, Gemini models (dead/active), memory, RSS, WebSocket clients |

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| HUD says **CORE OFFLINE** | The backend isn't running or is still loading. Check the minimized "Jarvis Core" window and `data/logs/jarvis.log`. The HUD reconnects by itself. |
| "Port 8765 is already in use" | Jarvis is already running; `launch_jarvis.bat` just opens the HUD. Otherwise end the old `python.exe main.py`. |
| Backend exits with "Configuration problem" | Fix the key named in the message in `config/jarvis.yaml`. The supervisor deliberately doesn't restart on config errors. |
| Wakes up by itself / misses you | Raise or lower `wake_word.threshold` (0.5 → 0.6 or 0.4). For claps, adjust `activation.clap_spike_threshold`. |
| Interrupts itself while speaking | Raise `conversation.barge_in_ratio` (1.8 → 2.5), lower the volume, or use headphones. `conversation.barge_in: false` turns interrupting off. |
| Doesn't stop when you talk over it | Lower `conversation.barge_in_ratio` (1.8 → 1.4) or `conversation.barge_in_hold_s` (0.3 → 0.2). |
| A bumped touchpad stops tasks | Raise `control.takeover_move_px` (30 → 80), or `control.takeover: false`. Try it with `python -m core.input_watch`. |
| The pause before sending is too long / short | `control.pause_before_send_s` (3; 0 turns it off). The pointer's speed: `control.cursor_speed` (smooth, fast, instant). |
| Answers itself after speaking | Raise `audio.echo_guard_ms` (e.g. 800) or use headphones. |
| Cuts you off mid-sentence | Raise `audio.silence_duration` (0.7 → 1.0). |
| Hindi comes out as Roman script | Expected: Hindi and Hinglish are transcribed and shown in Roman script, and spoken by a Hindi voice. For the offline model, multilingual models were tested: `base` was 3× slower and wrote Hindi in Urdu script. |
| "Gemini model … unavailable (404)" in logs | Harmless: that model was retired and is skipped. Update `llm.gemini_models` when Google renames models. |
| 429 / quota errors | Jarvis falls back to the next model and provider, then to Ollama. Add a Cerebras or OpenRouter key for more free quota (setup step 1). |
| No music | Install VLC. Without it, songs open on YouTube in the browser. |
| Email says "rejected the login" | `GMAIL_APP_PASSWORD` must be a 16-character App Password (needs 2-Step Verification). |
| Calendar "isn't connected" | Do setup step 4 once. |
| Trades or unlocking are refused | Set a security code (setup step 10). After three wrong codes, wait 10 minutes. |
| Ctrl+Shift+J does nothing | Another app owns it; the HUD falls back to **Ctrl+Alt+J** (see the HUD console). |
| HUD blank window | `cd ui && npm run dev` opens DevTools; renderer errors are also printed to the console. |
| High RAM | Ollama keeps `phi3.5` (about 2.5 GB) loaded for 2 minutes after use. File indexing runs at idle priority about 1 minute after startup. The backend measured about 550 MB after startup and about 750 MB after the first full file index. To skip indexing, set `skills.file_search_folders: []`. |

See `docs/MANUAL_TEST.md` for the hardware test checklist.
