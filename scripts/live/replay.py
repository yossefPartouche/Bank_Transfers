"""Replay recorded traces in the browser. Run: python -m scripts.live.replay  → http://localhost:8070
(How it works: one recording at a time) and http://localhost:8070/race (Scale: two recordings race).

Serves page.html and the trace files of scripts/live/traces/ (made by scripts.live.record).
Playing only reads a recording. "Record again" (POST /record/<case>) runs scripts.live.record for
that case on the code as it is now: real servers, real Postgres (its tables are reset), then check.
A small case gets today's words from scenarios.py (title, sentences), so they can change without
recording again.
"""
import importlib
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse

from scripts.live import scenarios

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]                          # the repository
_recording = threading.Lock()                   # one recording at a time: they share Postgres
TRACES = HERE / "traces"
PORT = int(os.environ.get("REPLAY_PORT", 8070))
_meta_cache = {}                                # (name, mtime) -> summary

app = FastAPI()


def summary(path):
    key = (path.name, path.stat().st_mtime)
    if key not in _meta_cache:
        tr = json.loads(path.read_text())
        m = tr["meta"]
        _meta_cache[key] = {"name": path.name, "version": m["version"]["label"], "workload": m["workload_label"],
                            "setup": m["setup"], "transfers": m["transfers"], "clients": m["clients"],
                            "recorded_at": m["recorded_at"], "mtime": path.stat().st_mtime,
                            "code": m.get("code"), "checked": (m.get("check") or {}).get("ok"),
                            "case": (m.get("scenario") or {}).get("n")}
    return _meta_cache[key]


@app.get("/", response_class=HTMLResponse)
def page():
    return (HERE / "page.html").read_text()


@app.get("/race", response_class=HTMLResponse)
def race_page():
    return (HERE / "race.html").read_text()


@app.get("/races")
def races():
    """The "Scale" questions, with today's words (scenarios.py is reloaded)."""
    return [r for r in importlib.reload(scenarios).RACES
            if all((TRACES / f).exists() for _, f in r["lanes"])]


@app.get("/traces")
def traces():
    # race-*.json belong to the races (/race), not to the main page's list
    files = [p for p in TRACES.glob("*.json") if not p.name.startswith("race-")] if TRACES.exists() else []
    by_n = {s["n"]: s for s in importlib.reload(scenarios).SCENARIOS}      # a case's title: today's words
    return sorted(({**s, "workload": by_n[s["case"]]["title"]} if s["case"] in by_n else s
                   for s in map(summary, files)), key=lambda s: s["name"])


@app.get("/traces/{name}")
def trace(name: str):
    path = (TRACES / name).resolve()
    if path.parent != TRACES.resolve() or not path.exists():
        raise HTTPException(404)
    if path.name.startswith("case"):
        tr = json.loads(path.read_text())
        sc = tr["meta"].get("scenario") or {}
        now = importlib.reload(scenarios).BY_ID.get(sc.get("id"))      # edited words show on reload
        if now:
            sc.update({k: now[k] for k in ("title", "watch", "moments", "tags") if k in now})
            tr["meta"]["workload_label"] = now["title"]
        return tr
    return FileResponse(path, media_type="application/json")


@app.post("/record/{case_id}")
def record_again(case_id: str):
    """Record this case again, for real, on the code as it is now. Takes a few seconds."""
    if case_id not in importlib.reload(scenarios).BY_ID:
        raise HTTPException(404)
    if not _recording.acquire(blocking=False):
        raise HTTPException(409, "a recording is already running")
    try:
        r = subprocess.run([sys.executable, "-m", "scripts.live.record", "--scenario", case_id],
                           cwd=ROOT, capture_output=True, text=True, timeout=600)
    finally:
        _recording.release()
    out = (r.stdout + r.stderr).strip()
    return {"ok": r.returncode == 0, "output": out[-3000:]}


def main():
    import uvicorn
    print(f"Replay on http://localhost:{PORT}  ({len(list(TRACES.glob('*.json')))} traces in {TRACES})")
    uvicorn.run(app, port=PORT, log_level="warning")


if __name__ == "__main__":
    main()
