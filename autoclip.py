"""
autoclip v1 - YouTube video -> AI-picked vertical clips with burned-in captions -> Telegram.

Pipeline:
  1. Download the video with yt-dlp (also reads YouTube's "Most replayed" heatmap).
  2. Transcribe with faster-whisper (GPU if available, otherwise CPU).
  3. Split the transcript into chunks; a local LLM (Ollama) picks the best moment per chunk.
  4. Rank moments by LLM score + heatmap, keep the top N that don't overlap.
  5. Render each one as a 1080x1920 clip with word-by-word captions and a hook line (ffmpeg).
  6. Send each clip to your Telegram so you can review it and post the good ones yourself.

Usage:
  python autoclip.py "https://www.youtube.com/watch?v=..." --clips 3 --tags "#TJR #trading" \
      --context "TJR, a day-trading YouTuber"
  python autoclip.py --get-chat-id      # prints your Telegram chat id after you message your bot
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import requests

OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://localhost:11434")
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "llama3.1:8b")
OUT_ROOT = Path(os.environ.get("AUTOCLIP_OUT", "clips"))


# Windows consoles and pipes default to cp1252, which can't print emoji in video titles
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def log(msg):
    print(f"[autoclip] {msg}", flush=True)


# ---------------------------------------------------------------- 1. download
VIDEO_FORMAT = "bv*[height<=2160]+ba/b[height<=2160]/b"  # up to 4K: cropping to vertical needs the extra pixels
YDL_BASE = {"quiet": True, "no_warnings": True, "retries": 10, "fragment_retries": 10}


def get_info(url):
    import yt_dlp

    with yt_dlp.YoutubeDL(YDL_BASE) as ydl:
        info = ydl.extract_info(url, download=False)
    workdir = OUT_ROOT / info["id"]
    workdir.mkdir(parents=True, exist_ok=True)
    (workdir / "info.json").write_text(
        json.dumps({k: info.get(k) for k in ("id", "title", "channel", "duration", "height", "heatmap", "webpage_url")}, indent=2),
        encoding="utf-8",
    )
    return info, workdir


def _done_files(workdir, stem):
    return [f for f in workdir.glob(f"{stem}.*") if not f.name.endswith((".part", ".ytdl")) and ".part-" not in f.name]


def get_audio(url, info, workdir, redownload=False):
    """Only the audio is downloaded for the transcript, so a 3-hour stream costs ~200 MB instead of 15 GB.
    Returns (audio_file, full_video_or_None); a full video cached by an older version is reused."""
    import yt_dlp

    legacy = _done_files(workdir, "source")
    audio = _done_files(workdir, "audio")
    if redownload:
        for f in legacy + audio:
            f.unlink()
        legacy, audio = [], []
    if legacy:
        log(f"Using cached video: {legacy[0].name}")
        return legacy[0], legacy[0]
    if audio:
        log("Using cached audio")
        return audio[0], None

    log(f"Downloading audio of: {info.get('title')} ({(info.get('duration') or 0) / 60:.0f} min)")
    opts = {**YDL_BASE, "format": "ba/b", "outtmpl": str(workdir / "audio.%(ext)s")}
    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.download([url])
    return _done_files(workdir, "audio")[0], None


def stream_inputs(url, st, dur):
    """ffmpeg input args that read just [st, st+dur] straight from YouTube (fresh URLs every call)."""
    import yt_dlp

    with yt_dlp.YoutubeDL({**YDL_BASE, "format": VIDEO_FORMAT}) as ydl:
        info = ydl.extract_info(url, download=False)
    fmts = info.get("requested_formats") or [info]
    args = []
    for f in fmts:
        hdr = "".join(f"{k}: {v}\r\n" for k, v in (f.get("http_headers") or {}).items())
        args += ["-ss", f"{st:.2f}", "-t", f"{dur:.2f}"] + (["-headers", hdr] if hdr else []) + ["-i", f["url"]]
    return args, len(fmts)


def download_section(url, workdir, name, st, en):
    """Fallback: let yt-dlp download only this section of the video."""
    import yt_dlp
    from yt_dlp.utils import download_range_func

    for f in _done_files(workdir, f"{name}_src"):
        f.unlink()
    opts = {
        **YDL_BASE,
        "format": VIDEO_FORMAT,
        "outtmpl": str(workdir / f"{name}_src.%(ext)s"),
        "merge_output_format": "mkv",
        "download_ranges": download_range_func(None, [(st, en)]),
        "force_keyframes_at_cuts": True,
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.download([url])
    return _done_files(workdir, f"{name}_src")[0]


# -------------------------------------------------------------- 2. transcribe
def load_audio(video):
    """Decode audio to 16 kHz mono float32 with ffmpeg (avoids faster-whisper's PyAV dependency issues)."""
    import numpy as np

    res = subprocess.run(
        ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-i", str(video),
         "-vn", "-ac", "1", "-ar", "16000", "-f", "s16le", "-"],
        capture_output=True,
    )
    if res.returncode != 0 or not res.stdout:
        raise RuntimeError(f"ffmpeg could not read the audio: {res.stderr.decode(errors='ignore')[-300:]}")
    return np.frombuffer(res.stdout, np.int16).astype(np.float32) / 32768.0


def add_cuda_dlls():
    """On Windows, make CUDA libraries installed with pip (nvidia-cublas-cu12, nvidia-cudnn-cu12) loadable."""
    if os.name != "nt":
        return
    import site

    roots = site.getsitepackages() + [site.getusersitepackages()]
    for root in roots:
        for bin_dir in Path(root).glob("nvidia/*/bin"):
            try:
                os.add_dll_directory(str(bin_dir))
            except OSError:
                pass
            os.environ["PATH"] = str(bin_dir) + os.pathsep + os.environ.get("PATH", "")


def _whisper_run(audio, model_size, language, device, compute_type):
    from faster_whisper import WhisperModel

    if device == "cuda":
        add_cuda_dlls()

    model = WhisperModel(model_size, device=device, compute_type=compute_type)
    segments, _ = model.transcribe(audio, language=language, word_timestamps=True, vad_filter=True)
    segs, words = [], []
    for s in segments:  # the generator runs the model, so GPU errors surface here
        segs.append({"start": round(s.start, 2), "end": round(s.end, 2), "text": s.text.strip()})
        for w in s.words or []:
            if w.word.strip():
                words.append({"start": round(w.start, 2), "end": round(w.end, 2), "word": w.word.strip()})
    return segs, words


def transcribe(video, workdir, model_size, language):
    cache = workdir / f"transcript_{model_size}.json"
    if cache.exists():
        log("Using cached transcript")
        data = json.loads(cache.read_text(encoding="utf-8"))
        return data["segments"], data["words"]

    audio = load_audio(video)
    log(f"Transcribing {len(audio) / 16000 / 60:.1f} min with Whisper '{model_size}'...")
    try:
        segs, words = _whisper_run(audio, model_size, language, "cuda", "float16")
        log("Transcribed on GPU")
    except Exception as e:  # missing CUDA/cuDNN libs, no NVIDIA GPU, out of VRAM...
        log(f"GPU failed ({type(e).__name__}: {e}); falling back to CPU (slower)")
        if "cublas" in str(e).lower() or "cudnn" in str(e).lower():
            log('  to use the GPU: py -3 -m pip install nvidia-cublas-cu12 "nvidia-cudnn-cu12>=9,<10"')
        segs, words = _whisper_run(audio, model_size, language, "cpu", "int8")

    cache.write_text(json.dumps({"segments": segs, "words": words}), encoding="utf-8")
    return segs, words


# --------------------------------------------------------- 3. pick highlights
PROMPT = """You pick viral moments for short vertical videos (TikTok, Reels, Shorts).
About the video: {context}

Below are transcript lines formatted as [start-end] text, in seconds.
Pick the ONE best self-contained moment for a {min_len}-{max_len} second clip: a strong quote,
a funny moment, a surprising claim or an emotional peak that makes sense without the rest of the video.
It must start at the beginning of a sentence and end at the end of a sentence, AFTER the point is complete:
include the payoff (the lesson, the punchline, the answer), never stop during a setup or an introduction.
If the speaker announces a list ("7 lessons", "3 mistakes"), do NOT pick the announcement; pick ONE complete item instead.
Never pick ads, sponsor reads, intros or "subscribe" requests.
Prefer moments with a clear lesson, opinion or story over random banter.

The hook is the text shown at the top for the whole clip. It must describe what THIS clip actually delivers
(never promise "7 lessons" if the clip contains one). It must make sense to someone who has
never seen the video: name the topic and create curiosity. No pronouns without context ("he", "this"), no swearing.

Reply with JSON only, no other text:
{{"start": <seconds>, "end": <seconds>, "hook": "<on-screen hook, max 9 words, English, no hashtags>", "score": <1-10 how likely it goes viral>}}
If nothing in this part is good, reply {{"score": 0}}.

Transcript:
{lines}"""


def chunk_segments(segs, chunk_sec):
    chunks, cur = [], []
    for s in segs:
        if cur and s["end"] - cur[0]["start"] > chunk_sec:
            chunks.append(cur)
            cur = []
        cur.append(s)
    if cur:
        chunks.append(cur)
    return chunks


def ask_llm(prompt):
    r = requests.post(
        f"{OLLAMA_URL}/api/generate",
        json={
            "model": OLLAMA_MODEL,
            "prompt": prompt,
            "format": "json",
            "stream": False,
            "options": {"temperature": 0.3, "num_ctx": 8192},
        },
        timeout=600,
    )
    r.raise_for_status()
    return json.loads(r.json()["response"])


HOOK_PROMPT = """Write the on-screen hook for a short vertical clip.
About the video: {context}
Exact words spoken in the clip:
\"\"\"{text}\"\"\"

Rules: max 9 words, English, no hashtags, no swearing, no emojis.
Describe what THIS clip is actually about (its topic, story or lesson) and make people curious to watch.
Name people instead of "he"/"this". Only promise what the clip delivers.
Reply with JSON only: {{"hook": "<hook>"}}"""


def write_hook(words, st, en, context, fallback):
    text = " ".join(w["word"] for w in words if st - 0.05 <= w["start"] and w["end"] <= en + 0.05)
    try:
        hook = str(ask_llm(HOOK_PROMPT.format(context=context, text=text[:4000])).get("hook", "")).strip()
        return censor(hook[:80]) if hook else fallback
    except Exception:
        return fallback


def snap_to_sentences(start, end, words, segs, min_len, max_len):
    """Move start/end onto real sentence boundaries (from Whisper's punctuation) within the length limits.
    Prefers ending after the AI's end point, so a point is never cut off halfway."""
    ends = [w["end"] for w in words if w["word"][-1:] in ".?!"]
    starts = [words[0]["start"]] + [words[i + 1]["start"] for i, w in enumerate(words[:-1]) if w["word"][-1:] in ".?!"]
    if not ends:  # no punctuation at all: fall back to Whisper segment boundaries
        ends, starts = [s["end"] for s in segs], [s["start"] for s in segs]
    st = min(starts, key=lambda x: abs(x - start))
    fitting = [e for e in ends if st + min_len <= e <= st + max_len]
    if not fitting:
        return None
    after = [e for e in fitting if e >= end - 1.0]
    en = min(after) if after else max(fitting)
    return round(st, 2), round(en + 0.3, 2)  # small tail so the last word isn't clipped


def heat_bonus(info, st, en):
    """Average of YouTube's 'Most replayed' values (0-1) over the clip window."""
    vals = [h["value"] for h in (info.get("heatmap") or []) if h["end_time"] > st and h["start_time"] < en]
    return sum(vals) / len(vals) if vals else 0.0


def pick_highlights(segs, words, info, n, min_len, max_len, context, chunk_sec):
    try:
        requests.get(f"{OLLAMA_URL}/api/tags", timeout=5).raise_for_status()
    except Exception:
        sys.exit(f"Can't reach Ollama at {OLLAMA_URL}. Install it from ollama.com, then run: ollama pull {OLLAMA_MODEL}")

    total = segs[-1]["end"] - segs[0]["start"]
    chunk_sec = max(120, min(chunk_sec, total / max(n * 2, 1)))  # short videos: smaller parts, so enough candidates
    chunks = chunk_segments(segs, chunk_sec)
    log(f"Asking {OLLAMA_MODEL} to score {len(chunks)} parts of the video...")
    cands = []
    for i, chunk in enumerate(chunks, 1):
        lines = "\n".join(f"[{s['start']:.1f}-{s['end']:.1f}] {s['text']}" for s in chunk)
        try:
            ans = ask_llm(PROMPT.format(context=context, min_len=min_len, max_len=max_len, lines=lines))
            score = float(ans.get("score", 0))
            if score <= 0:
                continue
            snapped = snap_to_sentences(float(ans["start"]), float(ans["end"]), words, chunk, min_len, max_len)
            if not snapped:
                continue
            st, en = snapped
            heat = heat_bonus(info, st, en)
            cands.append({
                "start": st,
                "end": en,
                "hook": censor(str(ans.get("hook", "")).strip()[:80]),
                "llm_score": score,
                "heat": round(heat, 3),
                "total": round(score + 5 * heat, 2),
            })
            log(f"  part {i}/{len(chunks)}: {st:.0f}-{en:.0f}s  score {score}  heat {heat:.2f}")
        except Exception as e:
            log(f"  part {i}/{len(chunks)} skipped ({type(e).__name__}: {e})")

    picked = []
    for c in sorted(cands, key=lambda c: c["total"], reverse=True):
        if all(c["end"] <= p["start"] or c["start"] >= p["end"] for p in picked):
            picked.append(c)
        if len(picked) == n:
            break
    return picked


# ------------------------------------------------------------- 4. captions
def ass_time(t):
    t = max(t, 0)
    h, rem = divmod(t, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h)}:{int(m):02d}:{s:05.2f}"


SWEARS = re.compile(
    r"\b(fuck\w*|motherfuck\w*|shit\w*|bitch\w*|asshole\w*|dick|dicks|dickhead\w*|pussy\w*|cunt\w*|bastard\w*|nigg\w*|fag\w*|retard\w*)\b",
    re.IGNORECASE,
)


def censor(text):
    """Mask swear words in burned-in captions: platforms limit reach on profanity, and campaigns reject it."""
    return SWEARS.sub(lambda m: m.group(0)[0] + "*" * (len(m.group(0)) - 1), text)


def ass_escape(text):
    return text.replace("\\", "").replace("{", "(").replace("}", ")").replace("\n", " ")


def write_ass(path, words, st, en, hook, layout):
    clip_words = [w for w in words if w["start"] >= st - 0.05 and w["end"] <= en + 0.05]

    # group into 1-3 word chunks, breaking at sentence ends and pauses
    groups, cur = [], []
    for w in clip_words:
        if cur and (len(cur) == 3 or w["start"] - cur[-1]["end"] > 0.6 or cur[-1]["word"][-1:] in ".?!,"):
            groups.append(cur)
            cur = []
        cur.append(w)
    if cur:
        groups.append(cur)

    # captions sit just under the video in "blur" layout, lower third in "crop" layout
    cap_margin = 520 if layout == "blur" else 420
    lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        "PlayResX: 1080",
        "PlayResY: 1920",
        "WrapStyle: 0",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, "
        "Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: Cap,Arial Black,84,&H00FFFFFF,&H00FFFFFF,&H00000000,&H64000000,1,0,0,0,100,100,0,0,1,6,2,2,60,60,{cap_margin},1",
        "Style: Hook,Arial Black,72,&H0000F0FF,&H0000F0FF,&H00000000,&H64000000,1,0,0,0,100,100,0,0,1,6,2,8,70,70,330,1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    if hook:
        lines.append(f"Dialogue: 1,{ass_time(0)},{ass_time(en - st)},Hook,,0,0,0,,{ass_escape(hook)}")
    for i, g in enumerate(groups):
        g_start = g[0]["start"] - st
        nxt = groups[i + 1][0]["start"] - st if i + 1 < len(groups) else en - st
        g_end = min(max(g[-1]["end"] - st, g_start + 0.3), nxt)  # stay up until the next chunk, no flicker
        text = ass_escape(censor(" ".join(w["word"] for w in g)).upper())
        lines.append(f"Dialogue: 0,{ass_time(g_start)},{ass_time(g_end)},Cap,,0,0,0,,{text}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


# --------------------------------------------------------------- 5. render
def video_height(video):
    res = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=height", "-of", "csv=p=0", str(video)],
        capture_output=True, text=True,
    )
    try:
        return int(res.stdout.strip().splitlines()[0])
    except (ValueError, IndexError):
        return 0

_BROKEN_ENCODERS = set()


def render(inputs, n_inputs, ass_name, out_path, layout, workdir):
    if layout == "blur":  # whole video in the middle, blurred copy fills the background (good for 2+ people)
        vf = (
            "[0:v]split=2[bg][fg];"
            "[bg]scale=540:960:force_original_aspect_ratio=increase,crop=540:960,boxblur=20:2,scale=1080:1920[bgb];"
            "[fg]scale=1080:-2:flags=lanczos[fgs];"
            f"[bgb][fgs]overlay=(W-w)/2:(H-h)/2,subtitles={ass_name}[v]"
        )
    else:  # "crop": centre crop to full screen (good for one person talking to camera)
        vf = f"[0:v]scale=-2:1920:flags=lanczos,crop=1080:1920,unsharp=5:5:0.5:5:5:0,subtitles={ass_name}[v]"

    base = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        *inputs,
        "-filter_complex", vf, "-map", "[v]", "-map", "1:a?" if n_inputs > 1 else "0:a?",
        "-r", "30", "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart",
    ]
    encoders = [
        ["-c:v", "h264_nvenc", "-preset", "p5", "-rc", "vbr", "-cq", "21", "-b:v", "5M", "-maxrate", "6M", "-bufsize", "12M", "-pix_fmt", "yuv420p"],
        ["-c:v", "libx264", "-preset", "medium", "-crf", "19", "-maxrate", "6M", "-bufsize", "12M", "-profile:v", "high", "-pix_fmt", "yuv420p"],
    ]
    for enc in encoders:
        if enc[1] in _BROKEN_ENCODERS:
            continue
        # run inside workdir so the subtitles filter gets a plain relative path (avoids Windows C:\ escaping)
        res = subprocess.run(base + enc + [str(out_path.resolve())], cwd=workdir, capture_output=True, text=True)
        if res.returncode == 0:
            return
        if enc[1] == "h264_nvenc":
            _BROKEN_ENCODERS.add(enc[1])
            log("  GPU encoder (NVENC) not usable here; using the CPU encoder for the rest of this run")
        else:
            log(f"  encoder {enc[1]} failed ({res.stderr.strip()[-200:]})")
    raise RuntimeError("ffmpeg could not render the clip")


# -------------------------------------------------------------- 6. telegram
CONFIG_FILE = Path(__file__).with_name("telegram.txt")


def _clean(v):
    return (v or "").strip().strip('"').strip("'").strip()


def telegram_config():
    """Token and chat id from telegram.txt (line 1 = token, line 2 = chat id), else from env vars."""
    if CONFIG_FILE.exists():
        lines = [_clean(l) for l in CONFIG_FILE.read_text(encoding="utf-8-sig").splitlines() if _clean(l)]
        return (lines[0] if lines else ""), (lines[1] if len(lines) > 1 else "")
    return _clean(os.environ.get("TELEGRAM_BOT_TOKEN")), _clean(os.environ.get("TELEGRAM_CHAT_ID"))


def send_telegram(path, caption, buttons=None):
    token, chat = telegram_config()
    if not token or not chat:
        log("  Telegram token / chat id not set (telegram.txt), so the clip stays on disk only")
        return
    if path.stat().st_size > 49 * 1024 * 1024:
        log("  clip is over Telegram's 50 MB bot limit, so it stays on disk only")
        return
    with open(path, "rb") as f:
        r = requests.post(
            f"https://api.telegram.org/bot{token}/sendVideo",
            data={"chat_id": chat, "caption": caption[:1024], "supports_streaming": "true",
                  **({"reply_markup": json.dumps({"inline_keyboard": buttons})} if buttons else {})},
            files={"video": f},
            timeout=600,
        )
    log("  sent to Telegram" if r.ok else f"  Telegram error: {r.text[:200]}")


def get_chat_id():
    token, _ = telegram_config()
    if not token:
        sys.exit(f"No token. Create {CONFIG_FILE.name} next to autoclip.py and paste the @BotFather token on line 1.")
    if ":" not in token:
        sys.exit(f"That doesn't look like a bot token (it should look like 1234567890:AAH...). Check line 1 of {CONFIG_FILE.name}.")
    me = requests.get(f"https://api.telegram.org/bot{token}/getMe", timeout=30).json()
    if not me.get("ok"):
        sys.exit(
            f"Telegram rejected the token ({me.get('description')}). It starts with '{token[:4]}' and is {len(token)} characters long; "
            f"a real one is about 46. Copy it again from @BotFather (/mybots > your bot > API Token)."
        )
    print(f"Token OK, bot: @{me['result']['username']}  (send 'hi' to THIS bot)")
    r = requests.get(f"https://api.telegram.org/bot{token}/getUpdates", timeout=30).json()
    if not r.get("ok"):
        sys.exit(f"Telegram error: {r.get('description')}")
    chats = {u["message"]["chat"]["id"]: u["message"]["chat"].get("first_name", "") for u in r.get("result", []) if "message" in u}
    if not chats:
        print("No messages yet. Open your bot in Telegram, send it 'hi', then run this again.")
    for cid, name in chats.items():
        print(f"chat id: {cid}  ({name})  -> put this number on line 2 of {CONFIG_FILE.name}")


# ------------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description="Auto-clip a YouTube video into vertical shorts and send them to Telegram.")
    ap.add_argument("url", nargs="?", help="YouTube video URL")
    ap.add_argument("--clips", type=int, default=3, help="how many clips to make (default 3)")
    ap.add_argument("--min", dest="min_len", type=float, default=25, help="min clip length in seconds")
    ap.add_argument("--max", dest="max_len", type=float, default=60, help="max clip length in seconds")
    ap.add_argument("--layout", choices=["crop", "blur", "auto"], default="crop",
                    help="crop = full-screen centre crop (default); blur = full video + blurred background; auto = crop if 1440p+, else blur")
    ap.add_argument("--whisper", default="small", help="Whisper model: tiny, base, small, medium, large-v3")
    ap.add_argument("--lang", default="en", help="spoken language code")
    ap.add_argument("--context", default="a podcast or talking-head video", help="one line about the creator/video for the AI")
    ap.add_argument("--tags", default="", help='hashtags for the suggested caption, e.g. "#TJR #trading"')
    ap.add_argument("--chunk", type=float, default=360, help="seconds of transcript the AI reads at once")
    ap.add_argument("--redownload", action="store_true", help="download the video again (e.g. to get a higher-quality copy)")
    ap.add_argument("--get-chat-id", action="store_true", help="print your Telegram chat id and exit")
    a = ap.parse_args()

    if a.get_chat_id:
        return get_chat_id()
    if not a.url:
        ap.error("give a YouTube URL")
    if not shutil.which("ffmpeg"):
        sys.exit("ffmpeg not found. On Windows: winget install Gyan.FFmpeg  (then open a new terminal)")

    info, workdir = get_info(a.url)
    audio, full_video = get_audio(a.url, info, workdir, a.redownload)
    if a.layout == "auto":
        h = video_height(full_video) if full_video else (info.get("height") or 0)
        a.layout = "crop" if h >= 1440 else "blur"
        log(f"Source is {h}p, using '{a.layout}' layout")
    segs, words = transcribe(audio, workdir, a.whisper, a.lang)
    if not segs:
        sys.exit("No speech found in this video.")

    picks = pick_highlights(segs, words, info, a.clips, a.min_len, a.max_len, a.context, a.chunk)
    if not picks:
        sys.exit("The AI found no good moments. Try another video or a different --context.")

    log("Writing hooks from each clip's exact words...")
    for p in picks:
        p["hook"] = write_hook(words, p["start"], p["end"], a.context, p["hook"])

    for i, p in enumerate(picks, 1):
        name = f"clip_{i:02d}"
        log(f"Rendering {name}: {p['start']:.0f}-{p['end']:.0f}s  \"{p['hook']}\"")
        write_ass(workdir / f"{name}.ass", words, p["start"], p["end"], p["hook"], a.layout)
        out = workdir / f"{name}.mp4"
        st, dur = p["start"], p["end"] - p["start"]
        if full_video:
            render(["-ss", f"{st:.2f}", "-t", f"{dur:.2f}", "-i", str(full_video.resolve())], 1, f"{name}.ass", out, a.layout, workdir)
        else:
            try:
                inputs, n = stream_inputs(a.url, st, dur)
                render(inputs, n, f"{name}.ass", out, a.layout, workdir)
            except Exception as e:
                log(f"  streaming the section failed ({type(e).__name__}); downloading just this section instead...")
                section = download_section(a.url, workdir, name, st, p["end"])
                render(["-t", f"{dur:.2f}", "-i", str(section.resolve())], 1, f"{name}.ass", out, a.layout, workdir)
        p["file"] = str(out.resolve())

        mm, ss = divmod(int(p["start"]), 60)
        caption = (
            f"{p['hook']}\n\n"
            f"Suggested caption:\n{p['hook']} {a.tags}".rstrip()
            + f"\n\nSource: {info.get('title')} @ {mm}:{ss:02d}\n{info.get('webpage_url')}&t={int(p['start'])}"
            + f"\nAI score {p['llm_score']} | replay heat {p['heat']}"
        )
        p["post_caption"] = f"{p['hook']} {a.tags}".strip()
        buttons = None
        try:
            from instagram import ig_enabled
            if ig_enabled():
                buttons = [[{"text": "📤 Post to Instagram", "callback_data": f"ig|{info['id']}|{i}"}]]
        except ImportError:
            pass
        send_telegram(out, caption, buttons)

    (workdir / "clips.json").write_text(json.dumps(picks, indent=2), encoding="utf-8")
    log(f"Done. {len(picks)} clips in {workdir.resolve()}")


if __name__ == "__main__":
    main()
