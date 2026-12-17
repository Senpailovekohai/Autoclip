"""One queue for all clip jobs (from Telegram and from the web dashboard), so only one runs on the GPU at a time."""
import itertools
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

from presets import all_presets, remember

HERE = Path(__file__).resolve().parent
AUTOCLIP = HERE / "autoclip.py"


class Job:
    _ids = itertools.count(1)

    def __init__(self, url, preset, n, chat, source, note="", tags=""):
        self.id = next(self._ids)
        self.url, self.preset, self.n, self.chat, self.source = url, preset, n, chat, source
        self.note, self.tags = (note or "").strip()[:500], (tags or "").strip()[:200]
        self.status = "queued"  # queued -> running -> done / failed
        self.log = []
        self.created = time.time()
        self.started = self.finished = None

    def as_dict(self, log_lines=30):
        return {
            "id": self.id, "url": self.url, "preset": self.preset, "clips": self.n, "source": self.source,
            "note": self.note, "tags": self.tags,
            "status": self.status, "log": self.log[-log_lines:],
            "minutes": round(((self.finished or time.time()) - (self.started or time.time())) / 60, 1),
        }


class JobQueue:
    def __init__(self):
        self.q = queue.Queue()
        self.jobs = []
        self.lock = threading.Lock()
        self.listeners = []  # functions called with the job when it finishes
        threading.Thread(target=self._worker, daemon=True).start()

    def submit(self, url, preset="default", n=3, chat=None, source="web", note="", tags=""):
        presets = all_presets()
        if preset not in presets:
            preset = "default"
        job = Job(url, preset, max(1, min(int(n), 10)), chat, source, note, tags)
        job.args = list(presets[preset]["args"])
        p = presets[preset]
        if p.get("custom") and job.note.strip() == p.get("note", "").strip():
            job.note = ""  # the preset's own note is already the AI context; don't send it twice
        if p.get("custom") and set(job.tags.lower().split()) <= set(p.get("tags", "").lower().split()):
            job.tags = ""
        try:
            remember(note, tags)
        except OSError:
            pass
        with self.lock:
            self.jobs.append(job)
            self.jobs = self.jobs[-50:]
        self.q.put(job)
        return job

    def waiting_ahead(self, job):
        with self.lock:
            return sum(1 for j in self.jobs if j.status in ("queued", "running") and j.id < job.id)

    def recent(self, n=20):
        with self.lock:
            return [j.as_dict() for j in reversed(self.jobs[-n:])]

    def _worker(self):
        while True:
            job = self.q.get()
            job.status, job.started = "running", time.time()
            cmd = [sys.executable, str(AUTOCLIP), job.url, "--clips", str(job.n), *job.args]
            if job.chat:
                cmd += ["--chat", str(job.chat)]
            if job.note:
                cmd += ["--note", job.note]
            if job.tags:
                cmd += ["--extra-tags", job.tags]
            env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
            try:
                proc = subprocess.Popen(cmd, cwd=HERE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                        text=True, encoding="utf-8", errors="replace", env=env)
                for line in proc.stdout:
                    line = line.rstrip()
                    if line:
                        job.log.append(line)
                        job.log = job.log[-300:]
                        try:
                            print(f"[job {job.id}] {line}", flush=True)
                        except UnicodeEncodeError:
                            print(f"[job {job.id}] {line.encode('ascii', 'replace').decode()}", flush=True)
                proc.wait()
                job.status = "done" if proc.returncode == 0 else "failed"
            except Exception as e:
                job.log.append(f"{type(e).__name__}: {e}")
                job.status = "failed"
            job.finished = time.time()
            for fn in self.listeners:
                try:
                    fn(job)
                except Exception as e:
                    print(f"[jobs] listener error: {e}", flush=True)
