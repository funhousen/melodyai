"""Melody AI API. Serves the frontend and the REST API from one Render service."""
import asyncio, hashlib, hmac, json, os, re, time, uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

SB = os.environ.get("SUPABASE_URL", "").rstrip("/")
KEY = os.environ.get("SUPABASE_SERVICE_KEY", "")
ANON = os.environ.get("SUPABASE_ANON_KEY", "")
WORKER_TOKEN = os.environ.get("WORKER_TOKEN", "")
STALE_SECONDS = 900          # a running job with no progress for 15 min is requeued
MAX_AUDIO = 60 * 1024 * 1024
CTYPES = {".wav": "audio/wav", ".mp3": "audio/mpeg", ".flac": "audio/flac", ".mp4": "video/mp4"}
SRC_TYPES = {**CTYPES, ".m4a": "audio/mp4", ".ogg": "audio/ogg"}
MAX_SOURCE = 25 * 1024 * 1024
MAX_CLEANUP = 50 * 1024 * 1024
VOICE_TYPES = {".webm": "audio/webm", ".ogg": "audio/ogg", ".wav": "audio/wav", ".m4a": "audio/mp4", ".mp4": "audio/mp4", ".mp3": "audio/mpeg"}
MAX_VOICE = 10 * 1024 * 1024

# ---- Plans and pricing: change the numbers here ----
PAYSTACK_KEY = os.environ.get("PAYSTACK_SECRET_KEY", "")
SITE_URL = os.environ.get("SITE_URL", "https://melodyai-mxql.onrender.com").rstrip("/")
RATE = float(os.environ.get("RATE_KES_PER_USD", "130"))  # fixed conversion used for every price
GEO_URL = os.environ.get("GEO_URL", "https://ipapi.co/{ip}/country/")
PRICES_USD = {"weekly": 2, "monthly": 7}
PERIOD_DAYS = {"weekly": 7, "monthly": 30}
LIMITS = {  # songs counted over a rolling window; covers count as songs
    "free": {"songs": 2, "window_days": 7, "max_seconds": 58, "covers": False},
    "weekly": {"songs": 15, "window_days": 7, "max_seconds": 300, "covers": True},
    "monthly": {"songs": 80, "window_days": 30, "max_seconds": 300, "covers": True},
}
LIMITS["admin"] = {"songs": 10**9, "window_days": 7, "max_seconds": 300, "covers": True}
CFG = {"rate": RATE, "free_retention_days": 0}  # editable by admins at runtime
kes = lambda plan: int(round(PRICES_USD[plan] * CFG["rate"]))
ADMINS = {x.strip() for x in os.environ.get("ADMIN_USER_IDS", "").split(",") if x.strip()}  # user ids, set on Render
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


async def user_full(authorization: str = Header(None)):
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "Sign in first.")
    r = await http.get(f"{SB}/auth/v1/user", headers={"apikey": ANON or KEY, "Authorization": authorization})
    if r.status_code != 200:
        raise HTTPException(401, "Session expired. Sign in again.")
    return r.json()


async def current_plan(uid):
    if uid in ADMINS:
        return "admin", None
    row = await rest("GET", "subscriptions", one=True, params={"user_id": f"eq.{uid}"})
    if row and datetime.fromisoformat(row["expires_at"]) > datetime.now(timezone.utc):
        return row["plan"], row["expires_at"]
    return "free", None


async def used(uid, lim):
    cutoff = (datetime.now(timezone.utc) - timedelta(days=lim["window_days"])).isoformat()
    return await rest("GET", "songs", params={"user_id": f"eq.{uid}", "created_at": f"gte.{cutoff}",
                                              "status": "neq.failed", "vocal_type": "not.in.(Lyrics,Video,Cleanup)", "select": "id,created_at", "order": "created_at.asc"})


async def check_quota(uid):
    plan, _ = await current_plan(uid)
    lim = LIMITS[plan]
    if len(await used(uid, lim)) >= lim["songs"]:
        hint = " Upgrade for more." if plan == "free" else ""
        raise HTTPException(429, f"Limit reached: {lim['songs']} songs per {lim['window_days']} days on the {plan} plan.{hint}")
    return plan, lim


WORKERS = {}  # worker name -> last time it called the server (in memory)
WORKER_ONLINE_SECONDS = 900


async def worker(x_worker_token: str = Header(""), x_worker_name: str = Header("worker")):
    if not WORKER_TOKEN or not hmac.compare_digest(x_worker_token, WORKER_TOKEN):
        raise HTTPException(403, "Invalid worker token.")
    WORKERS[re.sub(r"[^\w.-]", "", x_worker_name)[:30] or "worker"] = time.time()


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
    accept_terms: bool = False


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
    plan, lim = await check_quota(uid)
    if plan == "free" and not req.accept_terms:
        raise HTTPException(422, "Tick the box confirming free-plan songs belong to Melody AI, or upgrade.")
    song = await rest("POST", "songs", one=True, json={
        "user_id": uid, "title": req.title or "Untitled", "prompt": req.prompt, "lyrics": req.lyrics,
        "genre": req.genre, "language": req.language, "mood": req.mood, "status": "queued",
        "owner": "platform" if plan == "free" else "user",
        "vocal_type": "Instrumental" if req.instrumental else req.vocal_type})
    job = await rest("POST", "generation_jobs", one=True, json={
        "user_id": uid, "song_id": song["id"], "job_type": "song", "status": "queued",
        "progress": 0, "params": {"bpm": req.bpm, "duration": min(req.duration, lim["max_seconds"])}})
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
    plan, lim = await check_quota(uid)
    if not lim["covers"]:
        raise HTTPException(403, "Covers are available on the paid plans.")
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


@app.post("/api/mixes")
async def create_mix(file: UploadFile = File(...), song_id: str = Form(...), gain: float = Form(1.0),
                     offset: float = Form(0.0), rights: str = Form(""), uid: str = Depends(user)):
    """Layer the user's own instrument recording over one of their finished songs."""
    if rights.lower() not in ("on", "true", "1"):
        raise HTTPException(422, "Confirm the recording is yours or you have permission to use it.")
    plan, lim = await check_quota(uid)
    if not lim["covers"]:
        raise HTTPException(403, "Adding your own instrument is available on the paid plans.")
    if not (0.2 <= gain <= 3.0 and 0 <= offset <= 60):
        raise HTTPException(422, "Volume or start time is out of range.")
    try:
        uuid.UUID(song_id)
    except ValueError:
        raise HTTPException(422, "Invalid song.")
    base = await rest("GET", "songs", one=True, params={"id": f"eq.{song_id}", "user_id": f"eq.{uid}"})
    if not base or base["status"] != "done" or not base.get("audio_path"):
        raise HTTPException(404, "Song not found or not finished.")
    allowed = {**SRC_TYPES, **VOICE_TYPES}
    ext = Path(file.filename or "").suffix.lower()
    if ext not in allowed:
        raise HTTPException(415, "Use an MP3, WAV, FLAC, M4A, OGG or WEBM recording.")
    data = await file.read()
    if not data or len(data) > MAX_SOURCE:
        raise HTTPException(413, "Recording is empty or larger than 25 MB.")
    path = f"{uid}/sources/{uuid.uuid4().hex}{ext}"
    r = await http.post(f"{SB}/storage/v1/object/songs/{path}", content=data,
                        headers=hdr({"Content-Type": allowed[ext], "x-upsert": "true"}))
    if r.status_code >= 300:
        raise HTTPException(502, f"Storage error: {r.text[:200]}")
    song = await rest("POST", "songs", one=True, json={
        "user_id": uid, "title": f"{base.get('title') or 'Untitled'} + my instrument"[:80], "prompt": "Instrument layer",
        "lyrics": "", "genre": base.get("genre"), "language": base.get("language"), "mood": "", "vocal_type": "Mix",
        "status": "queued", "owner": "user"})
    job = await rest("POST", "generation_jobs", one=True, json={
        "user_id": uid, "song_id": song["id"], "job_type": "mix", "status": "queued", "progress": 0,
        "params": {"task": "mix", "src_path": path, "base_path": base["audio_path"], "gain": gain, "offset": offset,
                   "rights_confirmed": True}})
    return {"job_id": job["id"], "song_id": song["id"]}


@app.post("/api/talking")
async def create_talking(photo: UploadFile = File(...), selfie: UploadFile = File(...), song_id: str = Form(...),
                         clip_start: float = Form(0.0), consent: str = Form(""), uid: str = Depends(user)):
    """Animate the user's OWN face to sing part of a song. Paid/admin only; the worker checks photo vs live selfie."""
    if consent.lower() not in ("on", "true", "1"):
        raise HTTPException(422, "Confirm this is your own face and that the video will be marked AI generated.")
    plan, _ = await current_plan(uid)
    if not LIMITS[plan]["covers"]:
        raise HTTPException(403, "Talking photos are available on the paid plans.")
    if not 0 <= clip_start <= 600:
        raise HTTPException(422, "Start time is out of range.")
    try:
        uuid.UUID(song_id)
    except ValueError:
        raise HTTPException(422, "Invalid song.")
    base = await rest("GET", "songs", one=True, params={"id": f"eq.{song_id}", "user_id": f"eq.{uid}"})
    if not base or base["status"] != "done" or not base.get("audio_path") or base.get("vocal_type") in ("Lyrics", "Video"):
        raise HTTPException(404, "Song not found or not finished.")
    if uid not in ADMINS:
        day = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        if await count("songs", params={"user_id": f"eq.{uid}", "vocal_type": "eq.Video", "created_at": f"gte.{day}"}) >= 5:
            raise HTTPException(429, "Daily limit reached: 5 videos per day.")
    paths = {}
    for key, f in (("photo", photo), ("selfie", selfie)):
        ext = Path(f.filename or "").suffix.lower()
        if ext not in (".jpg", ".jpeg", ".png", ".webp"):
            raise HTTPException(415, "Use a JPG, PNG or WEBP image.")
        data = await f.read()
        if not data or len(data) > 8 * 1024 * 1024:
            raise HTTPException(413, "Image is empty or larger than 8 MB.")
        paths[key] = f"{uid}/sources/{uuid.uuid4().hex}{ext}"
        r = await http.post(f"{SB}/storage/v1/object/songs/{paths[key]}", content=data,
                            headers=hdr({"Content-Type": "image/" + ext[1:].replace("jpg", "jpeg"), "x-upsert": "true"}))
        if r.status_code >= 300:
            raise HTTPException(502, f"Storage error: {r.text[:200]}")
    song = await rest("POST", "songs", one=True, json={
        "user_id": uid, "title": f"{base.get('title') or 'Untitled'} (talking photo)"[:80], "prompt": "Talking photo",
        "lyrics": "", "genre": base.get("genre"), "language": base.get("language"), "mood": "",
        "vocal_type": "Video", "status": "queued", "owner": "user"})
    job = await rest("POST", "generation_jobs", one=True, json={
        "user_id": uid, "song_id": song["id"], "job_type": "talk", "status": "queued", "progress": 0,
        "params": {"task": "talk", "src_path": paths["photo"], "selfie_path": paths["selfie"], "base_path": base["audio_path"],
                   "clip_start": clip_start, "own_face_confirmed": True}})
    return {"job_id": job["id"], "song_id": song["id"]}


@app.post("/api/cleanups")
async def create_cleanup(file: UploadFile = File(...), noise: str = Form("balanced"), trim_pauses: str = Form(""),
                         remove_fillers: str = Form(""), language: str = Form("auto"), loudness: float = Form(-16.0),
                         rights: str = Form(""), warmth: float = Form(0.0), clarity: float = Form(1.5), bright: float = Form(0.0),
                         deess: str = Form("medium"), compress: str = Form("medium"), reverb: str = Form("none"),
                         reverb_amount: float = Form(12.0), preview: str = Form(""), uid: str = Depends(user)):
    """Clean a spoken recording (podcast, interview). Paid/admin feature; runs on any worker, GPU not needed."""
    if rights.lower() not in ("on", "true", "1"):
        raise HTTPException(422, "Confirm the recording is yours or you have permission to use it.")
    plan, _ = await current_plan(uid)
    if not LIMITS[plan]["covers"]:
        raise HTTPException(403, "Voice cleanup is available on the paid plans.")
    if noise not in ("gentle", "balanced", "strong") or language not in ("auto", "en", "sw") or not -24 <= loudness <= -12:
        raise HTTPException(422, "A cleanup setting is out of range.")
    if not (-4 <= warmth <= 4 and -4 <= bright <= 4 and 0 <= clarity <= 4 and 0 <= reverb_amount <= 30
            and deess in ("off", "light", "medium", "strong") and compress in ("off", "light", "medium", "strong")
            and reverb in ("none", "room", "studio", "hall")):
        raise HTTPException(422, "A tone, de-esser, compression or reverb setting is out of range.")
    if uid not in ADMINS:
        day = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        if await count("songs", params={"user_id": f"eq.{uid}", "vocal_type": "eq.Cleanup", "created_at": f"gte.{day}"}) >= 10:
            raise HTTPException(429, "Daily limit reached: 10 cleanups per day.")
    allowed = {**SRC_TYPES, **VOICE_TYPES, ".aac": "audio/aac"}
    ext = Path(file.filename or "").suffix.lower()
    if ext not in allowed:
        raise HTTPException(415, "Use an MP3, M4A, WAV, OGG, FLAC, AAC or WEBM recording.")
    data = await file.read()
    if not data or len(data) > MAX_CLEANUP:
        raise HTTPException(413, "Recording is empty or larger than 50 MB. Export it as MP3 to make it smaller.")
    path = f"{uid}/sources/{uuid.uuid4().hex}{ext}"
    r = await http.post(f"{SB}/storage/v1/object/songs/{path}", content=data,
                        headers=hdr({"Content-Type": allowed[ext], "x-upsert": "true"}))
    if r.status_code >= 300:
        raise HTTPException(502, f"Storage error: {r.text[:200]}")
    song = await rest("POST", "songs", one=True, json={
        "user_id": uid, "title": (("Preview: " if preview.lower() in ("on", "true", "1") else "Cleaned: ") + (Path(file.filename or "recording").stem or "recording"))[:80],
        "prompt": "Voice cleanup", "lyrics": "", "genre": "Voice", "language": language, "mood": "",
        "vocal_type": "Cleanup", "status": "queued", "owner": "user"})
    job = await rest("POST", "generation_jobs", one=True, json={
        "user_id": uid, "song_id": song["id"], "job_type": "cleanup", "status": "queued", "progress": 0,
        "params": {"task": "cleanup", "src_path": path, "noise": noise, "language": language, "loudness": loudness,
                   "fx": {"warmth": warmth, "clarity": clarity, "bright": bright, "deess": deess, "compress": compress,
                          "reverb": reverb, "reverb_amount": reverb_amount},
                   "preview": preview.lower() in ("on", "true", "1"),
                   "trim_pauses": trim_pauses.lower() in ("on", "true", "1"),
                   "remove_fillers": remove_fillers.lower() in ("on", "true", "1"), "rights_confirmed": True}})
    return {"job_id": job["id"], "song_id": song["id"]}


class VideoReq(BaseModel):
    song_id: str
    lyrics: str = Field("", max_length=4000)
    lyrics_start: float = Field(8, ge=0, le=120)
    align: bool = True


@app.post("/api/videos")
async def create_video(req: VideoReq, uid: str = Depends(user)):
    """Queue a lyric + waveform video for one of the user's finished songs. Paid/admin feature; not counted as a song."""
    plan, _ = await current_plan(uid)
    if not LIMITS[plan]["covers"]:
        raise HTTPException(403, "Lyric videos are available on the paid plans.")
    try:
        uuid.UUID(req.song_id)
    except ValueError:
        raise HTTPException(422, "Invalid song.")
    base = await rest("GET", "songs", one=True, params={"id": f"eq.{req.song_id}", "user_id": f"eq.{uid}"})
    if not base or base["status"] != "done" or not base.get("audio_path") or base.get("vocal_type") in ("Lyrics", "Video"):
        raise HTTPException(404, "Song not found or not finished.")
    if uid not in ADMINS:
        day = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        if await count("songs", params={"user_id": f"eq.{uid}", "vocal_type": "eq.Video", "created_at": f"gte.{day}"}) >= 5:
            raise HTTPException(429, "Daily limit reached: 5 videos per day.")
    song = await rest("POST", "songs", one=True, json={
        "user_id": uid, "title": f"{base.get('title') or 'Untitled'} (video)"[:80], "prompt": "Lyric video",
        "lyrics": req.lyrics, "genre": base.get("genre"), "language": base.get("language"), "mood": "",
        "vocal_type": "Video", "status": "queued", "owner": "user"})
    job = await rest("POST", "generation_jobs", one=True, json={
        "user_id": uid, "song_id": song["id"], "job_type": "video", "status": "queued", "progress": 0,
        "params": {"task": "video", "base_path": base["audio_path"], "lyrics_start": req.lyrics_start, "align": req.align}})
    return {"job_id": job["id"], "song_id": song["id"]}


class LyricsReq(BaseModel):
    prompt: str = Field(min_length=3, max_length=300)
    genre: str = Field("Pop", max_length=40)
    mood: str = Field("Uplifting", max_length=40)
    language: str = Field("English", max_length=40)
    duration: int = Field(180, ge=30, le=300)


@app.post("/api/lyrics/generate")
async def lyrics_generate(req: LyricsReq, uid: str = Depends(user)):
    """Queue a lyrics-writing job. Lyric sheets do not count toward the song quota but are capped per day."""
    if uid not in ADMINS:
        day = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        if await count("songs", params={"user_id": f"eq.{uid}", "vocal_type": "eq.Lyrics", "created_at": f"gte.{day}"}) >= 10:
            raise HTTPException(429, "Daily limit reached: 10 lyric sheets per day.")
    song = await rest("POST", "songs", one=True, json={
        "user_id": uid, "title": ("Lyrics: " + req.prompt)[:80], "prompt": req.prompt, "lyrics": "", "genre": req.genre,
        "language": req.language, "mood": req.mood, "vocal_type": "Lyrics", "status": "queued", "owner": "user"})
    job = await rest("POST", "generation_jobs", one=True, json={
        "user_id": uid, "song_id": song["id"], "job_type": "lyrics", "status": "queued", "progress": 0,
        "params": {"task": "lyrics", "duration": req.duration}})
    return {"job_id": job["id"], "song_id": song["id"]}


# Features whose AI models are not connected. They answer honestly instead of faking output.
def _not_connected(msg):
    async def h():
        raise HTTPException(501, msg)
    return h

for path, msg in {
    "/api/artwork/generate": "Artwork generation is not connected: no image model is set up.",
}.items():
    app.add_api_route(path, _not_connected(msg), methods=["POST"])


# ---- Plans and Paystack payments ----
_geo = {}


@app.get("/api/geo")
async def geo(request: Request):
    c = request.headers.get("cf-ipcountry", "")
    if not c or c in ("XX", "T1"):
        ip = request.headers.get("x-forwarded-for", "").split(",")[0].strip() or (request.client.host if request.client else "")
        c = _geo.get(ip)
        if c is None and ip:
            try:
                r = await http.get(GEO_URL.format(ip=ip), timeout=4)
                t = r.text.strip()
                c = t.upper() if r.status_code == 200 and len(t) == 2 else ""
            except Exception:
                c = ""
            _geo[ip] = c
    return {"country": (c or "").upper()}


@app.get("/api/plan")
async def plan_info(uid: str = Depends(user)):
    plan, exp = await current_plan(uid)
    lim = LIMITS[plan]
    rows = await used(uid, lim)
    return {"plan": plan, "expires_at": exp, "used": len(rows), "limit": lim["songs"], "window_days": lim["window_days"],
            "max_seconds": lim["max_seconds"], "covers": lim["covers"], "rate": CFG["rate"],
            "retention_days": CFG["free_retention_days"] if plan == "free" else 0,
            "prices": {p: {"usd": PRICES_USD[p], "kes": kes(p)} for p in PRICES_USD}}


class Checkout(BaseModel):
    plan: str
    region: str = "INTL"


@app.post("/api/checkout")
async def checkout(c: Checkout, u: dict = Depends(user_full)):
    if c.plan not in PRICES_USD:
        raise HTTPException(422, "Unknown plan.")
    if not PAYSTACK_KEY:
        raise HTTPException(503, "Payments are not configured yet.")
    ref, amount = "mel_" + uuid.uuid4().hex, kes(c.plan)
    await rest("POST", "payments", json={"user_id": u["id"], "reference": ref, "plan": c.plan, "amount_kes": amount})
    r = await http.post("https://api.paystack.co/transaction/initialize", headers={"Authorization": f"Bearer {PAYSTACK_KEY}"}, json={
        "email": u["email"], "amount": amount * 100, "currency": "KES", "reference": ref, "callback_url": SITE_URL + "/",
        **({} if c.region == "KE" else {"channels": ["card"]}),  # Kenya: show every enabled channel
        "metadata": {"user_id": u["id"], "plan": c.plan}})
    d = r.json()
    if r.status_code >= 300 or not d.get("status"):
        raise HTTPException(502, "Payment provider error: " + str(d.get("message", ""))[:150])
    return {"url": d["data"]["authorization_url"], "reference": ref}


def ke_phone(raw):
    d = re.sub(r"[\s\-()]", "", raw)
    m = re.fullmatch(r"(?:\+?254|0)([17]\d{8})", d)
    if not m:
        raise HTTPException(422, "Enter a valid Kenyan phone number, like 0712345678.")
    return "+254" + m.group(1)


class MpesaReq(BaseModel):
    plan: str
    phone: str


@app.post("/api/checkout/mpesa")
async def checkout_mpesa(c: MpesaReq, u: dict = Depends(user_full)):
    """M-Pesa STK push straight from our site: no redirect. The customer approves on their phone."""
    if c.plan not in PRICES_USD:
        raise HTTPException(422, "Unknown plan.")
    if not PAYSTACK_KEY:
        raise HTTPException(503, "Payments are not configured yet.")
    phone = ke_phone(c.phone)
    ref, amount = "mel_" + uuid.uuid4().hex, kes(c.plan)
    await rest("POST", "payments", json={"user_id": u["id"], "reference": ref, "plan": c.plan, "amount_kes": amount})
    r = await http.post("https://api.paystack.co/charge", headers={"Authorization": f"Bearer {PAYSTACK_KEY}"}, json={
        "email": u["email"], "amount": amount * 100, "currency": "KES", "reference": ref,
        "mobile_money": {"phone": phone, "provider": "mpesa"}, "metadata": {"user_id": u["id"], "plan": c.plan}})
    d = r.json()
    if r.status_code >= 300 or not d.get("status"):
        raise HTTPException(502, "M-Pesa request failed: " + str(d.get("message", ""))[:150])
    return {"reference": ref, "message": (d.get("data") or {}).get("display_text", "")}


async def settle(pay):
    """Confirm a payment with Paystack and extend the plan once. Safe to call repeatedly."""
    if pay["status"] == "paid":
        return pay
    r = await http.get(f"https://api.paystack.co/transaction/verify/{pay['reference']}",
                       headers={"Authorization": f"Bearer {PAYSTACK_KEY}"})
    d = r.json().get("data") or {}
    pay["gateway"] = d.get("status")
    if r.status_code != 200 or d.get("status") != "success" or d.get("currency") != "KES" \
            or int(d.get("amount", 0)) < pay["amount_kes"] * 100:
        return pay
    got = await rest("PATCH", "payments", one=True, params={"reference": f"eq.{pay['reference']}", "status": "eq.pending"},
                     json={"status": "paid", "paid_at": now()})
    if got:  # only the first settle extends the plan
        uid = pay["user_id"]
        sub = await rest("GET", "subscriptions", one=True, params={"user_id": f"eq.{uid}"})
        base = datetime.now(timezone.utc)
        if sub and datetime.fromisoformat(sub["expires_at"]) > base:
            base = datetime.fromisoformat(sub["expires_at"])
        row = {"user_id": uid, "plan": pay["plan"], "updated_at": now(),
               "expires_at": (base + timedelta(days=PERIOD_DAYS[pay["plan"]])).isoformat()}
        if sub:
            await rest("PATCH", "subscriptions", params={"user_id": f"eq.{uid}"}, json=row)
        else:
            await rest("POST", "subscriptions", json=row)
        pay["status"] = "paid"
    return pay


@app.get("/api/checkout/verify")
async def verify_payment(reference: str, uid: str = Depends(user)):
    pay = await rest("GET", "payments", one=True, params={"reference": f"eq.{reference}", "user_id": f"eq.{uid}"})
    if not pay:
        raise HTTPException(404, "Payment not found.")
    pay = await settle(pay)
    return {"status": pay["status"], "plan": pay["plan"], "gateway": pay.get("gateway")}


@app.post("/api/paystack/webhook")
async def paystack_webhook(request: Request, x_paystack_signature: str = Header("")):
    raw = await request.body()
    sig = hmac.new(PAYSTACK_KEY.encode(), raw, hashlib.sha512).hexdigest()
    if not PAYSTACK_KEY or not hmac.compare_digest(sig, x_paystack_signature):
        raise HTTPException(401, "Bad signature.")
    ev = json.loads(raw)
    ref = (ev.get("data") or {}).get("reference")
    if ev.get("event") == "charge.success" and ref:
        pay = await rest("GET", "payments", one=True, params={"reference": f"eq.{ref}"})
        if pay:
            await settle(pay)
    return {"ok": True}


# ---- Admin panel (every endpoint requires the caller's user id to be in ADMIN_USER_IDS) ----
async def admin(uid: str = Depends(user)):
    if uid not in ADMINS:
        raise HTTPException(403, "Admins only.")
    return uid


@app.get("/api/me")
async def me(uid: str = Depends(user)):
    return {"id": uid, "is_admin": uid in ADMINS}


async def count(table, col="id", params=None):
    r = await http.get(f"{SB}/rest/v1/{table}", params={"select": col, **(params or {})},
                       headers=hdr({"Prefer": "count=exact", "Range": "0-0"}))
    return int(r.headers.get("content-range", "*/0").split("/")[-1] or 0)


async def fetch_all(table, params):
    out, off = [], 0
    while True:
        page = await rest("GET", table, params={**params, "limit": 1000, "offset": off})
        out += page
        if len(page) < 1000:
            return out
        off += 1000


async def email_map(ids):
    ids = list({i for i in ids if i})
    if not ids:
        return {}
    rows = await rest("GET", "profiles", params={"id": "in.(" + ",".join(ids) + ")", "select": "id,email"})
    return {r["id"]: r["email"] for r in rows}


async def list_files(prefix=""):
    """Every object under a storage folder (recursive), with size and creation time."""
    out = []
    r = await http.post(f"{SB}/storage/v1/object/list/songs", headers=hdr(), json={"prefix": prefix, "limit": 1000, "offset": 0})
    for o in (r.json() if r.status_code == 200 else []):
        full = f"{prefix}/{o['name']}" if prefix else o["name"]
        if o.get("id") is None:
            out += await list_files(full)
        else:
            out.append({"path": full, "size": (o.get("metadata") or {}).get("size", 0), "created_at": o.get("created_at")})
    return out


async def delete_paths(paths):
    for i in range(0, len(paths), 100):
        await http.request("DELETE", f"{SB}/storage/v1/object/songs", headers=hdr(), json={"prefixes": paths[i:i + 100]})


async def purge_files(prefix):
    await delete_paths([f["path"] for f in await list_files(prefix)])


async def run_cleanup():
    """Delete uploaded source files older than 2 days, and (if enabled) expired free-plan songs."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=2)
    files = await list_files("")
    old = [f["path"] for f in files if "/sources/" in f["path"] and f.get("created_at")
           and datetime.fromisoformat(f["created_at"].replace("Z", "+00:00")) < cutoff]
    await delete_paths(old)
    expired, days = 0, CFG.get("free_retention_days", 0)
    if days > 0:
        lim = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        songs = await rest("GET", "songs", params={"owner": "eq.platform", "created_at": f"lt.{lim}", "select": "id,audio_path", "limit": 1000})
        await delete_paths([x["audio_path"] for x in songs if x.get("audio_path")])
        for i in range(0, len(songs), 50):
            await rest("DELETE", "songs", params={"id": "in.(" + ",".join(x["id"] for x in songs[i:i + 50]) + ")"})
        expired = len(songs)
    return {"sources": len(old), "songs": expired}


async def cleanup_loop():
    while True:
        await asyncio.sleep(6 * 3600)
        try:
            await run_cleanup()
        except Exception:
            pass


@app.get("/api/admin/storage")
async def admin_storage(_: str = Depends(admin)):
    files = await list_files("")
    kinds = {"songs": 0, "sources": 0, "voices": 0}
    for f in files:
        kinds["sources" if "/sources/" in f["path"] else "voices" if "/voices/" in f["path"] else "songs"] += f["size"]
    return {"files": len(files), "bytes": sum(kinds.values()), "by_kind": kinds, "limit_bytes": 10**9}


@app.post("/api/admin/cleanup")
async def admin_cleanup(_: str = Depends(admin)):
    return await run_cleanup()


@app.get("/api/admin/stats")
async def admin_stats(_: str = Depends(admin)):
    week = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
    paid = await fetch_all("payments", {"select": "amount_kes", "status": "eq.paid"})
    return {"users": await count("profiles"), "songs": await count("songs"),
            "songs_7d": await count("songs", params={"created_at": f"gte.{week}"}),
            "active_subs": await count("subscriptions", "user_id", {"expires_at": f"gt.{now()}"}),
            "revenue_kes": sum(p["amount_kes"] for p in paid),
            "queue": await count("generation_jobs", params={"status": "in.(queued,running)"})}


@app.get("/api/admin/users")
async def admin_users(q: str = "", _: str = Depends(admin)):
    params = {"select": "id,email,created_at", "order": "created_at.desc", "limit": 200}
    safe = re.sub(r"[^\w@.+\- ]", "", q)[:60]
    if safe:
        params["email"] = f"ilike.*{safe}*"
    users = await rest("GET", "profiles", params=params)
    subs = await rest("GET", "subscriptions", params={"user_id": "in.(" + ",".join(u["id"] for u in users) + ")"}) if users else []
    sm = {s["user_id"]: s for s in subs}
    return [{**u, "plan": sm.get(u["id"], {}).get("plan"), "expires_at": sm.get(u["id"], {}).get("expires_at"),
             "is_admin": u["id"] in ADMINS} for u in users]


class Grant(BaseModel):
    plan: str  # weekly | monthly | none
    days: int | None = Field(None, ge=1, le=3660)


@app.post("/api/admin/users/{user_id}/grant")
async def admin_grant(user_id: str, g: Grant, _: str = Depends(admin)):
    uuid.UUID(user_id)
    if g.plan == "none":
        await rest("DELETE", "subscriptions", params={"user_id": f"eq.{user_id}"})
        return {"ok": True}
    if g.plan not in PERIOD_DAYS:
        raise HTTPException(422, "Unknown plan.")
    sub = await rest("GET", "subscriptions", one=True, params={"user_id": f"eq.{user_id}"})
    base = datetime.now(timezone.utc)
    if sub and datetime.fromisoformat(sub["expires_at"]) > base:
        base = datetime.fromisoformat(sub["expires_at"])
    row = {"user_id": user_id, "plan": g.plan, "updated_at": now(),
           "expires_at": (base + timedelta(days=g.days or PERIOD_DAYS[g.plan])).isoformat()}
    if sub:
        await rest("PATCH", "subscriptions", params={"user_id": f"eq.{user_id}"}, json=row)
    else:
        await rest("POST", "subscriptions", json=row)
    return {"ok": True}


@app.delete("/api/admin/users/{user_id}")
async def admin_delete_user(user_id: str, me_id: str = Depends(admin)):
    uuid.UUID(user_id)
    if user_id in ADMINS:
        raise HTTPException(422, "Admin accounts cannot be deleted here.")
    await purge_files(user_id)  # songs, uploaded sources, voice recordings
    r = await http.delete(f"{SB}/auth/v1/admin/users/{user_id}", headers=hdr())
    if r.status_code >= 300:
        raise HTTPException(502, "Could not delete the user: " + r.text[:150])
    return {"deleted": True}


@app.get("/api/admin/songs")
async def admin_songs(_: str = Depends(admin)):
    songs = await rest("GET", "songs", params={"order": "created_at.desc", "limit": 100,
        "select": "id,user_id,title,genre,vocal_type,status,owner,error_message,created_at"})
    em = await email_map([s["user_id"] for s in songs])
    return [{**s, "email": em.get(s["user_id"])} for s in songs]


@app.get("/api/admin/songs/{song_id}/url")
async def admin_song_url(song_id: str, _: str = Depends(admin)):
    s = await rest("GET", "songs", one=True, params={"id": f"eq.{song_id}"})
    url = await sign(s.get("audio_path")) if s else None
    if not url:
        raise HTTPException(404, "No audio for this song.")
    return {"url": url}


@app.delete("/api/admin/songs/{song_id}")
async def admin_delete_song(song_id: str, _: str = Depends(admin)):
    s = await rest("GET", "songs", one=True, params={"id": f"eq.{song_id}"})
    if not s:
        raise HTTPException(404, "Song not found.")
    job = await rest("GET", "generation_jobs", one=True, params={"song_id": f"eq.{song_id}"})
    for path in (s.get("audio_path"), ((job or {}).get("params") or {}).get("src_path")):
        if path:
            await http.delete(f"{SB}/storage/v1/object/songs/{path}", headers=hdr())
    await rest("DELETE", "songs", params={"id": f"eq.{song_id}"})
    return {"deleted": True}


@app.get("/api/admin/jobs")
async def admin_jobs(_: str = Depends(admin)):
    jobs = await rest("GET", "generation_jobs", params={"order": "created_at.desc", "limit": 100,
        "select": "id,user_id,song_id,job_type,status,progress,error_message,model_name,created_at"})
    em = await email_map([j["user_id"] for j in jobs])
    return [{**j, "email": em.get(j["user_id"])} for j in jobs]


@app.post("/api/admin/jobs/{job_id}/{action}")
async def admin_job_action(job_id: str, action: str, _: str = Depends(admin)):
    if action not in ("retry", "cancel"):
        raise HTTPException(404, "Unknown action.")
    retry = action == "retry"
    job = await rest("PATCH", "generation_jobs", one=True, params={"id": f"eq.{job_id}"}, json={
        "status": "queued" if retry else "failed", "progress": 0, "updated_at": now(),
        "error_message": None if retry else "Cancelled by an admin"})
    if not job:
        raise HTTPException(404, "Job not found.")
    await rest("PATCH", "songs", params={"id": f"eq.{job['song_id']}"},
               json={"status": "queued" if retry else "failed", "error_message": None if retry else "Cancelled by an admin"})
    return {"ok": True}


@app.get("/api/admin/payments")
async def admin_payments(_: str = Depends(admin)):
    rows = await rest("GET", "payments", params={"order": "created_at.desc", "limit": 100})
    em = await email_map([p["user_id"] for p in rows])
    return [{**p, "email": em.get(p["user_id"])} for p in rows]


def apply_settings(v):
    if "rate" in v:
        CFG["rate"] = float(v["rate"])
    if "free_retention_days" in v:
        CFG["free_retention_days"] = int(v["free_retention_days"])
    for p, usd in (v.get("prices") or {}).items():
        if p in PRICES_USD:
            PRICES_USD[p] = float(usd)
    for p, lim in (v.get("limits") or {}).items():
        if p in LIMITS and p != "admin":
            LIMITS[p].update({k: lim[k] for k in ("songs", "window_days", "max_seconds", "covers") if k in lim})


def current_settings():
    return {"rate": CFG["rate"], "free_retention_days": CFG["free_retention_days"], "prices": dict(PRICES_USD), "limits": {p: dict(LIMITS[p]) for p in ("free", "weekly", "monthly")}}


@app.get("/api/admin/settings")
async def admin_get_settings(_: str = Depends(admin)):
    return current_settings()


class SettingsReq(BaseModel):
    rate: float = Field(ge=50, le=500)
    free_retention_days: int = Field(0, ge=0, le=3650)
    prices: dict[str, float]
    limits: dict[str, dict]


@app.put("/api/admin/settings")
async def admin_save_settings(s: SettingsReq, _: str = Depends(admin)):
    for p, usd in s.prices.items():
        if p not in PRICES_USD or not 0.5 <= usd <= 1000:
            raise HTTPException(422, "Prices must be between 0.5 and 1000 USD.")
    for p, lim in s.limits.items():
        if p not in ("free", "weekly", "monthly"):
            raise HTTPException(422, "Unknown plan.")
        if not (0 <= int(lim.get("songs", 0)) <= 100000 and 1 <= int(lim.get("window_days", 1)) <= 365
                and 10 <= int(lim.get("max_seconds", 60)) <= 600):
            raise HTTPException(422, "A limit is out of range.")
        lim["covers"] = bool(lim.get("covers"))
    value = {"rate": s.rate, "free_retention_days": s.free_retention_days, "prices": s.prices, "limits": s.limits}
    if await rest("GET", "app_settings", one=True, params={"key": "eq.config"}):
        await rest("PATCH", "app_settings", params={"key": "eq.config"}, json={"value": value, "updated_at": now()})
    else:
        await rest("POST", "app_settings", json={"key": "config", "value": value})
    apply_settings(value)
    return current_settings()


@app.on_event("startup")
async def start_cleanup():
    asyncio.create_task(cleanup_loop())


@app.on_event("startup")
async def load_settings():
    try:
        row = await rest("GET", "app_settings", one=True, params={"key": "eq.config"})
        apply_settings((row or {}).get("value") or {})
    except Exception:
        pass  # table not created yet: defaults stay


_status = {"t": 0.0, "queue": 0}


@app.get("/api/status")
async def status():
    """Public: is any GPU worker connected, and how many requests are waiting."""
    if time.time() - _status["t"] > 10:
        try:
            _status["queue"] = await count("generation_jobs", params={"status": "eq.queued"})
        except Exception:
            _status["queue"] = 0
        _status["t"] = time.time()
    online = any(time.time() - t < WORKER_ONLINE_SECONDS for t in WORKERS.values())
    return {"worker_online": online, "queue": _status["queue"]}


@app.get("/api/admin/workers")
async def admin_workers(_: str = Depends(admin)):
    t = time.time()
    return [{"name": n, "seconds_ago": int(t - seen), "online": t - seen < WORKER_ONLINE_SECONDS} for n, seen in sorted(WORKERS.items())]


# ---- Worker endpoints (called by the Colab/Kaggle GPU worker with X-Worker-Token) ----
@app.post("/worker/claim", dependencies=[Depends(worker)])
async def claim(types: str = ""):
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=STALE_SECONDS)).isoformat()
    await rest("PATCH", "generation_jobs", params={"status": "eq.running", "updated_at": f"lt.{cutoff}"},
               json={"status": "queued", "progress": 0})
    qp = {"status": "eq.queued", "order": "created_at.asc", "limit": 1}
    wanted = re.sub(r"[^a-z,]", "", types.lower())  # a CPU-only worker asks only for jobs it can do
    if wanted:
        qp["job_type"] = f"in.({wanted})"
    job = await rest("GET", "generation_jobs", one=True, params=qp)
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
            "voice_url": await sign(vp) if vp else None,
            "selfie_url": await sign((got.get("params") or {}).get("selfie_path")) if (got.get("params") or {}).get("selfie_path") else None,
            "base_url": await sign((got.get("params") or {}).get("base_path")) if (got.get("params") or {}).get("base_path") else None}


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
    for key in ("src_path", "selfie_path"):  # uploads are no longer needed once the result exists: save storage
        up = (job.get("params") or {}).get(key)
        if up:
            await http.delete(f"{SB}/storage/v1/object/songs/{up}", headers=hdr())
    await rest("PATCH", "generation_jobs", params={"id": f"eq.{job_id}"},
               json={"status": "done", "progress": 100, "model_name": model_name, "updated_at": now()})
    return {"ok": True}


class LyricsDone(BaseModel):
    job_id: str
    lyrics: str = Field(max_length=6000)


@app.post("/worker/lyrics", dependencies=[Depends(worker)])
async def worker_lyrics(p: LyricsDone):
    job = await rest("PATCH", "generation_jobs", one=True, params={"id": f"eq.{p.job_id}"},
                     json={"status": "done", "progress": 100, "model_name": "lyrics-writer", "updated_at": now()})
    if job:
        await rest("PATCH", "songs", params={"id": f"eq.{job['song_id']}"}, json={"status": "done", "lyrics": p.lyrics})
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


SUPA_JS = FRONT / "js" / "supabase.min.js"
SUPA_URLS = ["https://cdn.jsdelivr.net/npm/@supabase/supabase-js@2.45.4/dist/umd/supabase.min.js",
             "https://unpkg.com/@supabase/supabase-js@2.45.4/dist/umd/supabase.min.js"]


@app.on_event("startup")
async def fetch_login_library():
    """Serve the sign-in library from our own domain, so a blocked CDN in someone's browser cannot break login."""
    if SUPA_JS.exists() and SUPA_JS.stat().st_size > 10000:
        return
    for url in SUPA_URLS:
        try:
            r = await http.get(url, timeout=30, follow_redirects=True)
            if r.status_code == 200 and len(r.content) > 10000:
                SUPA_JS.write_bytes(r.content)
                return
        except Exception:
            continue


if FRONT.exists():
    app.mount("/", StaticFiles(directory=FRONT, html=True), name="frontend")
