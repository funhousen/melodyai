"""Podcast voice cleanup helpers: pause trimming, filler-word cuts, and an ffmpeg mastering chain.
Pure numpy + ffmpeg, so it also runs on a CPU-only worker. Noise removal (DeepFilterNet) and word timing
(Whisper) are run by the worker in their own environments and passed in here."""
import json, re, subprocess, wave

import numpy as np

FILLERS = {"um", "umm", "uh", "uhh", "uhm", "er", "erm", "ah", "hmm", "hm", "mm", "mmm", "eh"}


def read_wav(path):
    with wave.open(path, "rb") as w:
        assert w.getsampwidth() == 2, "expected 16-bit wav"
        ch, rate = w.getnchannels(), w.getframerate()
        x = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
    return (x.reshape(-1, ch).mean(axis=1).astype(np.int16) if ch > 1 else x), rate


def write_wav(path, x, rate):
    with wave.open(path, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate)
        w.writeframes(np.asarray(x, dtype=np.int16).tobytes())


def find_pauses(x, rate, min_pause=0.8, keep=0.35):
    """Return (start, end) seconds to CUT so each long silence shrinks to about `keep` seconds."""
    hop = int(rate * 0.02)
    n = len(x) // hop
    if n < 10:
        return []
    frames = x[: n * hop].astype(np.float32).reshape(n, hop)
    db = 20 * np.log10(np.sqrt((frames ** 2).mean(axis=1)) / 32768.0 + 1e-9)
    thresh = float(np.clip(np.percentile(db, 10) + 8, -55, -32))  # adapts to the recording's noise floor
    quiet, cuts, i = db < thresh, [], 0
    while i < n:
        if not quiet[i]:
            i += 1
            continue
        j = i
        while j < n and quiet[j]:
            j += 1
        start, end = i * 0.02, j * 0.02
        if end - start >= min_pause:
            cuts.append((start + keep / 2, end - keep / 2))
        i = j
    return cuts


def filler_cuts(words):
    """words: [{w, s, e}] from speech recognition. Cuts standalone filler sounds only."""
    out = []
    for w in words:
        token = re.sub(r"[\W_]+", "", w["w"].lower())
        if token in FILLERS:
            out.append((max(0.0, w["s"] - 0.03), w["e"] + 0.08))
    return out


def merge_cuts(cuts, duration):
    merged = []
    for a, b in sorted(c for c in cuts if c[1] > c[0]):
        a, b = max(0.0, a), min(duration, b)
        if merged and a <= merged[-1][1] + 0.05:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    return merged


def apply_cuts(x, rate, cuts, fade=0.008):
    """Remove the cut intervals and join what remains with tiny fades so there are no clicks."""
    if not cuts:
        return x
    keep, t = [], 0.0
    for a, b in cuts:
        if a > t:
            keep.append((t, a))
        t = max(t, b)
    if t < len(x) / rate:
        keep.append((t, len(x) / rate))
    f, parts = int(rate * fade), []
    for k, (a, b) in enumerate(keep):
        seg = x[int(a * rate): int(b * rate)].astype(np.float32)
        if len(seg) > 2 * f and f > 0:
            if k > 0:
                seg[:f] *= np.linspace(0, 1, f)
            if k < len(keep) - 1:
                seg[-f:] *= np.linspace(1, 0, f)
        parts.append(seg)
    return np.clip(np.concatenate(parts), -32768, 32767).astype(np.int16) if parts else x[:0]


CHAIN = ("highpass=f=75,equalizer=f=220:t=q:w=1:g=-1.5,equalizer=f=4500:t=q:w=1:g=1.5,deesser=i=0.3,"
         "acompressor=threshold=-20dB:ratio=3:attack=10:release=200:makeup=3")


def master(in_path, out_path, target_lufs=-16.0, bitrate="192k"):
    """EQ, gentle compression, then two-pass loudness normalisation to the podcast standard."""
    first = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-i", in_path, "-af",
                            f"{CHAIN},loudnorm=I={target_lufs}:TP=-1.5:LRA=11:print_format=json", "-f", "null", "-"],
                           capture_output=True, text=True, check=True)
    m = json.loads(first.stderr[first.stderr.rindex("{"): first.stderr.rindex("}") + 1])
    ln = (f"loudnorm=I={target_lufs}:TP=-1.5:LRA=11:measured_I={m['input_i']}:measured_TP={m['input_tp']}:"
          f"measured_LRA={m['input_lra']}:measured_thresh={m['input_thresh']}:offset={m['target_offset']}:linear=true")
    codec = ["-c:a", "libmp3lame", "-b:a", bitrate] if out_path.endswith(".mp3") else []
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", in_path, "-af", f"{CHAIN},{ln},alimiter=limit=0.89",
                    "-ar", "44100", *codec, out_path], check=True)
    return out_path
