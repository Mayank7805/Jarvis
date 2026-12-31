"""
skills/email_skill.py — Gmail: summarize inbox, draft, send (send needs confirmation).

Backend: IMAP (read + save drafts) and SMTP (send) with a Google App Password
from .env — no Google Cloud project needed.
    GMAIL_ADDRESS=you@gmail.com
    GMAIL_APP_PASSWORD=16-char app password (https://myaccount.google.com/apppasswords)

Contacts: data/contacts.json  {"rahul": "rahul@example.com", ...}
"""

from __future__ import annotations

import email
import email.utils
import imaplib
import json
import logging
import os
import re
import smtplib
import ssl
import time
from email.header import decode_header, make_header
from email.message import EmailMessage

from core.agent.registry import ToolResult
from core.config import PROJECT_ROOT

log = logging.getLogger(__name__)
CONTACTS_FILE = PROJECT_ROOT / "data" / "contacts.json"
EMAIL_RE = re.compile(r"^[\w.%+-]+@[\w.-]+\.[a-z]{2,}$", re.I)


def _creds() -> tuple[str, str] | None:
    addr, pw = os.getenv("GMAIL_ADDRESS", "").strip(), os.getenv("GMAIL_APP_PASSWORD", "").replace(" ", "").strip()
    return (addr, pw) if addr and pw else None


NOT_CONFIGURED = ToolResult(False, "Email isn't set up yet. Add GMAIL_ADDRESS and a Gmail app password to the .env file.")


def resolve_recipient(name_or_email: str) -> str | None:
    s = (name_or_email or "").strip().strip(".").lower()
    s = re.sub(r"\s+at\s+", "@", s).replace(" dot ", ".")  # spoken "rahul at gmail dot com"
    s = s.replace(" ", "") if "@" in s else s
    if EMAIL_RE.match(s):
        return s
    try:
        contacts = {k.lower(): v for k, v in json.loads(CONTACTS_FILE.read_text(encoding="utf-8")).items()}
    except Exception:
        contacts = {}
    return contacts.get(s)


def _decode(value: str | None) -> str:
    try:
        return str(make_header(decode_header(value or "")))
    except Exception:
        return value or ""


def _body_text(msg: email.message.Message, limit: int = 600) -> str:
    part = None
    if msg.is_multipart():
        for p in msg.walk():
            if p.get_content_type() == "text/plain" and "attachment" not in str(p.get("Content-Disposition", "")):
                part = p
                break
    else:
        part = msg
    if part is None:
        return ""
    try:
        text = part.get_payload(decode=True).decode(part.get_content_charset() or "utf-8", errors="replace")
    except Exception:
        return ""
    return re.sub(r"\s+", " ", text)[:limit]


def fetch_unread(count: int = 5) -> list[dict]:
    creds = _creds()
    if not creds:
        raise PermissionError("not configured")
    with imaplib.IMAP4_SSL("imap.gmail.com", timeout=15) as imap:
        imap.login(*creds)
        imap.select("INBOX", readonly=True)  # readonly: summarizing must not mark mail as read
        _, data = imap.search(None, "UNSEEN")
        ids = data[0].split()[-count:][::-1]
        out = []
        for i in ids:
            _, msg_data = imap.fetch(i, "(BODY.PEEK[])")
            msg = email.message_from_bytes(msg_data[0][1])
            out.append({"from": email.utils.parseaddr(_decode(msg["From"]))[0] or _decode(msg["From"]),
                        "subject": _decode(msg["Subject"]), "snippet": _body_text(msg, 300)})
        return out


def summarize_inbox(count: int = 5) -> ToolResult:
    try:
        mails = fetch_unread(count)
    except PermissionError:
        return NOT_CONFIGURED
    except imaplib.IMAP4.error as e:
        return ToolResult(False, f"Gmail rejected the login. Check the app password. ({e})")
    except Exception as e:
        return ToolResult(False, f"I couldn't reach Gmail: {e}")
    if not mails:
        return ToolResult(True, "No unread emails. Inbox zero.", data=[])
    listing = "\n".join(f"- From {m['from']}: {m['subject']} — {m['snippet'][:160]}" for m in mails)
    try:
        from core.services import services
        summary = services.get_gemini().chat(
            f"Summarize these {len(mails)} unread emails for me in at most 2 spoken sentences. "
            f"Mention who needs a reply.\n{listing}", history=[])
    except Exception:
        summary = f"You have {len(mails)} unread emails, latest from " + ", ".join(m["from"] for m in mails[:3]) + "."
    return ToolResult(True, summary, data=mails)


def compose(to: str, about: str, lang: str = "en") -> dict:
    """Use Gemini to write subject + body. Returns {"subject", "body"}."""
    from core.config import get_config
    from core.services import services
    name = get_config().user.name
    lang_note = {"hi": "Write it in Hindi.", "hinglish": "Write it in Hinglish."}.get(lang, "")
    out = services.get_gemini().generate_json(
        f"Write a short, friendly, professional email to {to} about: {about}. Sign it as {name}. {lang_note} "
        'Return JSON {"subject": "...", "body": "..."}.',
        system="You write concise emails. Output only JSON.",
    )
    return {"subject": str(out.get("subject", "Hello"))[:150], "body": str(out.get("body", about))}


def save_draft(to: str, subject: str, body: str) -> bool:
    creds = _creds()
    if not creds:
        return False
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = creds[0], to, subject
    msg.set_content(body)
    try:
        with imaplib.IMAP4_SSL("imap.gmail.com", timeout=15) as imap:
            imap.login(*creds)
            imap.append('"[Gmail]/Drafts"', "\\Draft", imaplib.Time2Internaldate(time.time()), msg.as_bytes())
        return True
    except Exception as e:
        log.warning("Saving Gmail draft failed: %s", e)
        return False


def draft_email(to: str, about: str, lang: str = "en") -> ToolResult:
    addr = resolve_recipient(to)
    try:
        draft = compose(to, about, lang)
    except Exception as e:
        return ToolResult(False, f"I couldn't write the draft: {e}")
    saved = save_draft(addr, draft["subject"], draft["body"]) if addr else False
    from core.services import services
    services.state["last_email_draft"] = {"to": addr or to, "subject": draft["subject"], "body": draft["body"]}
    _show_draft(addr or to, draft["subject"], draft["body"])
    where = " and saved it to your Gmail drafts" if saved else ""
    missing = "" if addr else f" I don't have an email address for {to} yet."
    return ToolResult(True, f"I drafted an email to {to}, subject {draft['subject']}{where}.{missing} Say send it when you're ready.",
                      data=draft)


def _show_draft(to: str, subject: str, body: str) -> None:
    try:
        from server.event_bus import event_bus
        event_bus.broadcast("content_update", {"type": "draft", "payload": {"to": to, "subject": subject, "body": body}})
    except Exception:
        pass


def send_email(to: str, subject: str, body: str) -> ToolResult:
    creds = _creds()
    if not creds:
        return NOT_CONFIGURED
    addr = resolve_recipient(to)
    if not addr:
        return ToolResult(False, f"I don't have an email address for {to}. Add it to data/contacts.json or say the address.")
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = creds[0], addr, subject or "Message from Jarvis"
    msg.set_content(body)
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ssl.create_default_context(), timeout=20) as s:
            s.login(*creds)
            s.send_message(msg)
    except smtplib.SMTPAuthenticationError:
        return ToolResult(False, "Gmail rejected the login. The app password in .env looks wrong.")
    except Exception as e:
        return ToolResult(False, f"Sending failed: {e}")
    return ToolResult(True, f"Email sent to {to}.", verified=True)


def send_last_draft() -> ToolResult:
    from core.services import services
    d = services.state.get("last_email_draft")
    if not d:
        return ToolResult(False, "There's no draft to send.")
    return send_email(d["to"], d["subject"], d["body"])
