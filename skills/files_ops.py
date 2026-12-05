"""
skills/files_ops.py — Folder tools for open-ended requests ("organise my downloads", "what's eating my
disk", "what's using my internet").

    list_folder     tier 0  what's in a folder (name, type, size, date), sorted
    largest_files   tier 0  biggest files under a folder (time-boxed walk) plus free space per drive
    network_usage   tier 0  current download/upload rate and which processes hold connections
    make_folder     tier 1  create a folder (undo: remove it again if still empty)
    move_files      tier 1  move files into a folder (undo: move each one back); >10 files asks first

Safety: never touches Windows, Program Files, AppData, Jarvis's own folder or files that hold secrets;
never overwrites (a clash gets " (2)" added); OneDrive cloud-only files are skipped, so nothing is
downloaded by accident. Everything that changes the disk records an undo for the kill switch.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import time
from pathlib import Path

from core.agent.registry import ToolResult

_HOME = Path.home()
# Cloud-only (OneDrive "Files On-Demand") placeholders: reading them would download them
_CLOUD_ONLY = 0x400000 | 0x40000 | 0x1000      # RECALL_ON_DATA_ACCESS | RECALL_ON_OPEN | OFFLINE
_SECRETS = re.compile(r"(^|[\\/])\.env$|browser_profile|login data|credentials?\.json|token[\w-]*\.json|"
                      r"[\\/]\.ssh([\\/]|$)|id_rsa|id_ed25519|\.pem$|\.pfx$|\.kdbx$|wallet\.dat", re.I)
_SKIP_DIRS = {"$recycle.bin", "system volume information", "windows", "program files", "program files (x86)",
              "programdata", "appdata", "node_modules", ".git", "venv", ".venv", "__pycache__", "site-packages"}
MAX_MOVE_WITHOUT_ASKING = 10


def _known(name: str) -> Path | None:
    key = name.strip().lower().rstrip("/\\")
    one = _HOME / "OneDrive"
    table = {
        "home": _HOME, "~": _HOME, "user": _HOME,
        "desktop": next((p for p in (one / "Desktop", _HOME / "Desktop") if p.exists()), _HOME / "Desktop"),
        "documents": next((p for p in (one / "Documents", _HOME / "Documents") if p.exists()), _HOME / "Documents"),
        "pictures": next((p for p in (one / "Pictures", _HOME / "Pictures") if p.exists()), _HOME / "Pictures"),
        "downloads": _HOME / "Downloads", "download": _HOME / "Downloads",
        "videos": _HOME / "Videos", "music": _HOME / "Music",
    }
    for prefix in ("my ", "the "):
        if key.startswith(prefix):
            key = key[len(prefix):]
    return table.get(key)


def resolve(path: str) -> Path:
    """'downloads', 'Desktop/screens', '~/x' or an absolute path → absolute Path."""
    raw = os.path.expandvars(os.path.expanduser((path or "").strip().strip('"')))
    known = _known(raw)
    if known is not None:
        return known
    first, _, rest = raw.replace("\\", "/").partition("/")
    base = _known(first)
    if base is not None and rest:
        return base / rest
    p = Path(raw)
    return p if p.is_absolute() else _HOME / p


def protected_reason(p: Path) -> str:
    """Non-empty when Jarvis must not change anything at this path."""
    from core.config import PROJECT_ROOT
    s = str(p.resolve() if p.exists() else p).lower()
    if _SECRETS.search(s):
        return "it holds secrets"
    import tempfile
    temp = os.path.realpath(tempfile.gettempdir()).lower()
    if s == temp or s.startswith(temp.rstrip("\\") + "\\"):
        return ""                                   # the temp folder is scratch space
    windir = os.environ.get("WINDIR", r"C:\Windows").lower()
    roots = [windir, r"c:\program files", r"c:\programdata", str(_HOME / "AppData").lower(), str(PROJECT_ROOT).lower()]
    for r in roots:
        if s == r or s.startswith(r.rstrip("\\") + "\\"):
            return "it's a system or Jarvis folder"
    if len(Path(s).parts) <= 1:
        return "it's a drive root"
    return ""


def _cloud_only(entry: os.DirEntry | Path) -> bool:
    try:
        st = entry.stat(follow_symlinks=False) if isinstance(entry, os.DirEntry) else entry.stat()
        return bool(getattr(st, "st_file_attributes", 0) & _CLOUD_ONLY)
    except OSError:
        return True


def _size(n: float) -> str:
    for unit in ("bytes", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "bytes" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


# ── read-only ────────────────────────────────────────────────────────────

def list_folder(path: str = "downloads", sort: str = "date", limit: int = 30) -> ToolResult:
    p = resolve(path)
    if not p.is_dir():
        return ToolResult(False, f"There's no folder at {p}.")
    rows, cloud = [], 0
    try:
        with os.scandir(p) as it:
            for e in it:
                if e.name.lower() in ("desktop.ini", "thumbs.db"):
                    continue
                try:
                    st = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                is_dir = stat.S_ISDIR(st.st_mode)
                if not is_dir and getattr(st, "st_file_attributes", 0) & _CLOUD_ONLY:
                    cloud += 1
                rows.append((e.name, is_dir, 0 if is_dir else st.st_size, st.st_mtime))
    except PermissionError:
        return ToolResult(False, f"I'm not allowed to read {p}.")
    key = {"size": lambda r: -r[2], "name": lambda r: r[0].lower(), "type": lambda r: (r[1] is False, Path(r[0]).suffix.lower(), r[0].lower())
           }.get(sort, lambda r: -r[3])
    rows.sort(key=key)
    files = [r for r in rows if not r[1]]
    total = sum(r[2] for r in files)
    lines = [f"{'[folder] ' if d else ''}{n}" + ("" if d else f" | {_size(s)}") + f" | {time.strftime('%Y-%m-%d', time.localtime(m))}"
             for n, d, s, m in rows[:limit]]
    head = (f"{p}: {len(files)} files ({_size(total)}), {len(rows) - len(files)} folders"
            + (f", {cloud} cloud-only (not downloaded)" if cloud else "")
            + (f". Showing {limit} by {sort}." if len(rows) > limit else "."))
    return ToolResult(True, head + "\n" + "\n".join(lines),
                      data={"path": str(p), "entries": [{"name": n, "folder": d, "bytes": s, "modified": m}
                                                        for n, d, s, m in rows[:200]]})


def largest_files(path: str = "home", limit: int = 15, min_mb: float = 50, max_seconds: float = 20) -> ToolResult:
    root = resolve(path)
    if not root.is_dir():
        return ToolResult(False, f"There's no folder at {root}.")
    found, scanned, t0, partial = [], 0, time.monotonic(), False
    floor = min_mb * 1024 * 1024
    stack = [root]
    while stack:
        if time.monotonic() - t0 > max_seconds:
            partial = True
            break
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                for e in it:
                    try:
                        if e.is_dir(follow_symlinks=False):
                            if e.name.lower() not in _SKIP_DIRS and not e.name.startswith("."):
                                stack.append(Path(e.path))
                            continue
                        st = e.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    scanned += 1
                    if st.st_size >= floor and not getattr(st, "st_file_attributes", 0) & _CLOUD_ONLY:
                        found.append((st.st_size, e.path, st.st_mtime))
        except (PermissionError, OSError):
            continue
    found.sort(reverse=True)
    drives = []
    for letter in "CDEFG":
        try:
            u = shutil.disk_usage(f"{letter}:\\")
            drives.append(f"{letter}: {_size(u.free)} free of {_size(u.total)}")
        except OSError:
            pass
    lines = [f"{_size(s)} | {pth} | modified {time.strftime('%Y-%m-%d', time.localtime(m))}" for s, pth, m in found[:limit]]
    msg = (f"Drives: {'; '.join(drives)}. Scanned {scanned} files under {root}"
           + (" (stopped at the time limit, so this is partial)" if partial else "")
           + (f". Largest over {min_mb:.0f} MB:\n" + "\n".join(lines) if lines else f". Nothing over {min_mb:.0f} MB."))
    return ToolResult(True, msg, data={"files": [{"path": p, "bytes": s} for s, p, _ in found[:limit]]})


def network_usage(seconds: float = 3) -> ToolResult:
    import psutil
    seconds = max(1.0, min(float(seconds), 10.0))
    a = psutil.net_io_counters()
    time.sleep(seconds)
    b = psutil.net_io_counters()
    down = (b.bytes_recv - a.bytes_recv) / seconds
    up = (b.bytes_sent - a.bytes_sent) / seconds
    counts: dict[int, int] = {}
    try:
        for c in psutil.net_connections(kind="inet"):
            if c.pid and c.raddr and c.status == psutil.CONN_ESTABLISHED:
                counts[c.pid] = counts.get(c.pid, 0) + 1
    except (psutil.AccessDenied, OSError):
        pass
    top = []
    for pid, n in sorted(counts.items(), key=lambda x: -x[1])[:8]:
        try:
            top.append(f"{psutil.Process(pid).name()} ({n} connections)")
        except psutil.Error:
            continue
    msg = (f"Right now: {_size(down)}/s down, {_size(up)}/s up (measured over {seconds:.0f} s). "
           + ("Processes with the most open internet connections: " + ", ".join(top) + "."
              if top else "I couldn't see which processes hold connections.")
           + " Windows doesn't report bandwidth per process without admin tools, so connection counts are the best sign.")
    return ToolResult(True, msg, data={"down_bps": down, "up_bps": up, "top": top})


# ── changes (reversible) ─────────────────────────────────────────────────

def make_folder(path: str) -> ToolResult:
    p = resolve(path)
    why = protected_reason(p)
    if why:
        return ToolResult(False, f"I won't create a folder at {p}: {why}.")
    if p.exists():
        return ToolResult(True, f"{p} already exists.", data={"path": str(p)})
    try:
        p.mkdir(parents=True)
    except OSError as e:
        return ToolResult(False, f"Couldn't create {p}: {e}")
    from core.agent.autonomy import record_undo
    record_undo(f"removed the new folder {p.name}", lambda: _rmdir_if_empty(p))
    return ToolResult(True, f"Created {p}.", data={"path": str(p), "files_written": [str(p)]}, verified=p.is_dir())


def _rmdir_if_empty(p: Path) -> ToolResult:
    try:
        p.rmdir()
        return ToolResult(True, "removed")
    except OSError:
        return ToolResult(False, f"{p} is no longer empty, so I left it")


def _free_name(dest: Path) -> Path:
    if not dest.exists():
        return dest
    for i in range(2, 1000):
        cand = dest.with_name(f"{dest.stem} ({i}){dest.suffix}")
        if not cand.exists():
            return cand
    raise OSError(f"too many files called {dest.name}")


def move_files(files: list[str], destination: str, source: str | None = None) -> ToolResult:
    """Move files (names relative to `source`, or full paths) into `destination` (created if missing)."""
    base = resolve(source) if source else None
    dest = resolve(destination)
    why = protected_reason(dest)
    if why:
        return ToolResult(False, f"I won't move files into {dest}: {why}.")
    from core.agent.autonomy import record_undo
    if not dest.exists():
        made = make_folder(str(dest))
        if not made.ok:
            return made
    moved, problems = [], []
    for f in files:
        src = Path(os.path.expandvars(os.path.expanduser(f)))
        if not src.is_absolute():
            src = (base or dest.parent) / f
        reason = protected_reason(src)
        if reason:
            problems.append(f"{src.name}: {reason}")
            continue
        if not src.exists():
            problems.append(f"{src.name}: not found")
            continue
        if src.is_file() and _cloud_only(src):
            problems.append(f"{src.name}: cloud-only, skipped")
            continue
        try:
            target = _free_name(dest / src.name)
            shutil.move(str(src), str(target))
        except OSError as e:
            problems.append(f"{src.name}: {e}")
            continue
        moved.append(str(target))
        record_undo(f"moved {src.name} back", lambda s=src, t=target: _move_back(t, s))
    msg = f"Moved {len(moved)} of {len(files)} into {dest}."
    if problems:
        msg += " Skipped: " + "; ".join(problems[:8]) + ("…" if len(problems) > 8 else "")
    return ToolResult(bool(moved) or not files, msg, data={"files_written": moved, "destination": str(dest)},
                      verified=all(Path(m).exists() for m in moved))


def _move_back(now: Path, original: Path) -> ToolResult:
    if not now.exists():
        return ToolResult(False, f"{now.name} isn't where I left it")
    try:
        shutil.move(str(now), str(_free_name(original)))
        return ToolResult(True, "moved back")
    except OSError as e:
        return ToolResult(False, str(e))


def describe_move(args: dict) -> str:
    n = len(args.get("files") or [])
    return f"Shall I move {n} files into {resolve(str(args.get('destination', ''))).name}? I can undo it afterwards."
