"""
scripts/stt_compare.py — Record 20 commands in your own voice, then compare the speech-to-text engines on them.

    python -m scripts.stt_compare record            about 4 minutes; stop any time, it carries on where you left off
    python -m scripts.stt_compare record --only 7   record one again
    python -m scripts.stt_compare compare           about 3 minutes; Groq large-v3, Groq turbo and local Whisper
    python -m scripts.stt_compare compare --gemini  also Gemini (uses up to 20 of its small daily free quota)

Close Jarvis first, or it will hear the commands and carry them out. Recording stays on this PC, in data/stt_test/
(git-ignored). `compare` sends the clips to Groq, as Jarvis does with everything you say, and to Gemini only with
--gemini. Nothing is changed in Jarvis: the result is a table on screen and data/stt_test/results.md.
"""

from __future__ import annotations

import argparse
import difflib
import json
import re
import statistics
import sys
import time
import wave
from pathlib import Path

import numpy as np

from core.config import PROJECT_ROOT, get_config

FOLDER = PROJECT_ROOT / "data" / "stt_test"
RATE = 16000
END_SILENCE_S = 2.0            # recording stops after this much silence, so your pauses are never cut
GROQ_GAP_S = 3.1               # between any two Groq calls: the free limit is about 20 a minute
ANSWERS = {7, 20}              # said while Jarvis is waiting for a yes or no: it listens with its yes/no settings then

# (language, what to say, words that must be understood for the command to work; a|b = either spelling)
COMMANDS: list[tuple[str, str, list[str]]] = [
    ("English", "Jarvis, open Chrome and search for flights to Mumbai", ["open", "chrome", "flights?", "mumbai|bombay"]),
    ("English", "Set the volume to thirty five percent", ["volume", "35|thirty ?five"]),
    ("English", "Remind me at quarter past six to call the bank", ["remind", "quarter past (six|6)|6 ?15|six fifteen", "call", "bank"]),
    ("English", "Pair the TV", ["pair", "tv|t v|television"]),
    ("English", "What's the trend on Bitcoin on the four hour chart?", ["trend", "bitcoin|btc", "(four|4) ?(hours?|h|hr)", "chart"]),
    ("English", "Send a message to Rahul that I am running late", ["send", "message", "rahul", "running", "late"]),
    ("English", "No, change it to three p.m.", ["no", "change", "3|three"]),
    ("Hindi", "Aaj mausam kaisa hai?", ["aa?j", "mausam|mosam|mausum", "kais[ae]"]),
    ("Hindi", "Kal subah saat baje ka alarm laga do", ["kal", "suba+h?", "7|sa+t", "alarm|alaram", "laga+"]),
    ("Hindi", "Mujhe ek chutkula sunao", ["mujh?e", "chut?k[aeu]?la", "suna+o?"]),
    ("Hindi", "Kamre ki batti band kar do", ["kamre", "bat+[iy]|bat+ee", "band|bandh"]),
    ("Hindi", "Rahul ko bolo main das minute mein aa raha hoon", ["rahul", "bolo", "10|das|dus", "minute?s?", "a+ ?ra+(ha+)?"]),
    ("Hindi", "Awaaz thodi kam karo", ["a+wa+[zj]", "kam", "kar|karo"]),
    ("Hinglish", "Notepad kholo aur meeting ke notes likho", ["notepad", "khol+o", "meeting", "notes?", "likho"]),
    ("Hinglish", "YouTube pe Arijit Singh ke gaane chalao", ["youtube", "arij[ie]+t", "ga+ne", "chala+[ou]?"]),
    ("Hinglish", "Bitcoin ka four hour chart dikhao", ["bitcoin|btc", "(four|4) ?(hours?|h|hr)", "chart", "dikha+o?"]),
    ("Hinglish", "TV pe Netflix laga do", ["tv|t v", "netflix", "laga+"]),
    ("Hinglish", "Mera next meeting kitne baje hai?", ["next", "meeting", "kitne", "ba+je"]),
    ("Hinglish", "Bedroom ki light off kar do", ["bedroom", "lights?", "off"]),
    ("Hinglish", "Haan, bhej do", ["ha+n?", "bh?ej|bhejo"]),
]


# ── recording ────────────────────────────────────────────────────────────

def clip_path(i: int) -> Path:
    return FOLDER / f"{i:02d}.wav"


def save_wav(path: Path, audio: np.ndarray) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes((np.clip(audio, -1, 1) * 32767).astype(np.int16).tobytes())


def load_wav(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as w:
        return np.frombuffer(w.readframes(w.getnframes()), np.int16).astype(np.float32) / 32767


def record_one(stream, threshold: float, block: int = 1024, wait_s: float = 8.0, max_s: float = 20.0) -> np.ndarray | None:
    """One command, with half a second before it and all the silence after it. None = nobody spoke."""
    from core.audio_capture import rms
    frames: list[np.ndarray] = []
    loud, started, quiet = 0, None, 0.0
    step = block / RATE
    while True:
        chunk = stream.read(block)[0][:, 0].copy()
        frames.append(chunk)
        level = rms(chunk)
        if started is None:
            loud = loud + 1 if level >= threshold else 0
            if loud >= 2:
                started = max(0, len(frames) - 2 - int(0.5 / step))
            elif len(frames) * step >= wait_s:
                return None
            continue
        quiet = quiet + step if level < threshold * 0.6 else 0.0
        if quiet >= END_SILENCE_S or (len(frames) - started) * step >= max_s:
            return np.concatenate(frames[started:])


def jarvis_running() -> bool:
    import socket
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", get_config().server.port)) == 0


def record(only: int | None = None) -> None:
    if jarvis_running():
        sys.exit("Jarvis is running and would carry these commands out. Close it first, then run this again.")
    import sounddevice as sd
    from core.audio_capture import calibrate_silence_threshold, open_input_stream
    todo = [only] if only else [i for i in range(1, len(COMMANDS) + 1) if not clip_path(i).exists()]
    if not todo:
        print("All 20 are recorded. Next: python -m scripts.stt_compare compare   (record one again: record --only 7)")
        return
    print("Sit where you normally talk to Jarvis and speak as you normally do.\n"
          f"Press Enter, wait for 'Speak now', say the line. It stops by itself {END_SILENCE_S:.0f} seconds after you finish.\n")
    input("Stay quiet for a second while I measure the room. Press Enter to start... ")
    a = get_config().audio
    threshold = calibrate_silence_threshold(sample_rate=RATE, multiplier=a.silence_multiplier)
    for i in todo:
        lang, say, _ = COMMANDS[i - 1]
        while True:
            print(f"\n[{i}/{len(COMMANDS)}] {lang}:   {say}")
            input("    Enter when ready... ")
            time.sleep(0.4)                          # the key press itself
            with open_input_stream(retries=2, samplerate=RATE, channels=1, dtype="float32", blocksize=1024) as stream:
                print("    Speak now")
                audio = record_one(stream, threshold)
            if audio is None:
                print("    I didn't hear anything. Try again, a little closer to the mic.")
                continue
            print(f"    Got {len(audio) / RATE - END_SILENCE_S:.1f} seconds.")
            answer = input("    Enter = keep, p = play it, r = record again, q = stop here: ").strip().lower()
            if answer == "p":
                sd.play(audio, RATE)
                sd.wait()
                answer = input("    Enter = keep, r = record again, q = stop here: ").strip().lower()
            if answer == "r":
                continue
            save_wav(clip_path(i), audio)
            (FOLDER / "room.json").write_text(json.dumps({"threshold": threshold}), encoding="utf-8")
            break
        if answer == "q":
            print("Stopped. Run it again to carry on.")
            return
    print("\nDone. Next: python -m scripts.stt_compare compare")


# ── comparing ────────────────────────────────────────────────────────────

def as_jarvis_sends_it(audio: np.ndarray, silence_s: float) -> np.ndarray:
    """Jarvis stops recording after `silence_s`; the clips have more silence than that."""
    extra = int(max(0.0, END_SILENCE_S - silence_s) * RATE)
    return audio[:-extra] if 0 < extra < len(audio) - RATE // 2 else audio


def words(text: str) -> list[str]:
    t = re.sub(r"['’]", "", (text or "").lower())
    return re.findall(r"[^\W_]+", re.sub(r"(?<=\d)(?=[a-z])", " ", re.sub(r"\b([ap])\. ?m\b", r"\1m", t)))      # 3pm = 3 p.m.


def understood(text: str, keys: list[str]) -> bool:
    """Every word the command needs is there (spelling variants allowed)."""
    t = " ".join(words(text))
    plain = re.sub(r"ay\b", "e", re.sub(r"([aeiou])\1+", r"\1", t))          # bajay / baaje = baje, doo = do
    return bool(t) and all(re.search(rf"\b(?:{k})\b", t) or re.search(rf"\b(?:{k})\b", plain) for k in keys)


def word_errors(said: str, heard: str) -> float:
    """Share of words wrong, missing or added. Close spellings (kholo / kolo) count as right."""
    a, b = words(said), words(heard)

    def same(x: str, y: str) -> bool:
        return x == y or (min(len(x), len(y)) >= 3 and difflib.SequenceMatcher(None, x, y).ratio() >= 0.75)
    row = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        prev, row[0] = row[0], i
        for j, y in enumerate(b, 1):
            prev, row[j] = row[j], min(row[j] + 1, row[j - 1] + 1, prev + (not same(x, y)))
    return row[-1] / max(1, len(a))


def build_engines(gemini: bool = False) -> dict:
    """name -> function(audio, answering) -> (text, why Jarvis would drop it). The same prompts, language and filters as Jarvis."""
    from core.stt import _ANSWER_PROMPT, STT, _accept_groq, _to_wav_bytes
    c = get_config().stt
    print("Loading local Whisper (up to a minute)...")
    stt = STT(model_size=c.model, device=c.device, compute_type=c.compute_type, beam_size=c.beam_size,
              no_speech_threshold=c.no_speech_threshold, language=c.language, initial_prompt=c.initial_prompt,
              cpu_threads=c.cpu_threads, engine="groq", cloud_models=c.cloud_models, cloud_timeout_s=c.cloud_timeout_s,
              groq_model=c.groq_model, groq_language=c.groq_language, vocabulary=c.vocabulary)
    engines = {}
    last = [0.0]                                     # both Groq models count towards one limit

    def groq(model: str):
        def run(audio, answering):
            for attempt in range(4):
                time.sleep(max(0.0, last[0] + GROQ_GAP_S - time.monotonic()))
                last[0] = time.monotonic()
                t0 = time.perf_counter()
                try:
                    r = stt._groq.transcribe(_to_wav_bytes(audio), prompt=_ANSWER_PROMPT if answering else stt._groq_prompt,
                                             model=model, language=c.groq_language, verbose=True, timeout=15)
                except Exception as e:  # noqa: BLE001
                    if "429" not in str(e) or attempt == 3:
                        raise
                    print("    Groq's per-minute limit: waiting 15 seconds...")
                    time.sleep(15)
                    continue
                took = time.perf_counter() - t0      # only the call that worked: waiting is not its speed
                return r.get("text") or "", _accept_groq(r, expect_answer=answering)[2], took
        return run
    if stt._groq is not None:
        for m in dict.fromkeys([c.groq_model, "whisper-large-v3", "whisper-large-v3-turbo"]):
            engines[f"Groq {m.replace('whisper-', '')}"] = groq(m)
    else:
        print("No GROQ_API_KEY: skipping Groq.")

    def timed(fn):
        def run(audio, _answering):
            t0 = time.perf_counter()
            return fn(audio) or "", "", time.perf_counter() - t0
        return run
    try:
        stt.model
        engines[f"Local {c.model}"] = timed(stt._transcribe_local)
    except RuntimeError as e:
        print(f"Local Whisper is not available: {e}")
    if gemini and stt._cloud is not None:
        engines["Gemini"] = timed(stt._transcribe_cloud)
    return engines


def compare(engines: dict, clips: dict[int, np.ndarray]) -> list[dict]:
    rows = []
    for i, audio in clips.items():
        lang, said, keys = COMMANDS[i - 1]
        for name, run in engines.items():
            row = {"n": i, "lang": lang, "said": said, "engine": name, "seconds": None, "error": ""}
            try:
                heard, dropped, took = run(audio, i in ANSWERS)
                row.update(heard=heard, dropped=dropped, seconds=took, ok=not dropped and understood(heard, keys),
                           errors=word_errors(said, "" if dropped else heard))
            except Exception as e:  # noqa: BLE001 - offline, quota: shown in the table, not counted as a mishearing
                row.update(heard="", dropped="", ok=None, errors=None, error=str(e)[:100])
            rows.append(row)
        print(f"  {i}/{len(COMMANDS)}")
    return rows


def report(rows: list[dict]) -> str:
    out = ["# Speech-to-text on your own voice", "",
           "Understood = every word the command needs was heard. Word errors allow for Roman spelling (kholo / kolo).", "",
           "| Engine | Understood | English | Hindi | Hinglish | Word errors | Typical time | Slowest | Failed calls |",
           "|---|---|---|---|---|---|---|---|---|"]
    for name in dict.fromkeys(r["engine"] for r in rows):
        mine = [r for r in rows if r["engine"] == name]
        done = [r for r in mine if r["ok"] is not None]

        def share(lang: str | None = None) -> str:
            some = [r for r in done if lang in (None, r["lang"])]
            return f"{sum(r['ok'] for r in some)}/{len(some)}"
        t = [r["seconds"] for r in done]
        out.append(f"| {name} | {share()} | {share('English')} | {share('Hindi')} | {share('Hinglish')} | " + (
            f"{100 * statistics.mean(r['errors'] for r in done):.0f}% | {statistics.median(t):.2f} s | {max(t):.2f} s"
            if done else "- | - | -") + f" | {len(mine) - len(done)} |")
    out += ["", "| # | Language | You said | Engine | Heard | Result |", "|---|---|---|---|---|---|"]
    for r in rows:
        result = f"failed: {r['error']}" if r["ok"] is None else "ok" if r["ok"] else (
            f"dropped ({r['dropped']})" if r["dropped"] else "wrong")
        cells = [str(r["n"]), r["lang"], r["said"], r["engine"], r["heard"], result]
        out.append("| " + " | ".join(x.replace("|", "/").replace("\n", " ").strip() for x in cells) + " |")
    return "\n".join(out) + "\n"


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    p = argparse.ArgumentParser(description="Record your own voice and compare speech-to-text engines.")
    sub = p.add_subparsers(dest="what", required=True)
    sub.add_parser("record").add_argument("--only", type=int, choices=range(1, len(COMMANDS) + 1), metavar="N")
    sub.add_parser("compare").add_argument("--gemini", action="store_true")
    a = p.parse_args()
    if a.what == "record":
        try:
            record(a.only)
        except (KeyboardInterrupt, EOFError):
            print("\nStopped. What you kept is saved; run it again to carry on.")
        return
    from dotenv import load_dotenv
    load_dotenv(PROJECT_ROOT / ".env")
    clips = {i: as_jarvis_sends_it(load_wav(clip_path(i)), get_config().audio.silence_duration)
             for i in range(1, len(COMMANDS) + 1) if clip_path(i).exists()}
    if not clips:
        sys.exit("Nothing recorded yet. First: python -m scripts.stt_compare record")
    if len(clips) < len(COMMANDS):
        print(f"Only {len(clips)} of {len(COMMANDS)} are recorded; comparing those.")
    text = report(compare(build_engines(a.gemini), clips))
    (FOLDER / "results.md").write_text(text, encoding="utf-8")
    print("\n" + text + f"\nSaved in {FOLDER / 'results.md'}")


if __name__ == "__main__":
    main()
