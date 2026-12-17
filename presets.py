"""Clip presets shared by the Telegram bot and the web dashboard.

Built-in presets live below. Your own presets (made with "Save as preset" in the dashboard, or /save in
Telegram) are stored in custom_presets.json next to this file. History of what you typed is in history.json.
"args" are passed straight to autoclip.py.
"""
import json
import re
import threading
from pathlib import Path

HERE = Path(__file__).resolve().parent
CUSTOM_FILE = HERE / "custom_presets.json"
HISTORY_FILE = HERE / "history.json"
NAME_RE = re.compile(r"^[a-z0-9_-]{2,20}$")
_lock = threading.Lock()

BUILTIN = {
    "default": {
        "desc": "any talking video",
        "args": ["--context", "a podcast or talking-head video; pick strong quotes, lessons and funny moments"],
    },
    "tjr": {
        "desc": "TJR campaign",
        "args": ["--context", "TJR, a day-trading YouTuber; pick trading mindset quotes and funny moments",
                 "--tags", "#TJR #trading #daytrading"],
    },
    "deal": {
        "desc": "The Inside Deal podcast (2 people, blur layout)",
        "args": ["--layout", "blur",
                 "--context", "The Inside Deal, a real estate and money podcast with Ryan Serhant",
                 "--tags", "#TheInsideDeal #SamSchneider"],
    },
    "gta": {
        "desc": "GTA 6 streams / Foltyn",
        "args": ["--context", "a GTA 6 gaming video or livestream; pick funny, hype and shocking moments",
                 "--tags", "#gta6 #gta"],
    },
}


def _read(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return default


def load_custom():
    """{"name": {"note": "...", "tags": "#a #b", "layout": "crop"}}"""
    return _read(CUSTOM_FILE, {})


def all_presets():
    """Built-in presets plus your own. A custom preset's note becomes the AI context and its tags the hashtags."""
    presets = dict(BUILTIN)
    for name, p in load_custom().items():
        args = ["--context", p.get("note") or "a video; pick the strongest self-contained moments"]
        if p.get("tags"):
            args += ["--tags", p["tags"]]
        if p.get("layout") in ("crop", "blur"):
            args += ["--layout", p["layout"]]
        presets[name] = {"desc": (p.get("note") or "custom preset")[:60], "args": args, "custom": True,
                         "note": p.get("note", ""), "tags": p.get("tags", ""), "layout": p.get("layout", "crop")}
    return presets


def save_custom(name, note, tags, layout="crop"):
    name = (name or "").strip().lower()
    if not NAME_RE.match(name):
        raise ValueError("Preset name: 2-20 characters, letters, numbers, - or _")
    if name in BUILTIN:
        raise ValueError(f"'{name}' is a built-in preset; pick another name")
    with _lock:
        custom = load_custom()
        custom[name] = {"note": (note or "").strip()[:500], "tags": normalize_tags(tags),
                        "layout": layout if layout in ("crop", "blur") else "crop"}
        CUSTOM_FILE.write_text(json.dumps(custom, indent=2, ensure_ascii=False), encoding="utf-8")
    return name


def delete_custom(name):
    with _lock:
        custom = load_custom()
        if custom.pop((name or "").lower(), None) is None:
            raise ValueError("No such custom preset")
        CUSTOM_FILE.write_text(json.dumps(custom, indent=2, ensure_ascii=False), encoding="utf-8")


def normalize_tags(tags):
    out = []
    for t in (tags or "").replace(",", " ").split():
        t = "#" + t.lstrip("#")
        if len(t) > 1 and t.lower() not in (x.lower() for x in out):
            out.append(t)
    return " ".join(out)[:200]


def load_history():
    h = _read(HISTORY_FILE, {})
    return {"notes": h.get("notes", []), "tags": h.get("tags", [])}


def remember(note="", tags=""):
    """Keep the last 15 notes and 30 hashtags you typed, newest first, for suggestions."""
    note, tag_list = (note or "").strip(), normalize_tags(tags).split()
    if not note and not tag_list:
        return
    with _lock:
        h = load_history()
        if note:
            h["notes"] = [note] + [n for n in h["notes"] if n.lower() != note.lower()]
        for t in reversed(tag_list):
            h["tags"] = [t] + [x for x in h["tags"] if x.lower() != t.lower()]
        h["notes"], h["tags"] = h["notes"][:15], h["tags"][:30]
        HISTORY_FILE.write_text(json.dumps(h, indent=2, ensure_ascii=False), encoding="utf-8")


# Kept for older imports: a snapshot of the presets at import time.
PRESETS = all_presets()
