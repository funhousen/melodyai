"""Speech recognition with word timestamps (faster-whisper, CPU). Runs in its own env.
Usage: python transcribe.py audio.mp3 en|sw|auto  -> last stdout line is JSON [{w, s, e}, ...]."""
import json, sys

from faster_whisper import WhisperModel

audio, lang = sys.argv[1], sys.argv[2]
model = WhisperModel("small", device="cpu", compute_type="int8")
segments, _ = model.transcribe(audio, language=None if lang == "auto" else lang, word_timestamps=True, beam_size=1)
print(json.dumps([{"w": w.word, "s": w.start, "e": w.end} for seg in segments for w in (seg.words or [])]))
