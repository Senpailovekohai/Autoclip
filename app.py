"""
autoclip app: web dashboard + Telegram bot in one window.

    py -3 app.py              dashboard at http://localhost:8000 (this computer only)
    py -3 app.py --lan        also open it from your phone on the same Wi-Fi (needs web_password.txt)
    py -3 app.py --no-bot     dashboard only

The dashboard lets you paste a link, pick a preset, watch progress, preview clips, edit the caption,
post to Instagram, and delete old videos to free space. The Telegram bot shares the same job queue.
"""
import argparse
import base64
import hmac
import json
import mimetypes
import re
import shutil
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from autoclip import OUT_ROOT
from instagram import creds_for, owner_chat
from jobs import HERE, JobQueue
from presets import all_presets, delete_custom, load_history, save_custom

CLIPS = HERE / OUT_ROOT
PASSWORD_FILE = HERE / "web_password.txt"
VID_RE = re.compile(r"^[A-Za-z0-9_-]{5,32}$")
CLIP_RE = re.compile(r"^clip_\d{2}\.mp4$")

JQ = JobQueue()
PASSWORD = ""


def list_videos(limit=20):
    out = []
    dirs = [d for d in CLIPS.glob("*") if (d / "clips.json").exists()] if CLIPS.exists() else []
    for d in sorted(dirs, key=lambda d: (d / "clips.json").stat().st_mtime, reverse=True)[:limit]:
        try:
            clips = json.loads((d / "clips.json").read_text(encoding="utf-8"))
            info = json.loads((d / "info.json").read_text(encoding="utf-8")) if (d / "info.json").exists() else {}
        except (ValueError, OSError):
            continue
        items = []
        for i, c in enumerate(clips, 1):
            name = f"clip_{i:02d}.mp4"
            if (d / name).exists():
                items.append({
                    "idx": i, "hook": c.get("hook", ""), "caption": c.get("post_caption") or c.get("hook", ""),
                    "posted": c.get("posted"), "seconds": round(c["end"] - c["start"]) if "end" in c else None,
                    "media": f"/media/{d.name}/{name}",
                })
        size_mb = sum(f.stat().st_size for f in d.glob("*") if f.is_file()) / 1e6
        out.append({"vid": d.name, "title": info.get("title") or d.name, "url": info.get("webpage_url"),
                    "size_mb": round(size_mb), "clips": items})
    return out


def post_clip(vid, idx, caption):
    from instagram import publish_reel

    meta_file = CLIPS / vid / "clips.json"
    clips = json.loads(meta_file.read_text(encoding="utf-8"))
    clip = clips[int(idx) - 1]
    if clip.get("posted"):
        return clip["posted"]
    creds = creds_for(owner_chat() or None)
    if not all(creds):
        raise RuntimeError("Instagram isn't set up (instagram.txt)")
    link = publish_reel(CLIPS / vid / f"clip_{int(idx):02d}.mp4", caption or clip.get("post_caption") or clip["hook"],
                        creds=creds)
    clip["posted"], clip["post_caption"] = link, caption or clip.get("post_caption")
    meta_file.write_text(json.dumps(clips, indent=2), encoding="utf-8")
    return link


class Handler(BaseHTTPRequestHandler):
    server_version = "autoclip"

    def log_message(self, *args):  # keep the console for job output
        pass

    # ---- helpers
    def _authorized(self):
        if not PASSWORD:
            return True
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Basic "):
            try:
                _, pw = base64.b64decode(auth[6:]).decode("utf-8").split(":", 1)
                return hmac.compare_digest(pw, PASSWORD)
            except Exception:
                return False
        return False

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else (json.dumps(body) if ctype == "application/json" else body).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype + ("; charset=utf-8" if not isinstance(body, bytes) else ""))
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _json_body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}") if n else {}

    def _guard(self):
        if self._authorized():
            return True
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="autoclip"')
        self.send_header("Content-Length", "0")
        self.end_headers()
        return False

    # ---- routes
    def do_GET(self):
        if not self._guard():
            return
        path = self.path.split("?")[0]
        if path == "/":
            return self._send(200, PAGE, "text/html")
        if path == "/api/state":
            return self._send(200, {
                "presets": [{"name": k, "desc": v["desc"], "custom": bool(v.get("custom")), "note": v.get("note", ""),
                             "tags": v.get("tags", ""), "layout": v.get("layout", "")} for k, v in all_presets().items()],
                "history": load_history(),
                "jobs": JQ.recent(),
                "videos": list_videos(),
                "instagram": all(creds_for(owner_chat() or None)),
            })
        m = re.match(r"^/media/([^/]+)/([^/]+)$", path)
        if m and VID_RE.match(m.group(1)) and CLIP_RE.match(m.group(2)):
            return self._send_file(CLIPS / m.group(1) / m.group(2))
        self._send(404, {"error": "not found"})

    def _send_file(self, f):
        if not f.exists():
            return self._send(404, {"error": "not found"})
        size = f.stat().st_size
        start, end = 0, size - 1
        rng = re.match(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
        if rng and (rng.group(1) or rng.group(2)):  # phones need range requests to play video
            if rng.group(1):
                start = int(rng.group(1))
                end = int(rng.group(2)) if rng.group(2) else size - 1
            else:
                start = max(0, size - int(rng.group(2)))
            end = min(end, size - 1)
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        else:
            self.send_response(200)
        self.send_header("Content-Type", mimetypes.guess_type(f.name)[0] or "video/mp4")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        self.end_headers()
        with open(f, "rb") as fh:
            fh.seek(start)
            left = end - start + 1
            try:
                while left > 0:
                    chunk = fh.read(min(1 << 16, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def do_POST(self):
        if not self._guard():
            return
        try:
            body = self._json_body()
        except ValueError:
            return self._send(400, {"error": "bad json"})
        path = self.path.split("?")[0]
        try:
            if path == "/api/jobs":
                words = (body.get("url") or "").split()
                url = next((w for w in words if re.match(r"^https?://(www\.|m\.)?(youtube\.com|youtu\.be)/", w)), "")
                if not url:
                    return self._send(400, {"error": "Paste a YouTube link"})
                # like Telegram: words after the link are notes for the AI, #words are hashtags
                extra = [w for w in words if w != url]
                body["note"] = " ".join([str(body.get("note") or "")] + [w for w in extra if not w.startswith("#")]).strip()
                body["tags"] = " ".join([str(body.get("tags") or "")] + [w for w in extra if w.startswith("#")]).strip()
                job = JQ.submit(url, body.get("preset", "default"), body.get("clips", 3),
                                chat=owner_chat() or None, source="web",
                                note=str(body.get("note") or ""), tags=str(body.get("tags") or ""))
                return self._send(200, {"id": job.id})
            if path == "/api/post":
                vid = body.get("vid", "")
                if not VID_RE.match(vid):
                    return self._send(400, {"error": "bad video id"})
                link = post_clip(vid, int(body.get("idx", 0)), (body.get("caption") or "").strip())
                return self._send(200, {"link": link})
            if path == "/api/presets/save":
                name = save_custom(body.get("name"), body.get("note"), body.get("tags"), body.get("layout", "crop"))
                return self._send(200, {"name": name})
            if path == "/api/presets/delete":
                delete_custom(body.get("name"))
                return self._send(200, {"ok": True})
            if path == "/api/delete":
                vid = body.get("vid", "")
                if not VID_RE.match(vid) or not (CLIPS / vid).is_dir():
                    return self._send(400, {"error": "bad video id"})
                shutil.rmtree(CLIPS / vid)
                return self._send(200, {"ok": True})
        except ValueError as e:
            return self._send(400, {"error": str(e)[:300]})
        except Exception as e:
            return self._send(500, {"error": f"{type(e).__name__}: {e}"[:500]})
        self._send(404, {"error": "not found"})


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>autoclip</title>
<style>
:root{--bg:#0f1115;--card:#181b22;--line:#2a2f3a;--text:#e8eaf0;--mute:#9aa1ad;--acc:#7c9cff;--ok:#4cc38a;--bad:#ff6b6b}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:15px/1.45 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
main{max-width:1100px;margin:0 auto;padding:20px 16px 60px}h1{font-size:22px;margin:0 0 16px}h2{font-size:16px;margin:28px 0 10px;color:var(--mute);font-weight:600}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px}
form{display:flex;gap:8px;flex-wrap:wrap}input,select,textarea,button{font:inherit;color:var(--text);background:#11141a;border:1px solid var(--line);border-radius:8px;padding:9px 10px}
#url{flex:1 1 320px;min-width:0}select{max-width:100%;min-width:0}#preset{flex:1 1 220px}button{cursor:pointer;background:var(--acc);border-color:var(--acc);color:#0b0d12;font-weight:600}
button.ghost{background:transparent;color:var(--mute);border-color:var(--line)}button:disabled{opacity:.5;cursor:default}
.job{display:flex;justify-content:space-between;gap:10px;align-items:baseline}.job+.job{margin-top:10px;padding-top:10px;border-top:1px solid var(--line)}
.st{font-size:12px;padding:2px 8px;border-radius:99px;border:1px solid var(--line);color:var(--mute);white-space:nowrap}.st.running{color:var(--acc);border-color:var(--acc)}.st.done{color:var(--ok);border-color:var(--ok)}.st.failed{color:var(--bad);border-color:var(--bad)}
pre{margin:6px 0 0;white-space:pre-wrap;word-break:break-word;font-size:12px;color:var(--mute);max-height:140px;overflow:auto}
.vhead{display:flex;justify-content:space-between;gap:10px;align-items:center;margin:22px 0 8px}.vhead a{color:var(--text);text-decoration:none;font-weight:600}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(220px,1fr));gap:12px}
video{width:100%;aspect-ratio:9/16;background:#000;border-radius:8px;display:block}textarea{width:100%;min-height:110px;margin:8px 0;resize:vertical;font-size:13px}
.row{display:flex;gap:8px;align-items:center;justify-content:space-between}.mute{color:var(--mute);font-size:13px}.posted{color:var(--ok);font-size:13px;word-break:break-all}
.err{color:var(--bad);font-size:13px;margin-top:8px}
.chips{width:100%;display:flex;flex-wrap:wrap;gap:6px}.chips:empty{display:none}.chip{font-size:12px;padding:3px 9px;border-radius:99px;border:1px solid var(--line);color:var(--mute);cursor:pointer;background:transparent;font-weight:400}.chip:hover{color:var(--text);border-color:var(--acc)}
</style></head><body><main>
<h1>autoclip</h1>
<div class="card"><form id="f">
<input type="text" id="url" placeholder="YouTube link + what the video is about (+ #hashtags)" required>
<select id="preset"></select>
<select id="n"><option>1</option><option>2</option><option selected>3</option><option>4</option><option>5</option></select>
<input type="text" id="note" list="notes-dl" autocomplete="off" placeholder="About this video (optional): who is speaking, topic…" style="flex:1 1 420px;min-width:0">
<input type="text" id="tags" placeholder="Extra hashtags (optional): #tag1 #tag2" style="flex:1 1 220px;min-width:0">
<datalist id="notes-dl"></datalist>
<div id="chips" class="chips"></div>
<div class="row" style="width:100%"><span><button type="button" class="ghost" id="savep">Save as preset</button>
<button type="button" class="ghost" id="delp" style="display:none">Delete preset</button></span><button>Make clips</button></div>
</form><div class="err" id="ferr"></div></div>
<h2>Jobs</h2><div class="card" id="jobs"><span class="mute">No jobs yet.</span></div>
<h2>Clips</h2><div id="videos"><span class="mute">No clips yet.</span></div>
</main>
<script>
const $=s=>document.querySelector(s);let igOn=false,lastSig="";
const esc=s=>String(s??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
async function api(path,body){const r=await fetch(path,body?{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)}:{});
 const j=await r.json().catch(()=>({error:"bad response"}));if(!r.ok)throw new Error(j.error||r.status);return j}
function renderJobs(jobs){const el=$("#jobs");if(!jobs.length){el.innerHTML='<span class="mute">No jobs yet.</span>';return}
 el.innerHTML=jobs.slice(0,8).map(j=>`<div class="job-wrap"><div class="job"><div><b>#${j.id}</b> ${esc(j.preset)} · ${j.clips} clips · <span class="mute">${esc(j.source)}</span><div class="mute">${esc(j.url)}</div>${j.note||j.tags?`<div class="mute">${esc(j.note)} ${esc(j.tags)}</div>`:""}</div>
 <span class="st ${j.status}">${j.status}${j.status!=="queued"?` · ${j.minutes}m`:""}</span></div>${j.status==="running"?`<pre>${esc(j.log.slice(-8).join("\n"))}</pre>`:j.status==="failed"?`<pre>${esc(j.log.slice(-30).join("\n"))}</pre>`:""}</div>`).join("")}
function renderVideos(vs){const el=$("#videos");if(!vs.length){el.innerHTML='<span class="mute">No clips yet.</span>';return}
 el.innerHTML=vs.map(v=>`<div class="vhead"><a href="${esc(v.url||"#")}" target="_blank">${esc(v.title)}</a>
 <button class="ghost" onclick="delVid('${v.vid}')">Delete (${v.size_mb} MB)</button></div><div class="grid">${v.clips.map(c=>`<div class="card">
 <video src="${c.media}" controls preload="metadata" playsinline></video>
 <div class="mute" style="margin-top:8px">Clip ${c.idx}${c.seconds?` · ${c.seconds}s`:""}</div>
 ${c.posted?`<div class="posted">✅ Posted: <a class="posted" href="${esc(c.posted)}" target="_blank">${esc(c.posted)}</a></div>`:
 `<textarea id="cap-${v.vid}-${c.idx}">${esc(c.caption)}</textarea>
 <div class="row"><span class="mute"></span>${igOn?`<button onclick="post('${v.vid}',${c.idx},this)">Post to Instagram</button>`:`<span class="mute">Instagram not set up</span>`}</div>
 <div class="err" id="err-${v.vid}-${c.idx}"></div>`}</div>`).join("")}</div>`).join("")}
let presets=[],presetSig="",histSig="";
function renderPresets(list,keep){const sel=keep||$("#preset").value||"default";presets=list;
 $("#preset").innerHTML=list.map(p=>`<option value="${esc(p.name)}">${p.custom?"★ ":""}${esc(p.name)} – ${esc(p.desc)}</option>`).join("");
 if(list.some(p=>p.name===sel))$("#preset").value=sel;$("#delp").style.display=cur()?.custom?"":"none"}
const cur=()=>presets.find(p=>p.name===$("#preset").value);
function renderHistory(h){$("#notes-dl").innerHTML=h.notes.map(n=>`<option value="${esc(n)}">`).join("");
 $("#chips").innerHTML=h.tags.length?`<span class="mute" style="font-size:12px">Recent:</span>`+h.tags.slice(0,15).map(t=>`<button type="button" class="chip" data-t="${esc(t)}">${esc(t)}</button>`).join(""):""}
$("#chips").onclick=e=>{const t=e.target.dataset?.t;if(!t)return;const cur=$("#tags").value.split(/\s+/).filter(Boolean);
 if(!cur.some(x=>x.toLowerCase()===t.toLowerCase()))$("#tags").value=[...cur,t].join(" ")};
$("#preset").onchange=()=>{const p=cur();$("#delp").style.display=p?.custom?"":"none";if(p?.custom){$("#note").value=p.note;$("#tags").value=p.tags}};
$("#savep").onclick=async()=>{const name=prompt("Preset name (letters/numbers, e.g. speed):",cur()?.custom?cur().name:"");if(!name)return;
 const blur=confirm("Are there usually 2 or more people in the frame?\nOK = keep the whole frame (blur layout)\nCancel = full-screen crop");
 try{const r=await api("/api/presets/save",{name,note:$("#note").value,tags:$("#tags").value,layout:blur?"blur":"crop"});presetSig="";await refresh();renderPresets(presets,r.name);$("#ferr").textContent=""}catch(err){$("#ferr").textContent=err.message}};
$("#delp").onclick=async()=>{const p=cur();if(!p?.custom||!confirm(`Delete preset '${p.name}'?`))return;
 try{await api("/api/presets/delete",{name:p.name});presetSig="";await refresh();renderPresets(presets,"default")}catch(err){$("#ferr").textContent=err.message}};
async function refresh(){try{const s=await api("/api/state");igOn=s.instagram;
 const ps=JSON.stringify(s.presets);if(ps!==presetSig){presetSig=ps;renderPresets(s.presets)}
 const hs=JSON.stringify(s.history);if(hs!==histSig){histSig=hs;renderHistory(s.history)}
 renderJobs(s.jobs);const sig=JSON.stringify(s.videos);if(sig!==lastSig&&!document.activeElement.matches("textarea")){lastSig=sig;renderVideos(s.videos)}}catch(e){}}
$("#f").onsubmit=async e=>{e.preventDefault();$("#ferr").textContent="";try{await api("/api/jobs",{url:$("#url").value,preset:$("#preset").value,clips:+$("#n").value,note:$("#note").value,tags:$("#tags").value});$("#url").value="";if(!cur()?.custom){$("#note").value="";$("#tags").value=""}refresh()}catch(err){$("#ferr").textContent=err.message}};
async function post(vid,idx,btn){const cap=$(`#cap-${vid}-${idx}`).value;btn.disabled=true;btn.textContent="Posting…";$(`#err-${vid}-${idx}`).textContent="";
 try{await api("/api/post",{vid,idx,caption:cap});lastSig="";refresh()}catch(err){$(`#err-${vid}-${idx}`).textContent=err.message;btn.disabled=false;btn.textContent="Post to Instagram"}}
async function delVid(vid){if(!confirm("Delete this video's clips and downloads from this computer?"))return;try{await api("/api/delete",{vid});lastSig="";refresh()}catch(err){alert(err.message)}}
refresh();setInterval(refresh,3000);
</script></body></html>"""


def main():
    global PASSWORD
    ap = argparse.ArgumentParser(description="autoclip web dashboard + Telegram bot")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--lan", action="store_true", help="allow phones on the same Wi-Fi (needs web_password.txt)")
    ap.add_argument("--no-bot", action="store_true", help="don't start the Telegram bot")
    a = ap.parse_args()

    if PASSWORD_FILE.exists():
        PASSWORD = PASSWORD_FILE.read_text(encoding="utf-8-sig").strip().splitlines()[0].strip()
    if a.lan and len(PASSWORD) < 6:
        sys.exit("--lan needs a password: create web_password.txt next to app.py with a password (6+ characters).")

    if not a.no_bot:
        from bot import run_bot
        threading.Thread(target=run_bot, args=(JQ,), daemon=True).start()

    host = "0.0.0.0" if a.lan else "127.0.0.1"
    server = ThreadingHTTPServer((host, a.port), Handler)
    print(f"[app] dashboard: http://localhost:{a.port}", flush=True)
    if a.lan:
        print(f"[app] from your phone (same Wi-Fi): http://{lan_ip()}:{a.port}  (user: anything, password: web_password.txt)", flush=True)
    print("[app] close this window or press Ctrl+C to stop", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[app] stopped", flush=True)


if __name__ == "__main__":
    main()
