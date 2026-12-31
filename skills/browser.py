"""
skills/browser.py — Jarvis's own browser (Playwright driving the installed Microsoft Edge).

It uses a separate profile in data/browser_profile, so logins you do there persist across
restarts but your personal browser is never touched. The model reads pages as text plus a
numbered list of links/buttons/fields, then clicks or types by number or visible text.

Playwright's sync API is bound to the thread that started it, so every call runs on one
dedicated worker thread. Clicks on buy / pay / send / delete style targets need a "yes".
"""

from __future__ import annotations

import logging
import queue
import re
import threading
from concurrent.futures import Future

from core.agent.registry import Safety, ToolResult
from core.config import PROJECT_ROOT

log = logging.getLogger(__name__)

PROFILE_DIR = PROJECT_ROOT / "data" / "browser_profile"
TEXT_LIMIT = 3500
MAX_ELEMENTS = 80

_RISKY = re.compile(r"\b(buy|pay|purchase|checkout|check out|place order|order now|send|transfer|delete|remove|"
                    r"unsubscribe|subscribe|book now|post|publish|submit|confirm)\b", re.I)

# Tags visible interactive elements with data-jid and returns their labels.
_TAG_JS = """
(max) => {
  document.querySelectorAll('[data-jid]').forEach(e => e.removeAttribute('data-jid'));
  const sel = 'a[href], button, input:not([type=hidden]), textarea, select, [role=button], [role=link], ' +
              '[role=tab], [role=menuitem], [role=checkbox], [role=option], [contenteditable=true], [onclick]';
  const out = [];
  for (const el of document.querySelectorAll(sel)) {
    const r = el.getBoundingClientRect();
    const st = getComputedStyle(el);
    if (r.width < 2 || r.height < 2 || st.visibility === 'hidden' || st.display === 'none') continue;
    if (r.bottom < 0 || r.top > innerHeight * 2.5) continue;
    let label = (el.getAttribute('aria-label') || el.innerText || el.value || el.placeholder ||
                 el.title || el.alt || el.name || '').trim().replace(/\\s+/g, ' ').slice(0, 70);
    const tag = el.tagName.toLowerCase();
    const type = tag === 'input' ? (el.type || 'text') : (el.getAttribute('role') || tag);
    if (!label && tag !== 'input' && tag !== 'textarea') continue;
    out.push({i: out.length + 1, type, label, value: (tag === 'input' || tag === 'textarea') ? (el.value || '').slice(0, 40) : ''});
    el.setAttribute('data-jid', String(out.length));
    if (out.length >= max) break;
  }
  return out;
}
"""


class _BrowserWorker:
    def __init__(self) -> None:
        self._q: queue.Queue = queue.Queue()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self.pw = None
        self.ctx = None
        self.labels: dict[int, str] = {}

    def _run(self) -> None:
        while True:
            fn, fut = self._q.get()
            if fut.set_running_or_notify_cancel():
                try:
                    fut.set_result(fn(self))
                except Exception as e:  # noqa: BLE001
                    fut.set_exception(e)

    def call(self, fn, timeout: float = 45.0):
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._run, name="browser", daemon=True)
                self._thread.start()
        fut: Future = Future()
        self._q.put((fn, fut))
        return fut.result(timeout=timeout)

    # runs on the worker thread
    def page(self):
        if self.ctx is not None:
            try:
                pages = [p for p in self.ctx.pages if not p.is_closed()]
                if pages:
                    return pages[-1]
                return self.ctx.new_page()
            except Exception:
                self.ctx = None   # the user closed the browser window
        if self.pw is None:
            from playwright.sync_api import sync_playwright
            self.pw = sync_playwright().start()
        PROFILE_DIR.mkdir(parents=True, exist_ok=True)
        last_err = None
        for channel in ("chrome", "msedge", None):   # Chrome if installed (users ask for it by name), else Edge
            try:
                kw = {"channel": channel} if channel else {}
                if _visible():
                    view = {"headless": False, "no_viewport": True, "args": ["--start-maximized"]}
                else:   # hidden: the user sees what Jarvis sees in the World Monitor, no window pops up
                    view = {"headless": True, "viewport": {"width": 1440, "height": 900}}
                self.ctx = self.pw.chromium.launch_persistent_context(str(PROFILE_DIR), **view, **kw)
                break
            except Exception as e:  # noqa: BLE001
                last_err = e
        if self.ctx is None:
            raise RuntimeError(f"Couldn't start a browser: {last_err}")
        self.ctx.set_default_timeout(8000)
        return self.ctx.pages[0] if self.ctx.pages else self.ctx.new_page()


_b = _BrowserWorker()


def _visible() -> bool:
    try:
        from core.config import get_config
        return bool(get_config().skills.browser_visible)
    except Exception:
        return False


def _mirror(page, title: str = "") -> None:
    """Show the hidden browser's current page in the World Monitor (runs on the browser thread)."""
    if _visible():
        return
    try:
        import time as _t

        from skills.monitor import show_image
        from skills.screenshot import SCREENSHOTS_DIR
        SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
        name = f"screenshot_browser_{int(_t.time() * 1000)}.png"
        page.screenshot(path=str(SCREENSHOTS_DIR / name))
        show_image(f"http://127.0.0.1:8765/screenshots/{name}", f"Jarvis is viewing · {title or page.title()[:60]}")
    except Exception as e:
        log.debug("monitor mirror failed: %s", e)


def _settle(page) -> None:
    try:
        page.wait_for_load_state("domcontentloaded", timeout=8000)
        page.wait_for_load_state("networkidle", timeout=1500)
    except Exception:
        pass


def _summary(page) -> str:
    return f"Page: {page.title()[:90]} ({page.url[:120]})"


def _locate(page, target: str):
    target = str(target).strip()
    if target.isdigit():
        loc = page.locator(f'[data-jid="{target}"]')
        if loc.count():
            return loc.first
        return None
    for getter in (lambda: page.get_by_role("button", name=target),
                   lambda: page.get_by_role("link", name=target),
                   lambda: page.get_by_label(target),
                   lambda: page.get_by_placeholder(target),
                   lambda: page.get_by_text(target)):
        try:
            loc = getter()
            if loc.count():
                return loc.first
        except Exception:
            continue
    return None


# ── tools ────────────────────────────────────────────────────────────────

_SEARCH_PAGE = re.compile(r"^https?://(www\.)?(google\.[a-z.]+/search|bing\.com/search|duckduckgo\.com/(html/)?\?|"
                          r"search\.yahoo\.com/search)", re.I)


def browser_open(url: str) -> ToolResult:
    u = url.strip()
    if not re.match(r"^[a-z]+://", u, re.I) and not re.match(r"^[\w-]+(\.[\w-]+)+(/\S*)?$", u):
        from skills.research import web_research      # search words, not an address
        return web_research(u)
    if _SEARCH_PAGE.match(u):
        # Google answers automated browsers with a captcha and headless Bing returns junk: search properly instead
        from urllib.parse import parse_qs, urlparse
        from skills.research import web_research
        q = (parse_qs(urlparse(u).query).get("q") or [""])[0]
        if q:
            return web_research(q)
    if not re.match(r"^[a-z]+://", u, re.I):
        u = f"https://{u}"

    def work(b):
        page = b.page()
        page.goto(u, wait_until="domcontentloaded", timeout=20000)
        _settle(page)
        try:
            page.bring_to_front()
        except Exception:
            pass
        _mirror(page)
        return ToolResult(True, f"Opened. {_summary(page)}. Call browser_read to see it.")
    return _b.call(work)


def browser_read() -> ToolResult:
    def work(b):
        page = b.page()
        _settle(page)
        els = page.evaluate(_TAG_JS, MAX_ELEMENTS)
        b.labels = {e["i"]: e["label"] for e in els}
        text = page.evaluate("() => document.body ? document.body.innerText : ''") or ""
        text = re.sub(r"\n\s*\n+", "\n", text).strip()[:TEXT_LIMIT]
        lines = [_summary(page), "", "TEXT:", text, "", "ELEMENTS (use the number to click or type):"]
        for e in els:
            extra = f" = '{e['value']}'" if e.get("value") else ""
            lines.append(f"[{e['i']}] {e['type']} '{e['label']}'{extra}")
        return ToolResult(True, "\n".join(lines), data={"url": page.url})
    return _b.call(work)


def browser_look(question: str) -> ToolResult:
    """Screenshot the page and let the vision model look at it: for charts, images, canvases and layouts
    that page text can't describe (a TradingView chart is a picture, not text)."""
    from core.services import services

    def shot(b):
        page = b.page()
        _settle(page)
        page.wait_for_timeout(1500)   # let charts/canvases finish drawing
        _mirror(page)
        return page.screenshot(type="jpeg", quality=85), page.title(), page.url
    img, title, url = _b.call(shot)
    prompt = (f"This is a screenshot of the web page '{title}' ({url}). {question}\n"
              "Describe only what is actually visible: read numbers, labels and axis values from the image. "
              "For a price chart, give the timeframe shown, the current price, the recent direction, the visible "
              "swing highs and lows, and where price sits relative to them. If something can't be seen, say so.")
    answer = services.get_gemini().vision(img, prompt, mime_type="image/jpeg")
    return ToolResult(bool(answer), answer or "The vision model returned nothing.")


# What a click or Enter on an element (or on the focused one) would do: is it a message box, and what is in it?
_DESCRIBE_JS = """
(el) => {
  el = el || document.activeElement || document.body;
  const tag = el.tagName.toLowerCase();
  const name = e => (e.getAttribute('aria-label') || e.getAttribute('placeholder') || e.getAttribute('data-placeholder') ||
                     (e.labels && e.labels[0] && e.labels[0].innerText) || e.name || '').trim().slice(0, 120);
  const isBox = e => e.tagName === 'TEXTAREA' || e.isContentEditable || e.getAttribute('role') === 'textbox';
  const read = e => ('value' in e && e.value !== undefined ? e.value : e.innerText || '').trim();
  const form = el.closest('form');
  const inForm = form ? [...form.querySelectorAll('textarea,[contenteditable=true],[role=textbox]')] : [];
  const button = tag === 'button' || el.getAttribute('role') === 'button' || (tag === 'input' && /submit|button|image/.test(el.type));
  const all = [...document.querySelectorAll('textarea,[contenteditable=true],[role=textbox]')];
  const box = isBox(el) ? el : (inForm.find(read) || inForm[0] || (button ? all.find(read) || all[0] : null));
  return {label: (el.getAttribute('aria-label') || el.innerText || el.value || el.title || '').trim().replace(/\\s+/g, ' ').slice(0, 80),
          button, in_text_box: isBox(el), box_label: box ? name(box) : name(el), text: box ? read(box) : read(el),
          submits_text: button && inForm.length > 0 && el.type !== 'button'};
}
"""


def describe_element(target: str = "") -> dict | None:
    """Used by core/agent/send_guard.py. None = the browser isn't open."""
    if _b.ctx is None:
        return None

    def work(b):
        page = b.page()
        out = {"title": page.title(), "url": page.url}
        loc = _locate(page, target) if target else None
        if target and loc is None:
            return {**out, "label": _b.labels.get(int(target), "") if target.isdigit() else target}
        return {**out, **(loc.evaluate(_DESCRIBE_JS) if loc is not None else page.evaluate(_DESCRIBE_JS, None))}
    return _b.call(work, timeout=10)


def browser_click(target: str) -> ToolResult:
    def work(b):
        page = b.page()
        loc = _locate(page, target)
        if loc is None:
            return ToolResult(False, f"No element '{target}' on the page. Call browser_read for current numbers.")
        loc.scroll_into_view_if_needed(timeout=4000)
        loc.click(timeout=6000)
        _settle(page)
        page = b.page()   # a click may open a new tab
        _mirror(page)
        return ToolResult(True, f"Clicked. {_summary(page)}")
    return _b.call(work)


def browser_type(target: str, text: str, submit: bool = False) -> ToolResult:
    def work(b):
        page = b.page()
        loc = _locate(page, target)
        if loc is None:
            return ToolResult(False, f"No field '{target}' on the page. Call browser_read for current numbers.")
        loc.fill(text, timeout=6000)
        if submit:
            loc.press("Enter")
            _settle(page)
        return ToolResult(True, f"Typed it{' and submitted' if submit else ''}. {_summary(b.page())}")
    return _b.call(work)


def browser_key(keys: str) -> ToolResult:
    def work(b):
        page = b.page()
        k = "+".join(p.strip().capitalize() if len(p.strip()) > 1 else p.strip() for p in keys.split("+"))
        k = k.replace("Ctrl", "Control").replace("Esc", "Escape").replace("Pgdn", "PageDown").replace("Pgup", "PageUp")
        page.keyboard.press(k)
        _settle(page)
        return ToolResult(True, f"Pressed {keys}. {_summary(page)}")
    return _b.call(work)


def browser_nav(action: str) -> ToolResult:
    def work(b):
        page = b.page()
        if action == "back":
            page.go_back()
        elif action == "forward":
            page.go_forward()
        elif action == "reload":
            page.reload()
        elif action == "scroll_down":
            page.mouse.wheel(0, 800)
        elif action == "scroll_up":
            page.mouse.wheel(0, -800)
        elif action == "new_tab":
            b.ctx.new_page()
        elif action == "close_tab":
            page.close()
        _settle(b.page())
        return ToolResult(True, f"Done. {_summary(b.page())}")
    return _b.call(work)


# ── safety ───────────────────────────────────────────────────────────────

def _label(args: dict) -> str:
    t = str(args.get("target", ""))
    return _b.labels.get(int(t), t) if t.isdigit() else t


def risky_click(args: dict) -> Safety:
    return Safety.CONFIRM if _RISKY.search(_label(args)) else Safety.SAFE


def describe_click(args: dict) -> str:
    return f"This will click '{_label(args)}' in the browser. Go ahead?"
