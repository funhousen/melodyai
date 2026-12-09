"""Melody AI API. Serves the frontend and the REST API from one Render service."""
import hmac, os, uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

SB = os.environ.get("SUPABASE_URL", "").rstrip("/")
KEY = os.environ.get("SUPABASE_SERVICE_KEY", "")
ANON = os.environ.get("SUPABASE_ANON_KEY", "")
WORKER_TOKEN = os.environ.get("WORKER_TOKEN", "")
STALE_SECONDS = 900          # a running job with no progress for 15 min is requeued
MAX_AUDIO = 60 * 1024 * 1024
CTYPES = {".wav": "audio/wav", ".mp3": "audio/mpeg", ".flac": "audio/flac"}
SRC_TYPES = {**CTYPES, ".m4a": "audio/mp4", ".ogg": "audio/ogg"}
MAX_SOURCE = 25 * 1024 * 1024
VOICE_TYPES = {".webm": "audio/webm", ".ogg": "audio/ogg", ".wav": "audio/wav", ".m4a": "audio/mp4", ".mp4": "audio/mp4", ".mp3": "audio/mpeg"}
MAX_VOICE = 10 * 1024 * 1024
FRONT = Path(__file__).resolve().parents[2] / "frontend"

app = FastAPI(title="Melody AI")
http = httpx.AsyncClient(timeout=60)
now = lambda: datetime.now(timezone.utc).isoformat()


def hdr(extra=None):
    return {"apikey": KEY, "Authorization": f"Bearer {KEY}", **(extra or {})}


async def rest(method, table, params=None, json=None, one=False):
    if not SB or not KEY:
        raise HTTPException(503, "Server is missing its Supabase settings.")
    r = await http.request(method, f"{SB}/rest/v1/{table}", params=params, json=json,
                           headers=hdr({"Prefer": "return=representation"}))
    if r.status_code >= 300:
        raise HTTPException(502, f"Database error: {r.text[:200]}")
    data = r.json() if r.text else []
    return (data[0] if data else None) if one else data


async def user(authorization: str = Header(None)):
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "Sign in first.")
    r = await http.get(f"{SB}/auth/v1/user", headers={"apikey": ANON or KEY, "Authorization": authorization})
    if r.status_code != 200:
        raise HTTPException(401, "Session expired. Sign in again.")
    return r.json()["id"]


async def worker(x_worker_token: str = Header("")):
    if not WORKER_TOKEN or not hmac.compare_digest(x_worker_token, WORKER_TOKEN):
        raise HTTPException(403, "Invalid worker token.")


async def sign(path):
    if not path:
        return None
    r = await http.post(f"{SB}/storage/v1/object/sign/songs/{path}", json={"expiresIn": 3600}, headers=hdr())
    return f"{SB}/storage/v1{r.json()['signedURL']}" if r.status_code == 200 else None


class GenReq(BaseModel):
    title: str = Field("Untitled", max_length=80)
    prompt: str = Field("", max_length=500)
    lyrics: str = Field("", max_length=4000)
    genre: str = Field("Pop", max_length=40)
    language: str = Field("English", max_length=40)
    vocal_type: str = Field("Male", max_length=20)
    mood: str = Field("Uplifting", max_length=40)
    bpm: int | None = Field(None, ge=60, le=180)
    instrumental: bool = False
    duration: int = Field(180, ge=30, le=300)


@app.get("/health")
async def health():
    return {"ok": True}


@app.get("/api/config")
async def config():
    return {"supabase_url": SB, "anon_key": ANON}


@app.post("/api/generate")
async def generate(req: GenReq, uid: str = Depends(user)):
    if not (req.prompt.strip() or req.lyrics.strip()):
        raise HTTPException(422, "Add a song description or lyrics.")
    song = await rest("POST", "songs", one=True, json={
        "user_id": uid, "title": req.title or "Untitled", "prompt": req.prompt, "lyrics": req.lyrics,
        "genre": req.genre, "language": req.language, "mood": req.mood, "status": "queued",
        "vocal_type": "Instrumental" if req.instrumental else req.vocal_type})
    job = await rest("POST", "generation_jobs", one=True, json={
        "user_id": uid, "song_id": song["id"], "job_type": "song", "status": "queued",
        "progress": 0, "params": {"bpm": req.bpm, "duration": req.duration}})
    return {"job_id": job["id"], "song_id": song["id"]}


@app.get("/api/jobs/{job_id}")
async def get_job(job_id: str, uid: str = Depends(user)):
    job = await rest("GET", "generation_jobs", one=True, params={"id": f"eq.{job_id}", "user_id": f"eq.{uid}"})
    if not job:
        raise HTTPException(404, "Job not found.")
    return job


@app.get("/api/songs")
async def list_songs(uid: str = Depends(user)):
    songs = await rest("GET", "songs", params={"user_id": f"eq.{uid}", "order": "created_at.desc"})
    for s in songs:
        s["audio_url"] = await sign(s.get("audio_path")) if s["status"] == "done" else None
    return songs


@app.get("/api/songs/{song_id}")
async def get_song(song_id: str, uid: str = Depends(user)):
    s = await rest("GET", "songs", one=True, params={"id": f"eq.{song_id}", "user_id": f"eq.{uid}"})
    if not s:
        raise HTTPException(404, "Song not found.")
    s["audio_url"] = await sign(s.get("audio_path"))
    return s


@app.delete("/api/songs/{song_id}")
async def delete_song(song_id: str, uid: str = Depends(user)):
    s = await rest("GET", "songs", one=True, params={"id": f"eq.{song_id}", "user_id": f"eq.{uid}"})
    if not s:
        raise HTTPException(404, "Song not found.")
    job = await rest("GET", "generation_jobs", one=True, params={"song_id": f"eq.{song_id}"})
    src = ((job or {}).get("params") or {}).get("src_path")
    if src:  # also remove the uploaded source file
        await http.delete(f"{SB}/storage/v1/object/songs/{src}", headers=hdr())
    if s.get("audio_path"):
        await http.delete(f"{SB}/storage/v1/object/songs/{s['audio_path']}", headers=hdr())
    await rest("DELETE", "songs", params={"id": f"eq.{song_id}", "user_id": f"eq.{uid}"})
    return {"deleted": True}


@app.post("/api/covers")
async def create_cover(file: UploadFile = File(...), title: str = Form("Untitled cover"), style: str = Form(""),
                       strength: float = Form(0.7), lyrics: str = Form(""), rights: str = Form(""), voice_id: str = Form(""), vocals_only: str = Form(""), lead_only: str = Form(""),
                       uid: str = Depends(user)):
    if rights.lower() not in ("on", "true", "1"):
        raise HTTPException(422, "Confirm you have the rights to this audio.")
    ext = Path(file.filename or "").suffix.lower()
    if ext not in SRC_TYPES:
        raise HTTPException(415, "Use an MP3, WAV, FLAC, M4A or OGG file.")
    if not 0.1 <= strength <= 1.0:
        raise HTTPException(422, "Strength must be between 0.1 and 1.0.")
    data = await file.read()
    if not data or len(data) > MAX_SOURCE:
        raise HTTPException(413, "File is empty or larger than 25 MB.")
    params = {"task": "cover", "strength": strength, "rights_confirmed": True}
    prompt, genre = style[:500], "Cover"
    if voice_id:
        try:
            uuid.UUID(voice_id)
        except ValueError:
            raise HTTPException(422, "Invalid voice.")
        v = await rest("GET", "voice_models", one=True, params={"id": f"eq.{voice_id}", "user_id": f"eq.{uid}"})
        if not v:
            raise HTTPException(404, "Voice not found.")
        params.update({"task": "voice_cover", "voice_path": v["model_path"],
                       "vocals_only": vocals_only.lower() in ("on", "true", "1"),
                       "lead_only": lead_only.lower() in ("on", "true", "1")})
        prompt, genre = f"Voice: {v['voice_name']}", "Voice cover"
    path = f"{uid}/sources/{uuid.uuid4().hex}{ext}"
    params["src_path"] = path
    r = await http.post(f"{SB}/storage/v1/object/songs/{path}", content=data,
                        headers=hdr({"Content-Type": SRC_TYPES[ext], "x-upsert": "true"}))
    if r.status_code >= 300:
        raise HTTPException(502, f"Storage error: {r.text[:200]}")
    song = await rest("POST", "songs", one=True, json={
        "user_id": uid, "title": (title or "Untitled cover")[:80], "prompt": prompt, "lyrics": lyrics[:4000],
        "genre": genre, "language": "Auto", "mood": "", "vocal_type": "Cover", "status": "queued"})
    job = await rest("POST", "generation_jobs", one=True, json={
        "user_id": uid, "song_id": song["id"], "job_type": "cover", "status": "queued", "progress": 0,
        "params": params})
    return {"job_id": job["id"], "song_id": song["id"]}


@app.post("/api/voices")
async def add_voice(file: UploadFile = File(...), voice_name: str = Form("My voice"), consent: str = Form(""),
                    uid: str = Depends(user)):
    if consent.lower() not in ("on", "true", "1"):
        raise HTTPException(422, "Confirm this is your own voice.")
    ext = Path(file.filename or "").suffix.lower()
    if ext not in VOICE_TYPES:
        raise HTTPException(415, "Unsupported recording type.")
    data = await file.read()
    if not data or len(data) > MAX_VOICE:
        raise HTTPException(413, "Recording is empty or larger than 10 MB.")
    path = f"{uid}/voices/{uuid.uuid4().hex}{ext}"
    r = await http.post(f"{SB}/storage/v1/object/songs/{path}", content=data,
                        headers=hdr({"Content-Type": VOICE_TYPES[ext], "x-upsert": "true"}))
    if r.status_code >= 300:
        raise HTTPException(502, f"Storage error: {r.text[:200]}")
    row = await rest("POST", "voice_models", one=True, json={
        "user_id": uid, "voice_name": (voice_name.strip() or "My voice")[:40], "model_path": path, "consent_confirmed": True})
    return {"id": row["id"], "voice_name": row["voice_name"]}


@app.get("/api/voices")
async def list_voices(uid: str = Depends(user)):
    rows = await rest("GET", "voice_models", params={"user_id": f"eq.{uid}", "order": "created_at.desc"})
    return [{"id": r["id"], "voice_name": r["voice_name"], "created_at": r["created_at"]} for r in rows]


@app.delete("/api/voices/{voice_id}")
async def delete_voice(voice_id: str, uid: str = Depends(user)):
    try:
        uuid.UUID(voice_id)
    except ValueError:
        raise HTTPException(422, "Invalid voice.")
    v = await rest("GET", "voice_models", one=True, params={"id": f"eq.{voice_id}", "user_id": f"eq.{uid}"})
    if not v:
        raise HTTPException(404, "Voice not found.")
    await http.delete(f"{SB}/storage/v1/object/songs/{v['model_path']}", headers=hdr())
    await rest("DELETE", "voice_models", params={"id": f"eq.{voice_id}", "user_id": f"eq.{uid}"})
    return {"deleted": True}


# Features whose AI models are not connected. They answer honestly instead of faking output.
def _not_connected(msg):
    async def h():
        raise HTTPException(501, msg)
    return h

for path, msg in {
    "/api/lyrics/generate": "Lyrics generation is not connected: no language model is set up.",
    "/api/artwork/generate": "Artwork generation is not connected: no image model is set up.",
}.items():
    app.add_api_route(path, _not_connected(msg), methods=["POST"])


# ---- Worker endpoints (called by the Colab/Kaggle GPU worker with X-Worker-Token) ----
@app.post("/worker/claim", dependencies=[Depends(worker)])
async def claim():
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=STALE_SECONDS)).isoformat()
    await rest("PATCH", "generation_jobs", params={"status": "eq.running", "updated_at": f"lt.{cutoff}"},
               json={"status": "queued", "progress": 0})
    job = await rest("GET", "generation_jobs", one=True,
                     params={"status": "eq.queued", "order": "created_at.asc", "limit": 1})
    if not job:
        return {"job": None}
    got = await rest("PATCH", "generation_jobs", one=True,
                     params={"id": f"eq.{job['id']}", "status": "eq.queued"},
                     json={"status": "running", "updated_at": now()})
    if not got:
        return {"job": None}
    await rest("PATCH", "songs", params={"id": f"eq.{job['song_id']}"}, json={"status": "running"})
    song = await rest("GET", "songs", one=True, params={"id": f"eq.{job['song_id']}"})
    src = (got.get("params") or {}).get("src_path")
    vp = (got.get("params") or {}).get("voice_path")
    return {"job": got, "song": song, "src_url": await sign(src) if src else None,
            "voice_url": await sign(vp) if vp else None}


class Progress(BaseModel):
    job_id: str
    progress: int = Field(ge=0, le=100)
    model_name: str | None = None


@app.post("/worker/progress", dependencies=[Depends(worker)])
async def progress(p: Progress):
    body = {"progress": p.progress, "updated_at": now()}
    if p.model_name:
        body["model_name"] = p.model_name
    await rest("PATCH", "generation_jobs", params={"id": f"eq.{p.job_id}"}, json=body)
    return {"ok": True}


@app.post("/worker/complete", dependencies=[Depends(worker)])
async def complete(job_id: str = Form(...), model_name: str = Form(""), file: UploadFile = File(...)):
    job = await rest("GET", "generation_jobs", one=True, params={"id": f"eq.{job_id}"})
    if not job:
        raise HTTPException(404, "Job not found.")
    data = await file.read()
    if not data or len(data) > MAX_AUDIO:
        raise HTTPException(413, "Audio file is empty or too large.")
    song = await rest("GET", "songs", one=True, params={"id": f"eq.{job['song_id']}"})
    ext = Path(file.filename or "").suffix.lower()
    if ext not in CTYPES:
        raise HTTPException(415, "Unsupported audio type.")
    path = f"{song['user_id']}/{song['id']}{ext}"
    r = await http.post(f"{SB}/storage/v1/object/songs/{path}", content=data,
                        headers=hdr({"Content-Type": CTYPES[ext], "x-upsert": "true"}))
    if r.status_code >= 300:
        raise HTTPException(502, f"Storage error: {r.text[:200]}")
    await rest("PATCH", "songs", params={"id": f"eq.{song['id']}"}, json={"status": "done", "audio_path": path})
    await rest("PATCH", "generation_jobs", params={"id": f"eq.{job_id}"},
               json={"status": "done", "progress": 100, "model_name": model_name, "updated_at": now()})
    return {"ok": True}


class Fail(BaseModel):
    job_id: str
    error: str = Field(max_length=500)


@app.post("/worker/fail", dependencies=[Depends(worker)])
async def fail(f: Fail):
    job = await rest("PATCH", "generation_jobs", one=True, params={"id": f"eq.{f.job_id}"},
                     json={"status": "failed", "error_message": f.error, "updated_at": now()})
    if job:
        await rest("PATCH", "songs", params={"id": f"eq.{job['song_id']}"},
                   json={"status": "failed", "error_message": f.error})
    return {"ok": True}


if FRONT.exists():
    app.mount("/", StaticFiles(directory=FRONT, html=True), name="frontend")
