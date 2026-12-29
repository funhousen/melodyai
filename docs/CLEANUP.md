# Voice Cleanup (spoken recordings)

Paid feature. Upload a podcast or conversation (up to 50 MB and 30 minutes). The worker removes noise (DeepFilterNet), optionally shortens pauses and cuts "um"/"uh" (Whisper word timing), then applies EQ, light compression and loudness normalisation (-16 LUFS by default). Result: an MP3 in My Music Library.

## It does not need a GPU
Run a CPU-only worker (Kaggle with Accelerator = None, or a Colab CPU runtime). It only picks up cleanup, instrument-mix and lyric-video jobs.

Cell 1:
    !pip -q install uv requests numpy

Cell 2 (Kaggle; for Colab use `from google.colab import userdata` and `userdata.get`):
    import os
    from kaggle_secrets import UserSecretsClient
    os.environ['MELODY_API'] = 'https://melodyai-mxql.onrender.com'
    os.environ['WORKER_TOKEN'] = UserSecretsClient().get_secret('WORKER_TOKEN')
    os.environ['WORKER_NAME'] = 'cpu-kaggle'
    os.environ['MELODY_MODE'] = 'cpu'

Cell 3:
    import os
    !rm -rf melodyai && git clone https://github.com/funhousen/melodyai.git
    env = " ".join(f"{k}='{os.environ[k]}'" for k in ["MELODY_API", "WORKER_TOKEN", "WORKER_NAME", "MELODY_MODE"])
    !{env} python melodyai/ai-engine/worker.py

Look for "WORKER VERSION 21", "Voice cleanup ready", "Worker started". First start installs the tools (about 10 to 15 minutes).
A GPU worker can also do cleanup: set MELODY_CLEANUP=1 there.

## Controls
Warmth, Clarity and Brightness (EQ, plus or minus 4 dB), De-esser, Compression and Reverb (room, studio, hall, with an amount of 0 to 30 percent).
Tick "Preview only" to process just the first 30 seconds and tune the settings quickly. Reverb is applied in numpy, so it works on any worker.

## Limits
Cannot rescue very poor recordings. Filler-word cutting works best in English. 30 minutes of audio can take 15 to 30 minutes on a CPU.
