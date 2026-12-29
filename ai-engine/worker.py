"""Melody AI GPU worker. Runs in Google Colab or Kaggle and polls the API for jobs.
Env: MELODY_API (your Render URL), WORKER_TOKEN. Optional: MELODY_ENGINE=acestep|musicgen, ACESTEP_ROOT."""
import glob, io, os, shutil, subprocess, sys, tempfile, threading, time, traceback
import requests

os.environ.setdefault("PYTORCH_CUDA_ALLOC_CONF", "expandable_segments:True")
API = os.environ["MELODY_API"].rstrip("/")
HEAD = {"X-Worker-Token": os.environ["WORKER_TOKEN"], "X-Worker-Name": os.environ.get("WORKER_NAME", "worker")}
ENGINE = os.environ.get("MELODY_ENGINE", "acestep")
ACE_ROOT = os.environ.get("ACESTEP_ROOT", "/content/ACE-Step-1.5")
LANG = {"English": "en", "Swahili": "sw", "English and Swahili": "unknown"}  # sw quality is untested
MIME = {".wav": "audio/wav", ".mp3": "audio/mpeg", ".flac": "audio/flac", ".mp4": "video/mp4"}


VC_ROOT = os.environ.get("MELODY_VC_ROOT", "/tmp/melody-vc")  # /tmp has more room than /kaggle/working
UV = shutil.which("uv") or "uv"
VC = {}  # filled by setup_voice()


def force_fp32(obj, depth=0, seen=None):
    """Cast every module and float tensor reachable from the handler to float32 (T4 GPUs overflow in float16)."""
    import torch
    seen = seen if seen is not None else set()
    if id(obj) in seen or depth > 3:
        return
    seen.add(id(obj))
    attrs = getattr(obj, "__dict__", None)
    if attrs is None:
        return
    for k, v in list(attrs.items()):
        if isinstance(v, torch.nn.Module):
            v.to(torch.float32)
        elif isinstance(v, torch.Tensor) and v.is_floating_point():
            setattr(obj, k, v.to(torch.float32))
        elif hasattr(v, "__dict__") and not isinstance(v, type):
            force_fp32(v, depth + 1, seen)


def sh(cmd, **kw):
    print("$", " ".join(str(c) for c in cmd)[:180], flush=True)
    subprocess.run(cmd, check=True, **kw)


def first(pattern):
    found = sorted(glob.glob(pattern, recursive=True))
    if not found:
        raise RuntimeError("Expected output file not found: " + os.path.basename(pattern))
    return found[0]


def setup_voice():
    """Seed-VC (zero-shot singing voice conversion, GPL-3.0) and Demucs (MIT) in their own Python 3.10 env."""
    os.makedirs(VC_ROOT, exist_ok=True)
    sv, venv = os.path.join(VC_ROOT, "seed-vc"), os.path.join(VC_ROOT, "venv")
    py = os.path.join(venv, "bin", "python")
    if not os.path.isdir(sv):
        sh(["git", "clone", "--depth", "1", "https://github.com/Plachtaa/seed-vc.git", sv])
    ready = os.path.join(venv, ".ready")  # marker so a half-finished install is retried, not skipped
    if not os.path.exists(ready):
        if not os.path.exists(py):
            sh([UV, "venv", venv, "--python", "3.10"])
        sh([UV, "pip", "install", "--python", py, "pip"])  # uv cannot parse the --pre line in Seed-VC's requirements
        sh([py, "-m", "pip", "install", "-q", "-r", os.path.join(sv, "requirements.txt")])
        sh([py, "-m", "pip", "install", "-q", "--no-deps", "demucs"])
        sh([py, "-m", "pip", "install", "-q", "dora-search", "einops", "julius", "lameenc", "openunmix", "pyyaml", "tqdm", "sphn"])
        open(ready, "w").close()
    # Lead-vocal extraction (UVR karaoke model via audio-separator) in its own env so it cannot break Seed-VC
    sep_env = os.path.join(VC_ROOT, "venv-sep")
    sep_py, sep_ready = os.path.join(sep_env, "bin", "python"), os.path.join(sep_env, ".ready")
    sep_bin = os.path.join(sep_env, "bin", "audio-separator")
    try:
        if not os.path.exists(sep_ready):
            if not os.path.exists(sep_py):
                sh([UV, "venv", sep_env, "--python", "3.10"])
            sh([UV, "pip", "install", "--python", sep_py, "audio-separator[cpu]"])
            open(sep_ready, "w").close()
    except Exception:
        traceback.print_exc()
        print("Lead-vocal separation unavailable: 'Lead voice only' jobs will fail with a clear message.")
        sep_bin = None
    # Whisper (faster-whisper, CPU) to hear when each lyric line is sung, for lyric videos
    w_env = os.path.join(VC_ROOT, "venv-whisper")
    w_py, w_ready = os.path.join(w_env, "bin", "python"), os.path.join(w_env, ".ready")
    try:
        if not os.path.exists(w_ready):
            if not os.path.exists(w_py):
                sh([UV, "venv", w_env, "--python", "3.10"])
            sh([UV, "pip", "install", "--python", w_py, "faster-whisper"])
            sh([w_py, "-c", "from faster_whisper import WhisperModel; WhisperModel('small', device='cpu', compute_type='int8')"])
            open(w_ready, "w").close()
    except Exception:
        traceback.print_exc()
        print("Lyric alignment unavailable: lyric videos will use estimated timing.")
        w_py = None
    VC.update(sv=sv, py=py, sep=sep_bin, whisper=w_py)


def download(url, path):
    r = requests.get(url, timeout=180)
    r.raise_for_status()
    with open(path, "wb") as f:
        f.write(r.content)
    return path


CLEAN = {}  # filled by setup_cleanup()
CPU_MODE = os.environ.get("MELODY_MODE") == "cpu"  # no GPU model: only tasks that need no GPU
JOB_TYPES = os.environ.get("MELODY_JOB_TYPES") or ("cleanup,mix,video" if CPU_MODE else "")


def setup_cleanup():
    """DeepFilterNet (noise removal) and faster-whisper (filler words), each in its own Python 3.10 env under /tmp. CPU only."""
    root = os.path.join(VC_ROOT, "clean")
    os.makedirs(root, exist_ok=True)
    env = os.path.join(root, "venv-dfn")
    dpy, ready = os.path.join(env, "bin", "python"), os.path.join(env, ".ready")
    if not os.path.exists(ready):
        if not os.path.exists(dpy):
            sh([UV, "venv", env, "--python", "3.10"])
        sh([UV, "pip", "install", "--python", dpy, "pip"])
        # DeepFilterNet needs the older torchaudio API, so pin torch 2.0 (CPU build)
        sh([dpy, "-m", "pip", "install", "-q", "torch==2.0.1", "torchaudio==2.0.2", "numpy<2", "--index-url", "https://download.pytorch.org/whl/cpu",
            "--extra-index-url", "https://pypi.org/simple"])
        sh([dpy, "-m", "pip", "install", "-q", "deepfilternet"])
        open(ready, "w").close()
    wenv = os.path.join(VC_ROOT, "venv-whisper")  # shared with setup_voice()
    wpy, wready = os.path.join(wenv, "bin", "python"), os.path.join(wenv, ".ready")
    try:
        if not os.path.exists(wready):
            if not os.path.exists(wpy):
                sh([UV, "venv", wenv, "--python", "3.10"])
            sh([UV, "pip", "install", "--python", wpy, "faster-whisper"])
            sh([wpy, "-c", "from faster_whisper import WhisperModel; WhisperModel('small', device='cpu', compute_type='int8')"])
            open(wready, "w").close()
    except Exception:
        traceback.print_exc()
        print("Speech recognition unavailable: filler-word removal and lyric timing will not work.")
        wpy = None
    CLEAN.update(dfn=dpy, whisper=wpy)
    VC.setdefault("whisper", wpy)  # lets a CPU worker time lyric videos too


TALK = {}  # filled by setup_talk()
FACE_MIN = float(os.environ.get("FACE_MATCH_MIN", "0.40"))  # cosine similarity needed between photo and live selfie


def setup_talk():
    """SadTalker (Apache-2.0 per its readme) + insightface face check, each in its own Python 3.10 env under /tmp."""
    root = os.path.join(VC_ROOT, "talk")
    os.makedirs(root, exist_ok=True)
    sad, venv, face = os.path.join(root, "SadTalker"), os.path.join(root, "venv"), os.path.join(root, "venv-face")
    py, fpy, ready = os.path.join(venv, "bin", "python"), os.path.join(face, "bin", "python"), os.path.join(root, ".ready")
    if not os.path.exists(ready):
        if not os.path.isdir(sad):
            sh(["git", "clone", "--depth", "1", "https://github.com/OpenTalker/SadTalker.git", sad])
        if not os.path.exists(py):
            sh([UV, "venv", venv, "--python", "3.10"])
        sh([UV, "pip", "install", "--python", py, "pip"])
        sh([py, "-m", "pip", "install", "-q", "torch==2.1.2", "torchvision==0.16.2", "torchaudio==2.1.2",
            "--index-url", "https://download.pytorch.org/whl/cu118"])
        sh([py, "-m", "pip", "install", "-q", "-r", os.path.join(sad, "requirements.txt")])
        sh(["bash", "scripts/download_models.sh"], cwd=sad)  # checkpoints and GFPGAN weights, several GB
        if not os.path.exists(fpy):
            sh([UV, "venv", face, "--python", "3.10"])
        sh([UV, "pip", "install", "--python", fpy, "insightface", "onnxruntime", "opencv-python-headless", "numpy<2"])
        open(ready, "w").close()
    TALK.update(sad=sad, py=py, fpy=fpy)


def call(path, **kw):
    r = requests.post(API + path, headers=HEAD, timeout=300, **kw)
    r.raise_for_status()
    return r.json()


_lw = {}


def write_lyrics(song, params):
    """Open-source lyrics writer (Qwen2.5 Instruct). Uses the second GPU when there is one, so it never competes with ACE-Step."""
    import torch
    from transformers import AutoModelForCausalLM, AutoTokenizer

    def load(dtype):
        two = torch.cuda.device_count() > 1
        name = os.environ.get("LYRICS_MODEL") or ("Qwen/Qwen2.5-3B-Instruct" if two else "Qwen/Qwen2.5-1.5B-Instruct")
        _lw["dev"] = "cuda:1" if two else "cuda:0"
        _lw["tok"] = AutoTokenizer.from_pretrained(name)
        _lw["model"] = AutoModelForCausalLM.from_pretrained(name, torch_dtype=dtype).to(_lw["dev"])
        _lw["dtype"] = dtype

    if "model" not in _lw:
        load(torch.float16)
    lang = song.get("language") or "English"
    lines = max(8, min(60, int(params.get("duration") or 180) // 5))
    msg = [{"role": "system", "content": "You are a professional songwriter. Reply with the lyrics only: no title and no explanations."},
           {"role": "user", "content": f"Write original {lang} song lyrics, {song.get('mood') or 'uplifting'} mood, "
            f"{song.get('genre') or 'pop'} style, about: {(song.get('prompt') or 'life').strip()}. About {lines} lines in total. "
            "Label sections with [verse], [chorus] and [bridge] on their own lines. Keep lines short and easy to sing. "
            "Do not copy any existing song."}]

    def run():
        enc = _lw["tok"].apply_chat_template(msg, add_generation_prompt=True, return_tensors="pt", return_dict=True)
        ids = enc["input_ids"].to(_lw["dev"])
        out = _lw["model"].generate(ids, max_new_tokens=min(900, lines * 22), do_sample=True, temperature=0.8, top_p=0.9)
        return _lw["tok"].decode(out[0][ids.shape[1]:], skip_special_tokens=True).strip()

    try:
        text = run()
    except RuntimeError:  # float16 can overflow on T4: retry once in float32
        if _lw.get("dtype") == torch.float32:
            raise
        _lw.clear()
        load(torch.float32)
        text = run()
    text = text.replace("```", "").strip()
    if "[" not in text:
        text = "[verse]\n" + text
    return text[:3900]


class AceStepEngine:
    """Songs with sung vocals, up to 10 minutes. ACE-Step 1.5 (MIT licence), turbo model + 0.6B planner LM."""
    name = "ace-step-1.5-turbo"

    def __init__(self):
        from huggingface_hub import snapshot_download
        sys.path.insert(0, ACE_ROOT)
        ckpt = os.path.join(ACE_ROOT, "checkpoints")
        if not os.path.isdir(os.path.join(ckpt, "acestep-v15-turbo")):
            snapshot_download("ACE-Step/Ace-Step1.5", local_dir=ckpt)
        from acestep.handler import AceStepHandler
        from acestep.llm_inference import LLMHandler
        self.dit, self.llm = AceStepHandler(), LLMHandler()
        # T4/P100 GPUs have no bfloat16 and float16 overflows to NaN in the DiT, so default to float32.
        import torch as _t
        if not (_t.cuda.is_available() and _t.cuda.get_device_capability()[0] >= 8):  # Ampere or newer handles bfloat16 natively
            os.environ.setdefault("ACESTEP_DTYPE", "float32")
        try:  # offload keeps idle parts on the CPU so a 15 GB T4 can hold the float32 model
            self.dit.initialize_service(project_root=ACE_ROOT, config_path="acestep-v15-turbo", device="cuda",
                                        offload_to_cpu=True)
        except TypeError:
            print("offload_to_cpu not accepted, initialising without it")
            self.dit.initialize_service(project_root=ACE_ROOT, config_path="acestep-v15-turbo", device="cuda")
        import torch
        want = os.environ.get("ACESTEP_DTYPE", "default")
        print("DiT dtype after init:", getattr(self.dit, "dtype", None), "| wanted:", want)
        if want == "float32" and getattr(self.dit, "dtype", None) != torch.float32:
            for n in ("model", "vae", "text_encoder"):  # the env var was not honoured: cast by hand
                m = getattr(self.dit, n, None)
                if m is not None and hasattr(m, "to"):
                    m.to(torch.float32)
            self.dit.dtype = torch.float32
            print("Forced float32")
        if want == "float32":
            force_fp32(self.dit)
        torch.cuda.empty_cache()
        lm_dir = os.path.join(ckpt, "acestep-5Hz-lm-0.6B")
        if not os.path.isdir(lm_dir):
            try:
                snapshot_download("ACE-Step/acestep-5Hz-lm-0.6B", local_dir=lm_dir)
            except Exception as e:
                print("LM download failed:", e)
        self.lm_ok = False
        use_lm = os.environ.get("MELODY_LM", "0") == "1"  # off by default: saves VRAM, lyrics must be supplied
        try:
            if not use_lm:
                raise RuntimeError("lyrics language model disabled (set MELODY_LM=1 to enable)")
            res = self.llm.initialize(checkpoint_dir=ckpt, lm_model_path="acestep-5Hz-lm-0.6B", backend="pt", device="cuda")
            print("LM init result:", res)
            self.lm_ok = bool(res[1]) if isinstance(res, tuple) and len(res) > 1 else bool(res)
            flag = getattr(self.llm, "llm_initialized", None)  # the handler's own state wins if it exists
            if flag is not None:
                self.lm_ok = bool(flag)
        except Exception as e:
            print("Language model not loaded:", e)
        print("Language model ready:", self.lm_ok)

    def _run(self, gp, out):
        from acestep.inference import GenerationConfig, generate_music
        err = None
        for fmt in ("mp3", "flac"):  # mp3 keeps files small; flac is the fallback if mp3 encoding fails
            res = generate_music(self.dit, self.llm, gp, GenerationConfig(batch_size=1, audio_format=fmt), save_dir=out)
            if res.success and res.audios:
                path = res.audios[0]["path"]
                with open(path, "rb") as f:
                    return f.read(), os.path.splitext(path)[1].lower()
            err = res.error
        raise RuntimeError("ACE-Step failed: " + str(err))

    def _cover(self, song, params, src_url):
        """Re-perform an uploaded song in a new style (ACE-Step cover task). No voice cloning."""
        from acestep.inference import GenerationParams
        if not src_url:
            raise RuntimeError("Cover job has no source audio.")
        out = tempfile.mkdtemp()
        src = os.path.join(out, "source" + (os.path.splitext(params.get("src_path", ""))[1] or ".mp3"))
        r = requests.get(src_url, timeout=180)
        r.raise_for_status()
        with open(src, "wb") as f:
            f.write(r.content)
        gp = GenerationParams(task_type="cover", src_audio=src, caption=(song.get("prompt") or "")[:500],
                              lyrics=(song.get("lyrics") or "")[:4000], audio_cover_strength=float(params.get("strength", 0.7)),
                              inference_steps=8, shift=3.0, thinking=False)
        return self._run(gp, out)

    def _voice_cover(self, params, src_url, voice_url):
        """Separate vocals (Demucs), convert them to the user's own voice (Seed-VC), mix over the instrumental."""
        if not VC:
            raise RuntimeError("Voice conversion is not set up on this worker (check the worker log).")
        if not src_url or not voice_url:
            raise RuntimeError("Voice cover job is missing its audio files.")
        prog = getattr(self, "progress", lambda n: None)
        work = tempfile.mkdtemp()

        def fetch(url, name):
            r = requests.get(url, timeout=180)
            r.raise_for_status()
            p = os.path.join(work, name)
            with open(p, "wb") as f:
                f.write(r.content)
            return p

        src = fetch(src_url, "source" + (os.path.splitext(params.get("src_path", ""))[1] or ".mp3"))
        raw = fetch(voice_url, "voice_raw" + (os.path.splitext(params.get("voice_path", ""))[1] or ".webm"))
        voice = os.path.join(work, "voice.wav")
        sh(["ffmpeg", "-y", "-loglevel", "error", "-i", raw, "-t", "30", "-ar", "44100", "-ac", "1", voice])
        prog(15)
        sh([VC["py"], "-m", "demucs", "--two-stems", "vocals", "--mp3", "-o", os.path.join(work, "sep"), src])
        vocals_mp3 = first(os.path.join(work, "sep", "**", "vocals.mp3"))
        stem_mp3 = first(os.path.join(work, "sep", "**", "no_vocals.mp3"))
        vocals = os.path.join(work, "vocals.wav")
        sh(["ffmpeg", "-y", "-loglevel", "error", "-i", vocals_mp3, "-ar", "44100", vocals])
        if params.get("lead_only"):  # drop backing vocals: karaoke model keeps the lead voice
            if not VC.get("sep"):
                raise RuntimeError("Lead-vocal separation is not set up on this worker (check the worker log).")
            lead_dir = os.path.join(work, "lead")
            sh([VC["sep"], vocals, "--model_filename", "UVR_MDXNET_KARA_2.onnx", "--output_format", "WAV",
                "--output_dir", lead_dir, "--single_stem", "Vocals"])
            vocals = first(os.path.join(lead_dir, "*(Vocals)*.wav"))
        prog(35)
        conv = os.path.join(work, "conv")
        sh([VC["py"], "inference.py", "--source", vocals, "--target", voice, "--output", conv,
            "--diffusion-steps", "30", "--length-adjust", "1.0", "--inference-cfg-rate", "0.7",
            "--f0-condition", "True", "--auto-f0-adjust", "False", "--semi-tone-shift", "0", "--fp16", "True"],
           cwd=VC["sv"])
        prog(80)
        out = os.path.join(work, "cover.mp3")
        conv_wav = first(os.path.join(conv, "*.wav"))
        if params.get("vocals_only"):  # converted voice alone, no instrumental
            sh(["ffmpeg", "-y", "-loglevel", "error", "-i", conv_wav, "-c:a", "libmp3lame", "-q:a", "2", out])
        else:
            sh(["ffmpeg", "-y", "-loglevel", "error", "-i", conv_wav, "-i", stem_mp3,
                "-filter_complex", "amix=inputs=2:duration=longest:normalize=0", "-c:a", "libmp3lame", "-q:a", "2", out])
        with open(out, "rb") as f:
            return f.read(), ".mp3"

    def _talk(self, song, params, src_url, selfie_url, base_url):
        """Own-face talking photo: check the photo matches a live selfie, animate with SadTalker, mark as AI generated."""
        import json as _json
        if not TALK:
            raise RuntimeError("Talking photo is not set up on this worker (start it with MELODY_TALK=1 and check the log).")
        if not (src_url and selfie_url and base_url):
            raise RuntimeError("Talking photo job is missing its files.")
        prog = getattr(self, "progress", lambda n: None)
        work = tempfile.mkdtemp()
        photo = download(src_url, os.path.join(work, "photo" + (os.path.splitext(params.get("src_path", ""))[1] or ".jpg")))
        selfie = download(selfie_url, os.path.join(work, "selfie" + (os.path.splitext(params.get("selfie_path", ""))[1] or ".jpg")))
        song_audio = download(base_url, os.path.join(work, "song" + (os.path.splitext(params.get("base_path", ""))[1] or ".mp3")))
        # 1. safety: exactly one face, same person as the live selfie, not a child
        res = subprocess.run([TALK["fpy"], os.path.join(os.path.dirname(os.path.abspath(__file__)), "face_match.py"), photo, selfie],
                             capture_output=True, text=True)
        try:
            check = _json.loads(res.stdout.strip().splitlines()[-1])
        except Exception:
            raise RuntimeError("The face check failed to run: " + (res.stderr or res.stdout)[-200:])
        if "error" in check:
            raise RuntimeError(check["error"])
        if check["similarity"] < FACE_MIN:
            raise RuntimeError("The photo does not match the live selfie. Only your own face can be used.")
        if check["age"] < 18:
            raise RuntimeError("Photos of people who look under 18 are not allowed.")
        prog(20)
        # 2. up to 30 seconds of the song, from the chosen start
        wav = os.path.join(work, "audio.wav")
        sh(["ffmpeg", "-y", "-loglevel", "error", "-ss", str(float(params.get("clip_start", 0))), "-t", "30", "-i", song_audio,
            "-ac", "1", "-ar", "16000", wav])
        # 3. animate
        out_dir = os.path.join(work, "out")
        sh([TALK["py"], "inference.py", "--driven_audio", wav, "--source_image", photo, "--result_dir", out_dir,
            "--enhancer", "gfpgan", "--batch_size", "2"], cwd=TALK["sad"])
        prog(85)
        raw = first(os.path.join(out_dir, "**", "*.mp4"))
        final = os.path.join(work, "talking.mp4")
        sh(["ffmpeg", "-y", "-loglevel", "error", "-i", raw, "-vf",
            "drawtext=text='AI generated':fontcolor=white:fontsize=h/28:x=w-tw-16:y=16:box=1:boxcolor=black@0.45:boxborderw=8",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", final])
        with open(final, "rb") as f:
            return f.read(), ".mp4"

    def _cleanup(self, song, params, src_url):
        """Spoken-voice cleanup: noise removal, optional filler and pause trimming, EQ, compression, loudness. CPU only."""
        from lyric_video import probe_duration
        from voice_cleanup import apply_cuts, filler_cuts, find_pauses, master, merge_cuts, read_wav, write_wav
        import json as _json
        if not CLEAN.get("dfn"):
            raise RuntimeError("Voice cleanup is not set up on this worker (check the worker log).")
        if not src_url:
            raise RuntimeError("Cleanup job has no recording.")
        prog = getattr(self, "progress", lambda n: None)
        work = tempfile.mkdtemp()
        src = download(src_url, os.path.join(work, "in" + (os.path.splitext(params.get("src_path", ""))[1] or ".mp3")))
        if probe_duration(src) > 31 * 60:
            raise RuntimeError("Recordings must be 30 minutes or shorter.")
        wav = os.path.join(work, "mono48.wav")
        sh(["ffmpeg", "-y", "-loglevel", "error", "-i", src, "-vn", "-ac", "1", "-ar", "48000", "-c:a", "pcm_s16le",
            *(["-t", "30"] if params.get("preview") else []), wav])  # preview: only the first 30 seconds
        prog(10)
        flags = {"gentle": ["-a", "12"], "balanced": ["-a", "25"], "strong": ["--pf"]}.get(params.get("noise"), ["-a", "25"])
        den = os.path.join(work, "den")
        sh([os.path.join(os.path.dirname(CLEAN["dfn"]), "deepFilter"), wav, "-o", den, *flags])
        clean = first(os.path.join(den, "*.wav"))
        prog(45)
        x, rate = read_wav(clean)
        cuts = []
        if params.get("remove_fillers"):
            if not CLEAN.get("whisper"):
                raise RuntimeError("Filler-word removal needs the speech-recognition tool, which is not set up on this worker.")
            res = subprocess.run([CLEAN["whisper"], os.path.join(os.path.dirname(os.path.abspath(__file__)), "transcribe.py"),
                                  clean, params.get("language") or "auto", "fillers"], capture_output=True, text=True)
            try:
                cuts += filler_cuts(_json.loads(res.stdout.strip().splitlines()[-1]))
            except Exception:
                raise RuntimeError("speech recognition failed: " + (res.stderr or res.stdout)[-200:])
            prog(70)
        if params.get("trim_pauses"):
            cuts += find_pauses(x, rate, 0.8, 0.35)
        edited = os.path.join(work, "edited.wav")
        write_wav(edited, apply_cuts(x, rate, merge_cuts(cuts, len(x) / rate)), rate)
        prog(85)
        out = master(edited, os.path.join(work, "clean.mp3"), float(params.get("loudness", -16)), fx=params.get("fx"), work_dir=work)
        with open(out, "rb") as f:
            return f.read(), ".mp3"

    def _align(self, audio, song, params, work):
        """Hear when each lyric line is sung: isolate vocals (Demucs), transcribe (Whisper), match to the lyrics."""
        import json as _json
        from lyric_video import align_lyrics, probe_duration
        src = audio
        if VC.get("py"):
            try:
                sh([VC["py"], "-m", "demucs", "--two-stems", "vocals", "--mp3", "-o", os.path.join(work, "sep"), audio])
                src = first(os.path.join(work, "sep", "**", "vocals.mp3"))
            except Exception as e:
                print("Vocal separation failed, listening to the full mix instead:", e)
        lang = {"English": "en", "Swahili": "sw"}.get(song.get("language"), "auto")
        res = subprocess.run([VC["whisper"], os.path.join(os.path.dirname(os.path.abspath(__file__)), "transcribe.py"), src, lang],
                             capture_output=True, text=True)
        words = _json.loads(res.stdout.strip().splitlines()[-1])
        return align_lyrics(song.get("lyrics") or "", words, probe_duration(audio), float(params.get("lyrics_start", 8)))

    def _video(self, song, params, base_url):
        """Lyric + waveform video with ffmpeg (no AI model). Lyric timing is estimated."""
        from lyric_video import make_video
        if not base_url:
            raise RuntimeError("Video job is missing its audio file.")
        work = tempfile.mkdtemp()
        audio = download(base_url, os.path.join(work, "song" + (os.path.splitext(params.get("base_path", ""))[1] or ".mp3")))
        timings = None
        if params.get("align") and (song.get("lyrics") or "").strip() and VC.get("whisper"):
            try:
                timings = self._align(audio, song, params, work)
            except Exception as e:  # fall back to estimated timing rather than failing the video
                print("Lyric alignment failed, using estimated timing:", e)
        out = make_video(audio, song.get("title") or "Untitled", song.get("lyrics") or "", params.get("lyrics_start", 8),
                         os.path.join(work, "video.mp4"), timings)
        with open(out, "rb") as f:
            return f.read(), ".mp4"

    def _mix(self, params, src_url, base_url):
        """Layer the user's instrument recording over a finished song with ffmpeg (no AI model needed)."""
        if not src_url or not base_url:
            raise RuntimeError("Mix job is missing its audio files.")
        work = tempfile.mkdtemp()
        base = download(base_url, os.path.join(work, "base" + (os.path.splitext(params.get("base_path", ""))[1] or ".mp3")))
        inst = download(src_url, os.path.join(work, "inst" + (os.path.splitext(params.get("src_path", ""))[1] or ".webm")))
        ms, gain = int(float(params.get("offset", 0)) * 1000), float(params.get("gain", 1.0))
        chain = (f"adelay={ms}:all=1," if ms else "") + f"volume={gain}"
        out = os.path.join(work, "mix.mp3")
        sh(["ffmpeg", "-y", "-loglevel", "error", "-i", base, "-i", inst, "-filter_complex",
            f"[1:a]{chain}[i];[0:a][i]amix=inputs=2:duration=first:normalize=0[m]", "-map", "[m]",
            "-c:a", "libmp3lame", "-q:a", "2", out])
        with open(out, "rb") as f:
            return f.read(), ".mp3"

    def generate(self, song, params, src_url=None, voice_url=None, base_url=None, selfie_url=None):
        if params.get("task") == "cleanup":
            return self._cleanup(song, params, src_url)
        if params.get("task") == "talk":
            return self._talk(song, params, src_url, selfie_url, base_url)
        if params.get("task") == "video":
            return self._video(song, params, base_url)
        if params.get("task") == "mix":
            return self._mix(params, src_url, base_url)
        if params.get("task") == "voice_cover":
            return self._voice_cover(params, src_url, voice_url)
        if params.get("task") == "cover":
            return self._cover(song, params, src_url)
        from acestep.inference import GenerationParams, create_sample
        instrumental = song.get("vocal_type") == "Instrumental"
        lang = LANG.get(song.get("language"), "unknown")
        parts = [song.get("genre"), song.get("mood"),
                 None if instrumental else f"{(song.get('vocal_type') or '').lower()} vocals",
                 (song.get("prompt") or "").strip()]
        caption = ", ".join(p for p in parts if p)[:500]
        lyrics = "[Instrumental]" if instrumental else (song.get("lyrics") or "").strip()
        if not instrumental and not lyrics and not self.lm_ok:  # ACE-Step's planner LM is off: use the lyrics writer
            lyrics = write_lyrics(song, params)
        if not instrumental and not lyrics:  # no lyrics supplied: let the planner LM write them
            try:
                s = create_sample(self.llm, query=song.get("prompt") or caption, instrumental=False,
                                  vocal_language=None if lang == "unknown" else lang)
            except Exception as e:
                raise RuntimeError("Lyrics writer crashed (" + str(e)[:150] + "). Paste your own lyrics instead.")
            if not s.success or not s.lyrics:
                raise RuntimeError("Lyrics writer failed (" + str(s.error) + "). Paste your own lyrics instead.")
            lyrics = s.lyrics
        gp = GenerationParams(task_type="text2music", caption=caption, lyrics=lyrics[:4000],
                              instrumental=instrumental, vocal_language=lang, bpm=params.get("bpm"),
                              duration=float(params.get("duration") or 180),
                              inference_steps=8, shift=3.0, thinking=self.lm_ok)  # turbo settings from the docs
        return self._run(gp, tempfile.mkdtemp())


class CpuEngine(AceStepEngine):
    """No GPU model is loaded: handles cleanup, instrument mixes and lyric videos on a CPU-only machine."""
    name = "cpu-tools"

    def __init__(self):
        pass


class MusicGenEngine:
    """Fallback: ~20 second instrumentals only (weights are CC-BY-NC)."""
    name = "musicgen-small"

    def __init__(self):
        import torch
        from transformers import AutoProcessor, MusicgenForConditionalGeneration
        self.dev = "cuda" if torch.cuda.is_available() else "cpu"
        self.proc = AutoProcessor.from_pretrained("facebook/musicgen-small")
        self.model = MusicgenForConditionalGeneration.from_pretrained("facebook/musicgen-small").to(self.dev)

    def generate(self, song, params, src_url=None, voice_url=None, base_url=None, selfie_url=None):
        from scipy.io import wavfile
        if song.get("vocal_type") != "Instrumental":
            raise RuntimeError("MusicGen cannot sing. Choose Instrumental or run the ACE-Step engine.")
        text = f"{song['genre']}, {song['mood']} mood, instrumental. {song.get('prompt') or ''}"
        inputs = self.proc(text=[text], padding=True, return_tensors="pt").to(self.dev)
        audio = self.model.generate(**inputs, max_new_tokens=1000)
        buf = io.BytesIO()
        wavfile.write(buf, self.model.config.audio_encoder.sampling_rate, audio[0, 0].cpu().numpy())
        return buf.getvalue(), ".wav"


def main():
    print("WORKER VERSION 22 (voice effects)")
    print("Loading engine:", ENGINE, "(first run downloads models and can take a while)")
    if CPU_MODE:
        engine = CpuEngine()
    else:
        engine = AceStepEngine() if ENGINE == "acestep" else MusicGenEngine()
    if CPU_MODE or os.environ.get("MELODY_CLEANUP", "0") == "1":
        try:
            setup_cleanup()
            print("Voice cleanup ready")
        except Exception:
            traceback.print_exc()
            print("Voice cleanup unavailable: those jobs will fail with a clear message.")
    if not CPU_MODE and os.environ.get("MELODY_VOICE", "1") == "1":  # first start takes a while: it installs Seed-VC and Demucs
        try:
            setup_voice()
            print("Voice conversion ready")
        except Exception:
            traceback.print_exc()
            print("Voice conversion unavailable: voice covers will fail with a clear message.")
    if os.environ.get("MELODY_TALK", "0") == "1":  # opt-in: adds 10+ minutes to the first start
        try:
            setup_talk()
            print("Talking photo ready")
        except Exception:
            traceback.print_exc()
            print("Talking photo unavailable: those jobs will fail with a clear message.")
    print("Worker started. Polling", API)
    idle_min, last_active = float(os.environ.get("MELODY_IDLE_EXIT_MINUTES", "0")), time.time()
    while True:
        try:
            got = call("/worker/claim", params={"types": JOB_TYPES} if JOB_TYPES else None)
            if not got["job"]:
                if idle_min and time.time() - last_active > idle_min * 60:  # lets a rented GPU be stopped when nothing is waiting
                    print("No jobs for", idle_min, "minutes: exiting. Stop the machine in your provider's dashboard.")
                    return
                time.sleep(5)
                continue
            job, song = got["job"], got["song"]
            print("Job", job["id"], song["title"])
            try:
                if (job.get("params") or {}).get("task") == "lyrics":  # Lyrics Studio request: no music needed
                    call("/worker/lyrics", json={"job_id": job["id"], "lyrics": write_lyrics(song, job.get("params") or {})})
                    print("Done", job["id"])
                    continue
                call("/worker/progress", json={"job_id": job["id"], "progress": 10, "model_name": engine.name})
                stop, prog = threading.Event(), {"n": 10}

                def beat(j=job["id"]):  # keeps a long job from being handed to another worker
                    while not stop.wait(60):
                        try:
                            call("/worker/progress", json={"job_id": j, "progress": prog["n"]})
                        except Exception:
                            pass

                def setp(n, j=job["id"]):
                    prog["n"] = n
                    call("/worker/progress", json={"job_id": j, "progress": n})

                threading.Thread(target=beat, daemon=True).start()
                engine.progress = setp
                try:
                    data, ext = engine.generate(song, job.get("params") or {}, got.get("src_url"), got.get("voice_url"), got.get("base_url"), got.get("selfie_url"))
                finally:
                    stop.set()
                call("/worker/complete", data={"job_id": job["id"], "model_name": engine.name},
                     files={"file": ("song" + ext, data, MIME[ext])})
                print("Done", job["id"])
            except Exception as e:
                traceback.print_exc()
                call("/worker/fail", json={"job_id": job["id"], "error": str(e)[:480]})
            finally:
                last_active = time.time()
        except requests.RequestException as e:
            print("API unreachable, retrying:", e)  # Render free tier may be waking up
            time.sleep(15)


if __name__ == "__main__":
    main()
