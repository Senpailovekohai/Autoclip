# autoclip

Turns a long YouTube video (podcast, talking head) into vertical 9:16 clips with word-by-word captions, then sends them to your Telegram so you can review them and post the good ones yourself.

```
YouTube URL → yt-dlp (audio only) → Whisper (GPU) → local LLM picks moments (+ "Most replayed" heatmap) → only those sections of the video are fetched (up to 4K) → ffmpeg 1080x1920 + captions → Telegram
```

Only the audio of the full video is downloaded, so even multi-hour streams are fine.

## Setup (Windows, NVIDIA GPU)

1. **Python packages**
   ```
   pip install -r requirements.txt
   ```
   YouTube in yt-dlp also needs a JavaScript runtime: `winget install DenoLand.Deno`
   If downloads fail with `HTTP Error 403`, update yt-dlp first: `py -3 -m pip install -U "yt-dlp[default]"`
2. **ffmpeg**
   ```
   winget install Gyan.FFmpeg
   ```
   Open a new terminal afterwards and check: `ffmpeg -version`
3. **Ollama (local LLM, free)**: install from https://ollama.com, then
   ```
   ollama pull llama3.1:8b
   ```
4. **Whisper on GPU**: faster-whisper needs NVIDIA's cuBLAS and cuDNN libraries. If they are missing, the script falls back to CPU automatically (slower, still works). On Windows, follow the "GPU" section of https://github.com/SYSTRAN/faster-whisper to add them.
5. **Telegram bot**
   - In Telegram, message **@BotFather**, send `/newbot`, copy the token.
   - Open your new bot and send it `hi`.
   - Create `telegram.txt` next to `autoclip.py` and paste the token on line 1 (no quotes).
   - Run `py -3 autoclip.py --get-chat-id` and put the number it prints on line 2 of `telegram.txt`.
   - (Environment variables `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` also work when there is no `telegram.txt`.)

Never commit `telegram.txt` or your bot token to GitHub (add `telegram.txt` to `.gitignore`).

## Run

TJR (one person talking, so a full-screen crop works):
```
python autoclip.py "https://www.youtube.com/watch?v=VIDEO_ID" --clips 3 --layout crop --context "TJR, a day-trading YouTuber; pick trading mindset quotes and funny moments" --tags "#TJR #trading #daytrading"
```

The Inside Deal podcast (two people, so keep the whole frame):
```
python autoclip.py "https://www.youtube.com/watch?v=VIDEO_ID" --clips 3 --layout blur --context "The Inside Deal, a real estate and money podcast with Ryan Serhant" --tags "#TheInsideDeal #SamSchneider"
```

Clips and `clips.json` land in `clips/<video_id>/`. Re-running the same URL reuses the download and transcript, so trying different `--context` or `--clips` is fast.

## Options

| Option | Default | Meaning |
|---|---|---|
| `--clips` | 3 | number of clips |
| `--min` / `--max` | 25 / 60 | clip length in seconds (clips always end at a sentence end) |
| `--layout` | crop | `crop` = full-screen centre crop; `blur` = whole video + blurred background (use for 2-person podcasts); `auto` = crop for 1440p+ sources, blur otherwise |
| `--whisper` | small | `medium` or `large-v3` = better captions, slower |
| `--context` | generic | one line telling the AI who this is and what to look for |
| `--tags` | none | hashtags for the suggested caption |

Environment: `OLLAMA_MODEL` (default `llama3.1:8b`), `OLLAMA_URL`, `AUTOCLIP_OUT` (default `clips`).

## The app (dashboard + bot)

Double-click `run_app.bat` (or run `py -3 app.py`). It starts the Telegram bot and opens a dashboard at http://localhost:8000 where you can paste a link, pick a preset, watch progress, preview clips, edit the caption, post to Instagram, and delete old videos to free space. Telegram and the dashboard share one job queue, so only one video is processed at a time.

**Your own presets:** type notes about the kind of video ("IShowSpeed streams, funny reactions") and hashtags, then click **Save as preset**. It shows up in the dropdown (marked ★) and in Telegram (`https://youtu.be/XXXX speed`). In Telegram you can also save one with `/save speed IShowSpeed streams, funny reactions #ishowspeed`. What you type is remembered and suggested next time (recent notes as autocomplete, recent hashtags as one-click chips). Saved in `custom_presets.json` and `history.json`.

To open the dashboard from your phone on the same Wi-Fi: put a password in `web_password.txt` and run `py -3 app.py --lan`. The address to open is printed in the window.

### Friends

1. Your friend sends `/id` to the bot and gives you the number it replies with.
2. Copy `users.example.json` to `users.json` and add them under that number.
3. For Instagram posting, add them as a **Tester** in your Meta app (App roles), let them accept, connect their Instagram to a Facebook Page, and put their Instagram account ID and Page token in `users.json` (same steps as yours). Without that, they still get clips in Telegram and post them by hand.

Their clips come back to their own Telegram chat, and their "Post to Instagram" button posts to their own account. `py -3 instagram.py --check` checks every account.

## Telegram bot (send links from your phone)

The bot starts with the app (or alone with `py -3 bot.py`, or `python3 bot.py` on Linux / Raspberry Pi). Leave it running. Then message your bot:

```
https://youtu.be/VIDEO_ID            -> 3 clips with default settings
https://youtu.be/VIDEO_ID tjr        -> use the "tjr" preset
https://youtu.be/VIDEO_ID deal 5     -> "deal" preset, 5 clips
/help                                -> list presets
```

Built-in presets live in `presets.py`; your own are saved from the dashboard or with `/save`. The bot only answers the owner (`telegram.txt`) and people in `users.json`; anyone can send `/id`.

It runs on a Raspberry Pi 5 too, but Whisper and the LLM are much slower there, so a PC with an NVIDIA GPU is better for long streams.

## Instagram auto-post (optional)

With `instagram.txt` set up, every clip in Telegram gets a **📤 Post to Instagram** button. Watch the clip, tap the button, and the bot publishes it as a Reel with the suggested caption (hook + your `--tags`). Nothing is posted without a tap.

It uses Meta's official Content Publishing API (Instagram API with Facebook Login), which uploads the file straight from your computer.

One-time setup:
1. Make your Instagram account a **professional** account (Creator or Business) and link it to a **Facebook Page** (Page settings > Linked accounts > Instagram).
2. At https://developers.facebook.com create an app (type **Business**) and add the **Instagram** product with **API setup with Facebook Login**. The app can stay in Development mode for your own account.
3. Open the **Graph API Explorer**, pick your app, choose **User Token**, and add these permissions: `instagram_basic`, `instagram_content_publish`, `pages_show_list`, `pages_read_engagement`, `business_management`. Click **Generate Access Token** and approve.
4. In the **Access Token Debugger**, click **Extend Access Token** to get a long-lived user token, and paste it back into the Explorer.
5. In the Explorer, run `GET me/accounts?fields=name,access_token,instagram_business_account`. For your Page, copy `instagram_business_account.id` and `access_token` (a Page token made from a long-lived user token does not expire).
6. Create `instagram.txt` next to `autoclip.py`: line 1 = the Instagram account ID, line 2 = the Page access token.
7. Check it: `py -3 instagram.py --check`

Notes: Meta limits API publishing to a set number of posts per account per 24 hours (`--check` shows usage). The API can't attach songs from Instagram's music library, so campaigns that need a specific Instagram sound must still be posted from the app. Never commit `instagram.txt`.

## Before posting

Watch every clip. Check the campaign rules (required hashtags, no logos, no negative framing), and fix the hook text if the AI got it wrong.

## Disclaimer

Use this only on content you own or have permission to clip, and follow each platform's terms.
