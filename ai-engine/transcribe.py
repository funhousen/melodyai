"""Speech recognition with word timestamps (faster-whisper, CPU). Runs in its own env.
Usage: python transcribe.py audio.mp3 en|sw|auto [fillers]  -> last stdout line is JSON [{w, s, e}, ...].
With `fillers`, Whisper is primed to keep "um" and "uh" instead of silently dropping them."""
import json, sys

from faster_whisper import WhisperModel

audio, lang, keep_fillers = sys.argv[1], sys.argv[2], "fillers" in sys.argv[3:]
model = WhisperModel("small", device="cpu", compute_type="int8")
segments, _ = model.transcribe(audio, language=None if lang == "auto" else lang, word_timestamps=True, beam_size=1,
                               condition_on_previous_text=False,
                               initial_prompt="Umm, uh, let me think, like, hmm... Okay, so, uh, yeah." if keep_fillers else None)
print(json.dumps([{"w": w.word, "s": w.start, "e": w.end} for seg in segments for w in (seg.words or [])]))
