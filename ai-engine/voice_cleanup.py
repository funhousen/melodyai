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


DEESS = {"off": None, "light": 0.3, "medium": 0.35, "strong": 0.55}
COMPRESS = {"off": None,
            "light": "acompressor=threshold=-18dB:ratio=2:attack=15:release=250:makeup=2",
            "medium": "acompressor=threshold=-20dB:ratio=3:attack=10:release=200:makeup=3",
            "strong": "acompressor=threshold=-24dB:ratio=4.5:attack=5:release=150:makeup=5"}
REVERB = {"none": None, "room": 0.35, "studio": 0.7, "hall": 1.6}  # reverb time in seconds
DEFAULT_FX = {"warmth": 0.0, "clarity": 1.5, "bright": 0.0, "deess": "medium", "compress": "medium",
              "reverb": "none", "reverb_amount": 12.0}


def clean_fx(fx):
    """Fill in defaults and clamp every control to a safe range."""
    o = {**DEFAULT_FX, **{k: v for k, v in (fx or {}).items() if k in DEFAULT_FX and v is not None}}
    clamp = lambda v, lo, hi: max(lo, min(hi, float(v)))
    o["warmth"], o["bright"] = clamp(o["warmth"], -4, 4), clamp(o["bright"], -4, 4)
    o["clarity"], o["reverb_amount"] = clamp(o["clarity"], 0, 4), clamp(o["reverb_amount"], 0, 30)
    for key, table in (("deess", DEESS), ("compress", COMPRESS), ("reverb", REVERB)):
        if o[key] not in table:
            o[key] = DEFAULT_FX[key]
    return o


def chain(fx):
    """Vocal chain in studio order: low cut, tone EQ, de-esser (after any treble boost), compression."""
    f = ["highpass=f=75", "equalizer=f=220:t=q:w=1:g=-1.0"]
    if fx["warmth"]:
        f.append(f"lowshelf=f=200:g={fx['warmth']:.2f}")
    if fx["clarity"]:
        f.append(f"equalizer=f=3500:t=q:w=1:g={fx['clarity']:.2f}")
    if fx["bright"]:
        f.append(f"highshelf=f=6500:g={fx['bright']:.2f}")
    if DEESS[fx["deess"]]:
        f.append(f"deesser=i={DEESS[fx['deess']]}")
    if COMPRESS[fx["compress"]]:
        f.append(COMPRESS[fx["compress"]])
    return ",".join(f)


def make_ir(rt60, rate=48000, seed=7):
    """Synthetic room impulse response: decaying, softened noise with a short pre-delay (wet signal only)."""
    rng = np.random.default_rng(seed)
    n = int(rate * min(rt60 * 1.2, 2.5))
    t = np.arange(n) / rate
    ir = rng.standard_normal(n) * np.exp(-6.9 * t / rt60)
    soft, acc = np.empty_like(ir), 0.0
    for i, v in enumerate(ir):  # one-pole low-pass so the tail is not harsh
        acc += 0.35 * (v - acc)
        soft[i] = acc
    return np.concatenate([np.zeros(int(rate * 0.012)), soft]).astype(np.float32)


def fft_convolve(x, ir, block=1 << 18):
    """Block-wise FFT convolution: fast enough for a 30 minute recording."""
    n = 1 << int(np.ceil(np.log2(block + len(ir))))
    h = np.fft.rfft(ir, n)
    out = np.zeros(len(x) + len(ir) - 1, dtype=np.float32)
    for s in range(0, len(x), block):
        seg = x[s: s + block]
        y = np.fft.irfft(np.fft.rfft(seg, n) * h, n)[: len(seg) + len(ir) - 1]
        out[s: s + len(y)] += y
    return out


def add_reverb(x, rate, rt60, amount_pct):
    """Mix reverb under the dry voice. 100 % would make the wet signal as loud as the dry one; 10 to 15 % is subtle."""
    ir = make_ir(rt60, rate)
    xf = x.astype(np.float32)
    wet = fft_convolve(xf, ir)
    probe = slice(0, min(len(xf), rate * 60))
    scale = (np.sqrt((xf[probe] ** 2).mean()) + 1e-9) / (np.sqrt((wet[probe] ** 2).mean()) + 1e-9)
    dry = np.concatenate([xf, np.zeros(len(wet) - len(xf), dtype=np.float32)])  # let the tail ring out after the last word
    return np.clip(dry + amount_pct / 100.0 * scale * wet, -32768, 32767).astype(np.int16)


def master(in_path, out_path, target_lufs=-16.0, bitrate="192k", fx=None, work_dir=None):
    """Tone, de-ess, compress, optional reverb, then two-pass loudness normalisation to the podcast standard."""
    import os
    fx = clean_fx(fx)
    work = work_dir or os.path.dirname(os.path.abspath(out_path))
    stage1 = os.path.join(work, "fx1.wav")
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", in_path, "-af", f"aresample=48000,{chain(fx)},volume=-4dB",
                    "-ac", "1", "-c:a", "pcm_s16le", stage1], check=True)  # -4 dB leaves headroom; loudness is set at the end
    src = stage1
    if REVERB[fx["reverb"]] and fx["reverb_amount"] > 0:
        x, rate = read_wav(stage1)
        src = os.path.join(work, "fx2.wav")
        write_wav(src, add_reverb(x, rate, REVERB[fx["reverb"]], fx["reverb_amount"]), rate)
    first = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-i", src, "-af",
                            f"loudnorm=I={target_lufs}:TP=-1.5:LRA=11:print_format=json", "-f", "null", "-"],
                           capture_output=True, text=True, check=True)
    m = json.loads(first.stderr[first.stderr.rindex("{"): first.stderr.rindex("}") + 1])
    ln = (f"loudnorm=I={target_lufs}:TP=-1.5:LRA=11:measured_I={m['input_i']}:measured_TP={m['input_tp']}:"
          f"measured_LRA={m['input_lra']}:measured_thresh={m['input_thresh']}:offset={m['target_offset']}:linear=true,alimiter=limit=0.89")
    codec = ["-c:a", "libmp3lame", "-b:a", bitrate] if out_path.endswith(".mp3") else []
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", src, "-af", ln, "-ar", "44100", *codec, out_path], check=True)
    return out_path
