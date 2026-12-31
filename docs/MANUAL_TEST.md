# Manual test checklist (mic, speakers, desktop control)

These need real hardware and your voice, so automated tests can't cover them.
Tick each box; if something fails, note the time and check `data/logs/jarvis.log`
and `data/logs/timings.log` (one line per turn with per-stage latency).

**Setup:** double-click `launch_jarvis.bat`. Wait for the HUD boot sequence to finish
("All systems nominal"). Use your normal speaking distance from the laptop mic.

## 1. Wake and listen

- [ ] Say **"Hey Jarvis"**: the beep plays, the orb turns to LISTENING, and the status says listening.
- [ ] **Double-clap**: same result. If claps don't trigger, lower `activation.clap_spike_threshold`
      (e.g. 0.2). If doors or typing trigger it, raise it (e.g. 0.45).
- [ ] Say nothing after the beep: after about 12 s you hear a low beep and it goes back to idle.
- [ ] TV or music playing in the background does **not** wake it for 5 minutes. If it does,
      raise `wake_word.threshold` to 0.6.
- [ ] Click 🎙 in the HUD (or double-click the orb): it starts listening without the wake word.

## 2. Echo / self-trigger

- [ ] Ask "tell me a long story in detail". While Jarvis speaks, the orb shows SPEAKING and the
      transcript doesn't pick up its own words.
- [ ] After it finishes, it does **not** answer itself. If it does, raise `audio.echo_guard_ms`
      to 800.
- [ ] While Jarvis is speaking, click the orb (or press Esc in the HUD): playback stops within about
      1 s. Voice barge-in is intentionally off, because the mic is ignored while Jarvis speaks.
- [ ] TTS audio sounds clean at the start of each reply, with no click or skip about 1 s in.
      The first sentence is streamed in two parts. If you hear a glitch, set
      `EARLY_SPLIT_BYTES = 10**9` in `core/tts.py`; this disables the split and costs about 0.4 s.

## 3. Latency (target: under 2.5 s from end of speech to first word)

- [ ] Ask 5 short questions ("what's the capital of Peru?"). Then check `data/logs/timings.log`:
      `stt` + `first_sentence` + `tts_first_audio` should usually total under 2.5 s.
      `first_sentence` is Gemini's time and varies with Google's load.

## 4. Languages

- [ ] English: "what is the speed of light" → English reply in the en-US voice.
- [ ] Hinglish: "yaar mujhe ek joke sunao" → Hinglish reply in the en-IN voice.
- [ ] Hindi: "भारत की राजधानी क्या है" (spoken) → Whisper `tiny.en` writes it in Roman script,
      so expect a Hinglish reply. This is a known limit of the English-only model.

## 5. Desktop control

- [ ] "Open notepad and type hello world": a **new** Notepad tab opens and "hello world" is
      typed into it. Existing tabs are untouched.
- [ ] "Set volume to 30", then "mute", then "unmute": the Windows volume flyout matches each time.
- [ ] "Brightness 60" (laptop panel).
- [ ] "Take a screenshot": a thumbnail appears in the HUD context card.
- [ ] Open a page with a maths question and say "solve the question on my screen": you get the
      answer in at most 2 sentences.
- [ ] "Play lofi beats" plays through VLC. Ask a question while it plays: the music ducks while
      Jarvis speaks. Then "pause music", "resume music", "stop music".
- [ ] "Set a timer for 1 minute": countdown in the HUD, then a beep and a spoken alert.
- [ ] "Lock the PC" locks immediately (safe action, no confirmation).

## 6. Safety confirmations

- [ ] "Shutdown the computer": Jarvis asks "Do you really want me to shutdown…?" Say **no** → "Okay, cancelled."
- [ ] "Restart the computer", then **yes** → restart scheduled in 15 s. Then say "cancel shutdown" → aborted.
- [ ] "Delete test.txt" (create it on the Desktop first): Jarvis asks first, then the file goes to the Recycle Bin.
- [ ] "Delete test.txt" again and laugh, or say "okay so what happened next": it says it needs a clear yes or no and
      repeats the question. Do it once more: cancelled, and the file is still there.
- [ ] Ask it to delete the file again and answer "ruko", quietly: cancelled.

## 6b. Sync: one turn, one state, one voice

- [ ] Ask something with a long answer, by voice. The word under the orb goes listening → thinking → (blank while it
      speaks) → listening. During a task it says "working" and the tool's name.
- [ ] Type a long question in the HUD and, while Jarvis is still thinking, type "what time is it": only the time is answered.
- [ ] "Set a timer for 10 seconds", then ask for a long story: the timer waits for the story to end (or for a silent
      gap) and never plays over it.
- [ ] "Delete test.txt" (a throwaway file on the Desktop). Instead of answering, ask "what time is it", then say "yes":
      Jarvis says nothing is waiting, and the file is still there.
- [ ] Ask again, then press **Esc** in the HUD (or say "stop"), then "yes": the file is still there.
- [ ] Ask again and wait a minute: the Yes / No buttons disappear by themselves.
- [ ] Ask again, and press Ctrl+R in the HUD (or Reload in the tray) while it waits: the question and its buttons come back.
- [ ] With Telegram set up: ask on the PC, answer "yes" from the phone: refused.

## 6c. Sending and honest answers

Do the first check before any real message. Opening a chat marks its messages as read.

- [ ] In a terminal: `python -m skills.whatsapp --check "Full Name"` → "Matches: yes" and the message box is read.
      Nothing is typed in the chat or sent. If it says NO, sending to that person is refused.
- [ ] "Message <name> that this is a test" → "To <name>: … Send it?" → "no" → "I haven't sent it", and nothing is typed.
- [ ] Same again, but answer "yes, but say hello" → it reads the new text and asks again. Say "no".
- [ ] Only when you're happy with the above: one real message to someone who expects it, one "yes".
      It says "sent" only when the message is in the chat, otherwise that it couldn't confirm it.
- [ ] "Is that the shortest route?" → either a fresh lookup, or it says it didn't look one up. No made-up distances.

## 6d. Speech-to-text on your own voice

Close Jarvis first, or it will carry the commands out.

- [ ] `python -m scripts.stt_compare record` → 20 commands (7 English, 6 Hindi, 7 Hinglish), about 4 minutes.
      Use your usual seat and voice. Stop with q any time; running it again carries on. `--only 7` redoes one.
- [ ] `python -m scripts.stt_compare compare` → a table of what each engine understood and how long it took, also in
      `data/stt_test/results.md`. The recordings go to Groq only, or also to Gemini with `--gemini`.

## 7. World dashboard

- [ ] "What's happening in the world" opens the full-screen dashboard: headline cards with images,
      a dark map with markers, NIFTY/SENSEX/BTC sparklines, sports, weather and the bottom ticker.
- [ ] "Tell me more about the second news": card 2 expands and Jarvis reads its summary.
- [ ] "Close": back to the HUD.
- [ ] Turn Wi-Fi off and open the dashboard: each widget shows "unavailable" on its own, nothing crashes.

## 8. HUD

- [ ] Ctrl+Shift+J hides and shows the HUD. If another app owns that shortcut, the console prints
      the fallback (Ctrl+Alt+J).
- [ ] Tray icon: Show / Minimal / Hide / Reload / Quit all work.
- [ ] "Dark mode", "minimal mode", "normal mode", "hide the HUD" (voice).
- [ ] "Coding mode on": the HUD goes minimal and non-critical alerts become banners only.
      "Coding mode off" restores normal mode.
- [ ] Close the `Jarvis Core` console window: the HUD shows CORE OFFLINE and a toast. Run
      `launch_jarvis.bat` again: the HUD reconnects by itself.

## 9. Proactive

- [ ] Unplug the charger when the battery is at or below 20%: a banner appears and an alert is
      spoken, but only when you're not mid-conversation.
- [ ] First launch of the day: you hear the morning briefing (weather, calendar, unread mail) once.
- [ ] After 3 or more mornings of saying the same command around the same hour, Jarvis suggests it.

## 10. Accounts (after adding credentials)

- [ ] Gmail: "check my emails" → 2-sentence summary. "Draft an email to rahul about the meeting"
      → a draft appears in Gmail Drafts. Then "send it" → Jarvis asks to confirm → "yes" → sent.
- [ ] Calendar: "what's on my calendar today", then "add standup tomorrow at 10 am" → confirm → it
      appears in Google Calendar.
- [ ] Files: "pull up my ML notes" opens the best match (indexing runs in the background about
      1 minute after startup).

## 11. Soak

- [ ] Leave it running for a workday. `data/logs/jarvis.log` should show no `Traceback`, and
      `data/logs/supervisor.log` should show no restarts.
