"""
Telegram bot for autoclip: send a YouTube link to the bot, this computer makes the clips and
sends them back to the same chat, with a "Post to Instagram" button.

Usually started together with the web dashboard by app.py. To run the bot alone:
    py -3 bot.py

Messages:
    https://youtu.be/XXXX              -> 3 clips, default settings
    https://youtu.be/XXXX tjr          -> TJR preset
    https://youtu.be/XXXX deal 5       -> Inside Deal preset, 5 clips
    /help                              -> presets
    /id                                -> your chat id (anyone can ask; send it to the owner to get access)

Who can use it: the owner (line 2 of telegram.txt) and everyone listed in users.json.
"""
import json
import re
import sys
import threading
import time

import requests

from autoclip import OUT_ROOT, telegram_config
from instagram import creds_for, load_users
from jobs import HERE, JobQueue
from presets import all_presets, normalize_tags, save_custom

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
        print(f"[bot] could not send message: {hide_token(e, token)[:200]}", flush=True)


def help_text():
    lines = ["Send me a YouTube link, optionally followed by a preset, a number of clips,",
             "a few words about the video, and extra #hashtags.", "",
             "Example:  https://youtu.be/XXXX tjr 3 interview with Alex Hormozi about sales #business", "", "Presets:"]
    lines += [f"  {name} - {p['desc']}" for name, p in all_presets().items()]
    lines += ["", "Save your own preset:", "  /save name notes about the videos #tag1 #tag2",
              "  e.g. /save speed IShowSpeed streams, funny reactions #ishowspeed"]
    return "\n".join(lines)


def parse(text):
    """'<url> [preset] [n] [notes about the video] [#tags]' -> (url, preset, n, note, tags) or None."""
    m = URL_RE.search(text)
    if not m:
        return None
    words = (text[: m.start()] + " " + text[m.end():]).split()
    presets = all_presets()
    preset = next((w.lower() for w in words if w.lower() in presets), "default")
    n = next((int(w) for w in words if w.isdigit() and 1 <= int(w) <= 10), 3)
    tags = " ".join(w for w in words if w.startswith("#") and len(w) > 1)
    used = {preset, str(n)}
    note = " ".join(w for w in words if not w.startswith("#") and w.lower() not in used)
    return m.group(0), preset, n, note, tags


def allowed(chat, owner):
    return str(chat) == str(owner) or str(chat) in load_users()


def handle_instagram(token, chat, cq):
    """'Post to Instagram' button pressed under a clip: post it to the presser's own account."""
    api(token, "answerCallbackQuery", callback_query_id=cq["id"], text="Posting to Instagram...")
    try:
        _, vid, idx = cq["data"].split("|")
        meta_file = HERE / OUT_ROOT / vid / "clips.json"
        clips = json.loads(meta_file.read_text(encoding="utf-8"))
        clip = clips[int(idx) - 1]
        if clip.get("posted"):
            say(token, chat, f"Already posted: {clip['posted']}")
            return
        creds = creds_for(chat)
        if not all(creds):
            say(token, chat, "Instagram isn't connected for you yet. Ask the owner to add it to users.json.")
            return
        from instagram import publish_reel

        say(token, chat, f"Uploading clip {idx} to Instagram...")
        link = publish_reel(clip["file"], clip.get("post_caption") or clip["hook"], creds=creds)
        clip["posted"] = link
        meta_file.write_text(json.dumps(clips, indent=2), encoding="utf-8")
        msg = cq.get("message") or {}
        if msg.get("message_id"):  # swap the button for a "posted" link so it can't be pressed twice
            api(token, "editMessageReplyMarkup", chat_id=chat, message_id=msg["message_id"],
                reply_markup=json.dumps({"inline_keyboard": [[{"text": "✅ Posted", "url": link}]]}))
        say(token, chat, f"✅ Posted to Instagram: {link}")
    except Exception as e:
        say(token, chat, f"Instagram post failed: {hide_token(e, token)[:500]}")


def make_notifier(token):
    """Tell the person who sent the link how their job ended."""
    def notify(job):
        if job.source != "telegram" or not job.chat:
            return
        if job.status == "done":
            say(token, job.chat, f"Done in {job.as_dict()['minutes']:.0f} min.")
        else:
            say(token, job.chat, "Failed. Last lines:\n\n" + hide_token("\n".join(job.log[-15:]), token))
    return notify


def run_bot(jq, stop=None):
    """Poll Telegram forever (or until stop is set), feeding links into the shared job queue."""
    token, owner = telegram_config()
    if not token or not owner:
        print("[bot] telegram.txt needs the bot token on line 1 and your chat id on line 2; bot not started.", flush=True)
        return
    me = api(token, "getMe")
    if not me.get("ok"):
        print(f"[bot] Telegram rejected the token: {me.get('description')}; bot not started.", flush=True)
        return
    jq.listeners.append(make_notifier(token))

    old = api(token, "getUpdates", timeout=0).get("result", [])  # skip messages sent while the bot was off
    offset = old[-1]["update_id"] + 1 if old else 0
    print(f"[bot] @{me['result']['username']} is listening.", flush=True)
    say(token, owner, "autoclip bot is online. Send me a YouTube link (/help for presets).")

    while not (stop and stop.is_set()):
        try:
            updates = api(token, "getUpdates", offset=offset, timeout=50).get("result", [])
        except Exception as e:
            print(f"[bot] network error: {hide_token(e, token)[:200]}; retrying in 10 s", flush=True)
            time.sleep(10)
            continue

        for u in updates:
            offset = u["update_id"] + 1
            cq = u.get("callback_query")
            if cq:
                presser = cq.get("from", {}).get("id")
                if allowed(presser, owner) and cq.get("data", "").startswith("ig|"):
                    threading.Thread(target=handle_instagram, args=(token, presser, cq), daemon=True).start()
                continue

            msg = u.get("message") or {}
            chat = msg.get("chat", {}).get("id")
            text = (msg.get("text") or "").strip()
            if text.startswith("/id"):
                say(token, chat, f"Your chat id: {chat}\nSend this number to the owner to get access.")
                continue
            if not allowed(chat, owner):
                continue  # strangers: ignore
            if text.startswith(("/help", "/start")):
                say(token, chat, help_text())
                continue
            if text.startswith("/save"):
                parts = text.split(maxsplit=2)
                if len(parts) < 2:
                    say(token, chat, "Usage: /save name notes about the videos #tag1 #tag2")
                    continue
                rest = parts[2] if len(parts) > 2 else ""
                tags = " ".join(w for w in rest.split() if w.startswith("#"))
                note = " ".join(w for w in rest.split() if not w.startswith("#"))
                try:
                    name = save_custom(parts[1], note, tags)
                    say(token, chat, f"Saved preset '{name}'. Use it like:  https://youtu.be/XXXX {name}\n"
                                     f"Notes: {note or '-'}\nHashtags: {normalize_tags(tags) or '-'}")
                except ValueError as e:
                    say(token, chat, str(e))
                continue
            parsed = parse(text)
            if not parsed:
                say(token, chat, "That's not a YouTube link. " + help_text())
                continue
            url, preset, n, note, tags = parsed
            job = jq.submit(url, preset, n, chat=chat, source="telegram", note=note, tags=tags)
            ahead = jq.waiting_ahead(job)
            wait = f" {ahead} job(s) ahead of you." if ahead else ""
            say(token, chat, f"Got it ({preset}, {n} clips). Clips will arrive here.{wait}")


if __name__ == "__main__":
    try:
        run_bot(JobQueue())
    except KeyboardInterrupt:
        print("\n[bot] stopped", flush=True)
