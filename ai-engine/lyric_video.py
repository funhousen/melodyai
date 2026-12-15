"""Lyric and waveform video with ffmpeg only (no AI model, no GPU). Lyric timing is estimated, not aligned."""
import os, re, subprocess, unicodedata
from difflib import SequenceMatcher

FONT = "DejaVu Sans"  # falls back to any installed font if missing


def probe_duration(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
                         check=True, capture_output=True, text=True).stdout.strip()
    return float(out)


def _ts(t):
    return f"{int(t // 3600)}:{int(t % 3600 // 60):02d}:{t % 60:05.2f}"


def _clean(text):
    return text.replace("\\", "/").replace("{", "(").replace("}", ")").replace("\n", " ")


def timed_lines(lyrics, duration, start):
    """Spread the lyric lines over the song after `start` seconds, longer lines get more time."""
    lines = _lines(lyrics)
    if not lines:
        return []
    end = max(start + 5, duration - 6)
    weights = [max(len(l), 10) for l in lines]
    span, t, out = end - start, start, []
    for line, w in zip(lines, weights):
        d = span * w / sum(weights)
        out.append((t, t + d, line))
        t += d
    return out


def _lines(lyrics):
    lines = [l.strip() for l in (lyrics or "").splitlines()]
    return [l for l in lines if l and not re.fullmatch(r"\[[^\]]*\]", l)]


def _norm(word):
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKD", word.lower()))


def align_lyrics(lyrics, words, duration, start_hint=0.0):
    """Match lyric lines to speech-recognition words [{w, s, e}] and return [(start, end, line)].
    Lines the recogniser missed get times interpolated between matched neighbours."""
    lines = _lines(lyrics)
    words = [w for w in words if _norm(w["w"])]
    if not lines or not words:
        return []
    lt, owner = [], []
    for i, line in enumerate(lines):
        for tok in line.split():
            if _norm(tok):
                lt.append(_norm(tok)); owner.append(i)
    wt = [_norm(w["w"]) for w in words]
    first, last = {}, {}
    for a, b, n in SequenceMatcher(None, lt, wt, autojunk=False).get_matching_blocks():
        for k in range(n):
            li, w = owner[a + k], words[b + k]
            first[li] = min(first.get(li, 1e9), w["s"]); last[li] = max(last.get(li, 0.0), w["e"])
    if len(first) < max(2, len(lines) * 0.25):
        raise RuntimeError("Too few lyric lines matched what was heard in the song.")
    weight = [max(len(l), 10) for l in lines]
    start, end = [first.get(i) for i in range(len(lines))], [last.get(i) for i in range(len(lines))]
    matched = sorted(first)
    # pace of the lines that were heard (seconds per character), used to place lines that were missed
    paces = sorted((last[i] - first[i]) / weight[i] for i in matched if last[i] > first[i])
    pace, gap = (paces[len(paces) // 2] if paces else 0.08), 1.0
    anchors = [-1] + matched + [len(lines)]
    for i0, i1 in zip(anchors, anchors[1:]):
        run = list(range(i0 + 1, i1))
        if not run:
            continue
        if i0 < 0:  # before the first heard line: work backwards from it
            t = start[i1]
            for i in reversed(run):
                end[i] = max(t - gap, 0.0); start[i] = max(end[i] - pace * weight[i], 0.0); t = start[i]
        elif i1 >= len(lines):  # after the last heard line: work forwards
            t = end[i0] + gap
            for i in run:
                start[i] = t; end[i] = min(t + pace * weight[i], duration); t = end[i] + gap
        else:  # between two heard lines: share the space by line length
            t0, t1 = end[i0], max(start[i1], end[i0] + 1.5 * len(run))
            total, t = sum(weight[i] for i in run), t0
            for i in run:
                d = (t1 - t0) * weight[i] / total
                start[i], end[i], t = t, t + d, t + d
    out, prev = [], 0.0
    for i, line in enumerate(lines):
        s0 = max(start[i], prev)
        nxt = max(start[i + 1], s0 + 0.5) if i + 1 < len(lines) and start[i + 1] is not None else duration
        e0 = max(s0 + 1.2, min(nxt - 0.05, s0 + 8.0, duration))
        out.append((s0, e0, line)); prev = s0
    return out


def build_ass(title, items, duration):
    head = ("[Script Info]\nScriptType: v4.00+\nPlayResX: 1280\nPlayResY: 720\nWrapStyle: 0\n\n[V4+ Styles]\n"
            "Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,Underline,"
            "StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding\n"
            f"Style: Lyric,{FONT},46,&H00EAF4FF,&H00EAF4FF,&H00060B12,&H00000000,-1,0,0,0,100,100,0,0,1,3,0,5,80,80,0,1\n"
            f"Style: Title,{FONT},34,&H001673F9,&H001673F9,&H00060B12,&H00000000,-1,0,0,0,100,100,0,0,1,2,0,8,60,60,34,1\n"
            f"Style: Mark,{FONT},22,&H00A9C9D6,&H00A9C9D6,&H00060B12,&H00000000,0,0,0,0,100,100,0,0,1,1,0,3,30,30,24,1\n\n"
            "[Events]\nFormat: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text\n")
    ev = [f"Dialogue: 0,{_ts(0)},{_ts(duration)},Title,,0,0,0,,{_clean(title)[:80]}",
          f"Dialogue: 0,{_ts(0)},{_ts(duration)},Mark,,0,0,0,,Made with Melody AI"]
    for a, b, text in items:
        ev.append(f"Dialogue: 1,{_ts(a)},{_ts(b)},Lyric,,0,0,0,,{{\\an5\\pos(640,270)\\fad(250,250)}}{_clean(text)}")
    return head + "\n".join(ev) + "\n"


def make_video(audio, title, lyrics, start, out, timings=None):
    """Render a 1280x720 MP4: dark orange background, animated waveform, timed lyrics, title."""
    dur = probe_duration(audio)
    work = os.path.dirname(os.path.abspath(out))
    with open(os.path.join(work, "lyrics.ass"), "w", encoding="utf-8") as f:
        f.write(build_ass(title or "Untitled", timings or timed_lines(lyrics, dur, float(start)), dur))
    # showwaves draws a dim wave, so brighten and tint it orange, key out the black, overlay on the background.
    graph = ("[0:a]showwaves=s=1280x200:mode=cline:colors=white:rate=25,format=rgb24,"
             "lutrgb=r='val*2.12':g='val*0.98':b='val*0.19',format=yuv420p,lumakey=threshold=0.06:tolerance=0.04:softness=0.1[w];"
             "[1:v]format=yuv420p[b];[b][w]overlay=0:470:format=yuv420[bg];[bg]ass=lyrics.ass[v]")
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", os.path.abspath(audio), "-f", "lavfi", "-i",
                    f"color=c=0x120b06:s=1280x720:r=25:d={dur + 1:.2f}", "-filter_complex", graph, "-map", "[v]", "-map", "0:a",
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "26", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k",
                    "-shortest", os.path.abspath(out)], check=True, cwd=work)
    return out
