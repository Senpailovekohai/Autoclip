"""
Telegram bot for autoclip: send a YouTube link to your bot from your phone, and this computer
makes the clips and sends them back to the same chat.

Run it on your laptop or Raspberry Pi and leave it running:
    py -3 bot.py          (Windows)
    python3 bot.py        (Raspberry Pi / Linux)

In Telegram, send your bot a message like:
    https://youtu.be/XXXX              -> 3 clips, default settings
    https://youtu.be/XXXX tjr          -> TJR preset
    https://youtu.be/XXXX deal 5       -> Inside Deal preset, 5 clips
    /help                              -> list of presets

Only your own chat (line 2 of telegram.txt) can use the bot; messages from anyone else are ignored.
"""
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import json

import requests

from autoclip import OUT_ROOT, telegram_config

HERE = Path(__file__).resolve().parent
AUTOCLIP = HERE / "autoclip.py"

# Edit or add presets here. "args" are passed straight to autoclip.py.
PRESETS = {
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

URL_RE = re.compile(r"https?://(?:www\.|m\.)?(?:youtube\.com|youtu\.be)/\S+")


def hide_token(text, token):
    """Never print or send the bot token (it appears inside Telegram URLs in network errors)."""
    return str(text).replace(token, "<TOKEN>") if token else str(text)


def api(token, method, **params):
    r = requests.post(f"https://api.telegram.org/bot{token}/{method}", data=params, timeout=70)
    return r.json()


def say(token, chat, text):
    try:
        api(token, "sendMessage", chat_id=chat, text=text[:4000])
    except Exception as e:
        print(f"[bot] could not send message: {e}", flush=True)


def handle_instagram(token, chat, cq):
    """'Post to Instagram' button pressed under a clip."""
    api(token, "answerCallbackQuery", callback_query_id=cq["id"], text="Posting to Instagram...")
    try:
        _, vid, idx = cq["data"].split("|")
        meta_file = HERE / OUT_ROOT / vid / "clips.json"
        clips = json.loads(meta_file.read_text(encoding="utf-8"))
        clip = clips[int(idx) - 1]
        if clip.get("posted"):
            say(token, chat, f"Already posted: {clip['posted']}")
            return
        from instagram import publish_reel

        say(token, chat, f"Uploading clip {idx} to Instagram...")
        link = publish_reel(clip["file"], clip.get("post_caption") or clip["hook"])
        clip["posted"] = link
        meta_file.write_text(json.dumps(clips, indent=2), encoding="utf-8")
        msg = cq.get("message") or {}
        if msg.get("message_id"):  # swap the button for a "posted" note so it can't be pressed twice
            api(token, "editMessageReplyMarkup", chat_id=chat, message_id=msg["message_id"],
                reply_markup=json.dumps({"inline_keyboard": [[{"text": "✅ Posted", "url": link}]]}))
        say(token, chat, f"✅ Posted to Instagram: {link}")
    except Exception as e:
        say(token, chat, f"Instagram post failed: {hide_token(e, token)[:500]}")


def help_text():
    lines = ["Send me a YouTube link, optionally followed by a preset and a number of clips.", "",
             "Example:  https://youtu.be/XXXX tjr 3", "", "Presets:"]
    lines += [f"  {name} - {p['desc']}" for name, p in PRESETS.items()]
    return "\n".join(lines)


def parse(text):
    """'<url> [preset] [n]' -> (url, preset, n) or None."""
    m = URL_RE.search(text)
    if not m:
        return None
    rest = (text[: m.start()] + " " + text[m.end():]).lower().split()
    preset = next((w for w in rest if w in PRESETS), "default")
    n = next((int(w) for w in rest if w.isdigit() and 1 <= int(w) <= 10), 3)
    return m.group(0), preset, n


def run_job(token, chat, url, preset, n):
    say(token, chat, f"Working on it ({preset}, {n} clips). Long videos can take a while; clips will arrive here.")
    cmd = [sys.executable, str(AUTOCLIP), url, "--clips", str(n), *PRESETS[preset]["args"]]
    print(f"[bot] running: {' '.join(cmd)}", flush=True)
    started = time.time()
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    proc = subprocess.Popen(cmd, cwd=HERE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, encoding="utf-8", errors="replace", env=env)
    tail = []
    for line in proc.stdout:
        try:
            print(line, end="", flush=True)
        except UnicodeEncodeError:
            print(line.encode("ascii", "replace").decode(), end="", flush=True)
        tail = (tail + [line.rstrip()])[-15:]
    proc.wait()
    mins = (time.time() - started) / 60
    if proc.returncode == 0:
        say(token, chat, f"Done in {mins:.0f} min.")
    else:
        say(token, chat, f"Failed after {mins:.0f} min. Last lines:\n\n" + hide_token("\n".join(tail), token))


def main():
    token, chat = telegram_config()
    if not token or not chat:
        sys.exit("telegram.txt needs the bot token on line 1 and your chat id on line 2.")
    me = api(token, "getMe")
    if not me.get("ok"):
        sys.exit(f"Telegram rejected the token: {me.get('description')}")

    # skip messages that arrived while the bot was off
    old = api(token, "getUpdates", timeout=0).get("result", [])
    offset = old[-1]["update_id"] + 1 if old else 0

    print(f"[bot] @{me['result']['username']} is listening. Send it a YouTube link. Ctrl+C to stop.", flush=True)
    say(token, chat, "autoclip bot is online. Send me a YouTube link (/help for presets).")

    while True:
        try:
            updates = api(token, "getUpdates", offset=offset, timeout=50).get("result", [])
        except Exception as e:  # network hiccup: wait and retry
            print(f"[bot] network error: {hide_token(e, token)[:200]}; retrying in 10 s", flush=True)
            time.sleep(10)
            continue

        for u in updates:
            offset = u["update_id"] + 1
            cq = u.get("callback_query")
            if cq:
                if str(cq.get("from", {}).get("id")) == str(chat) and cq.get("data", "").startswith("ig|"):
                    handle_instagram(token, chat, cq)
                continue
            msg = u.get("message") or {}
            if str(msg.get("chat", {}).get("id")) != str(chat):
                continue  # not you: ignore
            text = (msg.get("text") or "").strip()
            if text.startswith(("/help", "/start")):
                say(token, chat, help_text())
                continue
            job = parse(text)
            if not job:
                say(token, chat, "That's not a YouTube link. " + help_text())
                continue
            try:
                run_job(token, chat, *job)
            except Exception as e:
                say(token, chat, f"Something went wrong: {type(e).__name__}: {hide_token(e, token)[:500]}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n[bot] stopped", flush=True)
