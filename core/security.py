"""
core/security.py — A security code (PIN) for the actions where a "yes" from anyone in the room is not enough:
placing or closing trades, and unlocking / opening doors, gates and the garage.

Jarvis obeys any voice that says "Hey Jarvis" (a guest, the TV, a video). For these actions it asks for the
code instead of a yes; the code can be spoken ("one two three four", "ek do teen char") or typed in the HUD.
Three wrong codes lock them for 10 minutes. Only a salted PBKDF2 hash is stored (data/security.json, never
committed). Set it with:   venv\\Scripts\\python -m core.security --set-pin
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import threading
import time
from pathlib import Path

log = logging.getLogger(__name__)

PATH = Path(__file__).resolve().parent.parent / "data" / "security.json"
MAX_TRIES = 3
LOCK_S = 10 * 60
_ITER = 200_000
_lock = threading.Lock()
_fails: list[float] = []
_locked_until = 0.0

_DIGITS = {"zero": "0", "oh": "0", "o": "0", "shunya": "0", "one": "1", "won": "1", "ek": "1", "two": "2",
           "to": "2", "too": "2", "do": "2", "three": "3", "teen": "3", "tin": "3", "four": "4", "for": "4",
           "char": "4", "chaar": "4", "five": "5", "paanch": "5", "panch": "5", "six": "6", "chhe": "6", "che": "6",
           "chah": "6", "seven": "7", "saat": "7", "sat": "7", "eight": "8", "ate": "8", "aath": "8", "aat": "8",
           "nine": "9", "nau": "9", "no": None}
_PROTECTED_DEVICE = re.compile(r"\b(door|gate|garage|lock|main|shutter)\b", re.I)


def protected(tool: str, args: dict | None) -> str | None:
    """'trading' / 'home security' when this action needs the code, else None."""
    args = args or {}
    if tool in ("market_order", "market_close"):
        return "trading"
    if tool == "home_control":
        action = str(args.get("action", "")).lower()
        device = str(args.get("device", ""))
        if action == "unlock" or (action in ("open", "toggle", "position") and _PROTECTED_DEVICE.search(device)):
            return "home security"
    return None


def has_pin() -> bool:
    return PATH.exists()


def _hash(pin: str, salt: bytes) -> str:
    return hashlib.pbkdf2_hmac("sha256", pin.encode(), salt, _ITER).hex()


def set_pin(pin: str) -> None:
    if not re.fullmatch(r"\d{4,8}", pin or ""):
        raise ValueError("The code must be 4 to 8 digits.")
    salt = secrets.token_bytes(16)
    PATH.parent.mkdir(parents=True, exist_ok=True)
    PATH.write_text(json.dumps({"salt": salt.hex(), "hash": _hash(pin, salt), "iterations": _ITER}), encoding="utf-8")


def spoken_digits(text: str) -> str:
    """'one two three four' / '1 2 3 4' / '1234' / 'ek do teen char' -> '1234'."""
    out = []
    for w in re.findall(r"\d+|[a-z]+", (text or "").lower()):
        if w.isdigit():
            out.append(w)
        elif _DIGITS.get(w):
            out.append(_DIGITS[w])
    return "".join(out)


def verify(text: str) -> str:
    """'ok', 'wrong' (tries left) or 'locked'."""
    global _locked_until
    with _lock:
        now = time.time()
        if now < _locked_until:
            return "locked"
        try:
            d = json.loads(PATH.read_text(encoding="utf-8"))
            good = hmac.compare_digest(_hash(spoken_digits(text), bytes.fromhex(d["salt"])), d["hash"])
        except Exception as e:  # noqa: BLE001 - unreadable file: refuse
            log.error("Security code check failed: %s", e)
            good = False
        if good:
            _fails.clear()
            return "ok"
        _fails[:] = [t for t in _fails if now - t < LOCK_S] + [now]
        log.warning("Wrong security code (%d of %d)", len(_fails), MAX_TRIES)
        if len(_fails) >= MAX_TRIES:
            _locked_until = now + LOCK_S
            _fails.clear()
            return "locked"
        return "wrong"


def _cli() -> None:
    import argparse
    import getpass
    p = argparse.ArgumentParser(description="Jarvis security code for trades and unlocking doors")
    p.add_argument("--set-pin", action="store_true", help="set or change the code")
    p.add_argument("--clear", action="store_true", help="remove the code (trades and unlocking are then refused)")
    a = p.parse_args()
    if a.clear:
        PATH.unlink(missing_ok=True)
        print("Security code removed. Trades and unlocking will be refused until you set a new one.")
    elif a.set_pin:
        pin = getpass.getpass("New code (4-8 digits, not shown): ").strip()
        if pin != getpass.getpass("Again: ").strip():
            raise SystemExit("The two codes don't match. Nothing changed.")
        set_pin(pin)
        print("Security code set. Jarvis will ask for it before trades and unlocking doors or gates.")
    else:
        print("Security code is", "set." if has_pin() else "NOT set (python -m core.security --set-pin).")


if __name__ == "__main__":
    _cli()
