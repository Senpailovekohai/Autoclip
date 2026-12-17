"""
Publish a finished clip to Instagram as a Reel through Meta's official Content Publishing API.

Uses the "Instagram API with Facebook Login" flow, which can upload the video straight from this
computer (resumable upload), so the clip doesn't need to be hosted anywhere public.

Needs instagram.txt next to this file:
    line 1: your Instagram professional account ID   (a long number, e.g. 17841400000000000)
    line 2: a long-lived Page access token            (see README, "Instagram auto-post")

Test from a terminal:
    py -3 instagram.py --check
    py -3 instagram.py path\\to\\clip.mp4 "caption #tags"
"""
import json
import sys
import time
from pathlib import Path

import requests

API_VERSION = "v25.0"
GRAPH = f"https://graph.facebook.com/{API_VERSION}"
RUPLOAD = f"https://rupload.facebook.com/ig-api-upload/{API_VERSION}"
CONFIG_FILE = Path(__file__).with_name("instagram.txt")
USERS_FILE = Path(__file__).with_name("users.json")
TELEGRAM_FILE = Path(__file__).with_name("telegram.txt")


def _clean(v):
    return (v or "").strip().strip('"').strip("'").strip()


def ig_config():
    """(ig_user_id, access_token) from instagram.txt, or ("", "") if it isn't set up."""
    if not CONFIG_FILE.exists():
        return "", ""
    lines = [_clean(l) for l in CONFIG_FILE.read_text(encoding="utf-8-sig").splitlines() if _clean(l)]
    return (lines[0] if lines else ""), (lines[1] if len(lines) > 1 else "")


def load_users():
    """Friends who may use the bot: {"<telegram chat id>": {"name", "instagram_id", "instagram_token"}}."""
    if not USERS_FILE.exists():
        return {}
    return json.loads(USERS_FILE.read_text(encoding="utf-8-sig")).get("users", {})


def owner_chat():
    if not TELEGRAM_FILE.exists():
        return ""
    lines = [_clean(l) for l in TELEGRAM_FILE.read_text(encoding="utf-8-sig").splitlines() if _clean(l)]
    return lines[1] if len(lines) > 1 else ""


def creds_for(chat_id=None):
    """(ig_id, token) for a Telegram chat. A user in users.json uses their own account;
    the owner (or no chat at all) uses instagram.txt."""
    if chat_id is not None and str(chat_id) != str(owner_chat()):
        u = load_users().get(str(chat_id)) or {}
        return _clean(u.get("instagram_id")), _clean(u.get("instagram_token"))
    owner = load_users().get(str(owner_chat())) or {}
    if owner.get("instagram_id") and owner.get("instagram_token"):
        return _clean(owner["instagram_id"]), _clean(owner["instagram_token"])
    return ig_config()


def ig_enabled(chat_id=None):
    ig_id, tok = creds_for(chat_id)
    return bool(ig_id and tok)


def _hide(text, tok):
    return str(text).replace(tok, "<TOKEN>") if tok else str(text)


def _check(r, tok, what):
    try:
        data = r.json()
    except ValueError:
        data = {}
    if not r.ok or "error" in data:
        err = data.get("error", {})
        raise RuntimeError(f"{what} failed: {_hide(err.get('message') or r.text[:300], tok)}")
    return data


def check_account(creds=None):
    ig_id, tok = creds or ig_config()
    if not (ig_id and tok):
        raise RuntimeError(f"{CONFIG_FILE.name} is missing or incomplete (line 1 = IG account ID, line 2 = token)")
    r = requests.get(f"{GRAPH}/{ig_id}", params={"fields": "username", "access_token": tok}, timeout=30)
    user = _check(r, tok, "Account check")
    r = requests.get(f"{GRAPH}/{ig_id}/content_publishing_limit",
                     params={"fields": "quota_usage,config", "access_token": tok}, timeout=30)
    limit = (_check(r, tok, "Limit check").get("data") or [{}])[0]
    used = limit.get("quota_usage", "?")
    total = (limit.get("config") or {}).get("quota_total", "?")
    return user.get("username", "?"), used, total


def publish_reel(path, caption, share_to_feed=True, log=print, creds=None):
    """Upload a local video as a Reel and publish it. Returns the post's permalink.
    creds = (ig_id, token); default is the owner's account from instagram.txt."""
    ig_id, tok = creds or ig_config()
    if not (ig_id and tok):
        raise RuntimeError("Instagram isn't set up for this account (instagram.txt or users.json)")
    path = Path(path)
    data = path.read_bytes()

    # 1. create a container for a resumable (local file) upload
    r = requests.post(f"{GRAPH}/{ig_id}/media", timeout=60, data={
        "media_type": "REELS",
        "upload_type": "resumable",
        "caption": caption[:2200],
        "share_to_feed": "true" if share_to_feed else "false",
        "access_token": tok,
    })
    container = _check(r, tok, "Creating the Reel")["id"]

    # 2. upload the file to Meta
    log("  uploading to Instagram...")
    r = requests.post(f"{RUPLOAD}/{container}", data=data, timeout=600, headers={
        "Authorization": f"OAuth {tok}",
        "offset": "0",
        "file_size": str(len(data)),
    })
    _check(r, tok, "Uploading the video")

    # 3. wait for Instagram to process it
    for _ in range(60):  # up to ~10 minutes
        r = requests.get(f"{GRAPH}/{container}", params={"fields": "status_code,status", "access_token": tok}, timeout=30)
        st = _check(r, tok, "Checking processing status")
        code = st.get("status_code")
        if code == "FINISHED":
            break
        if code in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Instagram couldn't process the video: {st.get('status')}")
        time.sleep(10)
    else:
        raise RuntimeError("Instagram is still processing the video after 10 minutes; try again later")

    # 4. publish
    r = requests.post(f"{GRAPH}/{ig_id}/media_publish", data={"creation_id": container, "access_token": tok}, timeout=60)
    media_id = _check(r, tok, "Publishing")["id"]
    r = requests.get(f"{GRAPH}/{media_id}", params={"fields": "permalink", "access_token": tok}, timeout=30)
    return _check(r, tok, "Getting the link").get("permalink", f"(published, media id {media_id})")


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "--check":
        name, used, total = check_account()
        print(f"OK: @{name}, API posts used in the last 24h: {used}/{total}")
        for chat, u in load_users().items():
            try:
                name, used, total = check_account(creds_for(chat))
                print(f"OK: {u.get('name', chat)} -> @{name} ({used}/{total})")
            except Exception as e:
                print(f"--: {u.get('name', chat)}: {e}")
    elif len(sys.argv) >= 3:
        print(publish_reel(sys.argv[1], sys.argv[2]))
    else:
        print(__doc__)
