"""Melody AI GPU worker. Runs in Google Colab or Kaggle and polls the API for jobs.
Env: MELODY_API (your Render URL), WORKER_TOKEN. Optional: MELODY_ENGINE=acestep|musicgen, ACESTEP_ROOT."""
import io, os, sys, tempfile, time, traceback
import requests

os.environ.setdefault("PYTORCH_CUDA_ALLOC_CONF", "expandable_segments:True")
API = os.environ["MELODY_API"].rstrip("/")
HEAD = {"X-Worker-Token": os.environ["WORKER_TOKEN"]}
ENGINE = os.environ.get("MELODY_ENGINE", "acestep")
ACE_ROOT = os.environ.get("ACESTEP_ROOT", "/content/ACE-Step-1.5")
LANG = {"English": "en", "Swahili": "sw", "English and Swahili": "unknown"}  # sw quality is untested
MIME = {".wav": "audio/wav", ".mp3": "audio/mpeg", ".flac": "audio/flac"}


def call(path, **kw):
    r = requests.post(API + path, headers=HEAD, timeout=300, **kw)
    r.raise_for_status()
    return r.json()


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
        os.environ.setdefault("ACESTEP_DTYPE", "float32")
        try:  # offload keeps idle parts on the CPU so a 15 GB T4 can hold the float32 model
            self.dit.initialize_service(project_root=ACE_ROOT, config_path="acestep-v15-turbo", device="cuda",
                                        offload_to_cpu=True)
        except TypeError:
            print("offload_to_cpu not accepted, initialising without it")
            self.dit.initialize_service(project_root=ACE_ROOT, config_path="acestep-v15-turbo", device="cuda")
        import torch
        want = os.environ["ACESTEP_DTYPE"]
        print("DiT dtype after init:", getattr(self.dit, "dtype", None), "| wanted:", want)
        if want == "float32" and getattr(self.dit, "dtype", None) != torch.float32:
            for n in ("model", "vae", "text_encoder"):  # the env var was not honoured: cast by hand
                m = getattr(self.dit, n, None)
                if m is not None and hasattr(m, "to"):
                    m.to(torch.float32)
            self.dit.dtype = torch.float32
            print("Forced float32")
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

    def generate(self, song, params, src_url=None):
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
        if not instrumental and not lyrics and not self.lm_ok:
            raise RuntimeError("The lyrics model is not available on this worker. Paste your own lyrics and try again.")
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


class MusicGenEngine:
    """Fallback: ~20 second instrumentals only (weights are CC-BY-NC)."""
    name = "musicgen-small"

    def __init__(self):
        import torch
        from transformers import AutoProcessor, MusicgenForConditionalGeneration
        self.dev = "cuda" if torch.cuda.is_available() else "cpu"
        self.proc = AutoProcessor.from_pretrained("facebook/musicgen-small")
        self.model = MusicgenForConditionalGeneration.from_pretrained("facebook/musicgen-small").to(self.dev)

    def generate(self, song, params, src_url=None):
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
    print("WORKER VERSION 7 (covers)")
    print("Loading engine:", ENGINE, "(first run downloads models and can take a while)")
    engine = AceStepEngine() if ENGINE == "acestep" else MusicGenEngine()
    print("Worker started. Polling", API)
    while True:
        try:
            got = call("/worker/claim")
            if not got["job"]:
                time.sleep(5)
                continue
            job, song = got["job"], got["song"]
            print("Job", job["id"], song["title"])
            try:
                call("/worker/progress", json={"job_id": job["id"], "progress": 10, "model_name": engine.name})
                data, ext = engine.generate(song, job.get("params") or {}, got.get("src_url"))
                call("/worker/complete", data={"job_id": job["id"], "model_name": engine.name},
                     files={"file": ("song" + ext, data, MIME[ext])})
                print("Done", job["id"])
            except Exception as e:
                traceback.print_exc()
                call("/worker/fail", json={"job_id": job["id"], "error": str(e)[:480]})
        except requests.RequestException as e:
            print("API unreachable, retrying:", e)  # Render free tier may be waking up
            time.sleep(15)


if __name__ == "__main__":
    main()
