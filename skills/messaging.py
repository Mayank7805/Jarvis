"""
skills/messaging.py — Draft messages (WhatsApp/SMS/Slack style) with Gemini.

The draft is shown on the HUD and copied to the clipboard so the user can
paste it anywhere. Nothing is sent automatically.
"""

from __future__ import annotations

from core.agent.registry import ToolResult


def draft_message(recipient: str, intent: str, tone: str = "friendly", lang: str = "en") -> ToolResult:
    from core.services import services
    lang_note = {"hi": "Write in Hindi (Devanagari).", "hinglish": "Write in casual Hinglish (Roman script)."}.get(lang, "Write in English.")
    try:
        text = services.get_gemini().chat(
            f"Write a short {tone} chat message to {recipient}: {intent}. {lang_note} "
            "Output only the message text, no quotes, at most 3 sentences.", history=[])
    except Exception as e:
        return ToolResult(False, f"I couldn't draft that right now: {e}")
    text = text.strip().strip('"')
    try:
        import pyperclip
        pyperclip.copy(text)
    except Exception:
        pass
    try:
        from server.event_bus import event_bus
        event_bus.broadcast("content_update", {"type": "draft", "payload": {"to": recipient, "subject": "", "body": text}})
    except Exception:
        pass
    services.state["last_message_draft"] = {"to": recipient, "body": text}
    return ToolResult(True, f"Here's the draft for {recipient}: {text} It's copied to your clipboard.", data=text)
