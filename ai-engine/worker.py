"""Melody AI GPU worker. Runs in Google Colab or Kaggle and polls the API for jobs.
Needs env: MELODY_API (e.g. https://melodyai.onrender.com) and WORKER_TOKEN."""
import io, os, time, traceback
import requests

API = os.environ["MELODY_API"].rstrip("/")
HEAD = {"X-Worker-Token": os.environ["WORKER_TOKEN"]}


def call(path, **kw):
    r = requests.post(API + path, headers=HEAD, timeout=180, **kw)
    r.raise_for_status()
    return r.json()


class MusicGenEngine:
    """Instrumental only. Real model: facebook/musicgen-small (weights are CC-BY-NC, non-commercial)."""
    name = "musicgen-small"

    def __init__(self):
        import torch
        from transformers import AutoProcessor, MusicgenForConditionalGeneration
        self.dev = "cuda" if torch.cuda.is_available() else "cpu"
        self.proc = AutoProcessor.from_pretrained("facebook/musicgen-small")
        self.model = MusicgenForConditionalGeneration.from_pretrained("facebook/musicgen-small").to(self.dev)

    def generate(self, song, params):
        from scipy.io import wavfile
        text = f"{song['genre']}, {song['mood']} mood, instrumental. {song.get('prompt') or ''}"
        if params.get("bpm"):
            text += f" {params['bpm']} BPM"
        inputs = self.proc(text=[text], padding=True, return_tensors="pt").to(self.dev)
        audio = self.model.generate(**inputs, max_new_tokens=1000)  # roughly 20 seconds
        buf = io.BytesIO()
        wavfile.write(buf, self.model.config.audio_encoder.sampling_rate, audio[0, 0].cpu().numpy())
        return buf.getvalue()


# Sung vocals need a lyrics-to-song model (YuE or ACE-Step). Add an engine class here once verified
# on your GPU; check its licence, VRAM needs and Swahili support first. Until then these jobs fail honestly.
def pick_engine(song, cache={}):
    if song.get("vocal_type") == "Instrumental":
        cache.setdefault("musicgen", MusicGenEngine())
        return cache["musicgen"]
    raise RuntimeError("No vocal model is connected yet. Choose Instrumental to generate music now.")


def main():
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
                engine = pick_engine(song)
                call("/worker/progress", json={"job_id": job["id"], "progress": 10, "model_name": engine.name})
                wav = engine.generate(song, job.get("params") or {})
                call("/worker/complete", data={"job_id": job["id"], "model_name": engine.name},
                     files={"file": ("song.wav", wav, "audio/wav")})
            except Exception as e:
                traceback.print_exc()
                call("/worker/fail", json={"job_id": job["id"], "error": str(e)[:480]})
        except requests.RequestException as e:
            print("API unreachable, retrying:", e)  # Render free tier may be waking up
            time.sleep(15)


if __name__ == "__main__":
    main()
