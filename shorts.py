#!/usr/bin/env python3
"""Cut a vertical Short out of a finished recap, to use as the funnel to it.

    shorts.py JOBDIR [--secs 50]

The hook is already the best part of a recap - it is written to stop someone scrolling - so the
Short is the hook, reframed for a phone. The 16:9 frame is kept whole rather than cropped, because
the subtitles are burned into it and cropping the sides cuts words off; the space above and below
is filled with a blurred blow-up of the same frame, and the title sits in the top band where
nothing is happening.
"""
import argparse, os, re, subprocess, sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
W, H = 1080, 1920
MAX_SECS = 59          # a Short may run to 3 minutes, but reach falls off hard past a minute


def media_secs(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                        "-of", "csv=p=0", path], capture_output=True, text=True)
    try:
        return float(r.stdout.strip())
    except ValueError:
        return 0.0


def content_crop(vid, start, secs):
    """Where the picture actually is, so black bars do not get scaled up into the Short.

    A recap of a phone-shaped source is letterboxed inside 16:9. Fitting that whole frame into a
    9:16 canvas scales the bars too, and the picture ends up a stamp in the middle of the screen.
    """
    r = subprocess.run(["ffmpeg", "-v", "info", "-ss", f"{start + secs / 3:.2f}", "-t", "6",
                        "-i", vid, "-vf", "cropdetect=limit=24:round=2:reset=0",
                        "-f", "null", "-"], capture_output=True, text=True)
    found = re.findall(r"crop=(\d+):(\d+):(\d+):(\d+)", r.stderr)
    if not found:
        return ""
    w, h, x, y = (int(v) for v in found[-1])
    if w < 80 or h < 80:
        return ""
    # Only ever trim top and bottom. The subtitles are burned in and run wider than the picture
    # they sit under, so narrowing the frame cuts the ends off the words.
    src = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                          "-show_entries", "stream=width", "-of", "csv=p=0", vid],
                         capture_output=True, text=True).stdout.strip()
    try:
        full = int(src)
    except ValueError:
        return ""
    if w < full * 0.98:
        return ""
    return f"crop={full}:{h}:0:{y},"

def wrap(text, n=22):
    out, line = [], ""
    for w in text.split():
        if len(line) + len(w) + 1 > n and line:
            out.append(line)
            line = w
        else:
            line = f"{line} {w}".strip()
    if line:
        out.append(line)
    return out[:3]


def build(d, secs, out=""):
    import publish
    vid = publish.video_file(d)
    if not vid:
        raise SystemExit("ERROR: no video in that job")
    title = publish._read(d, "title.txt").splitlines()[0] if publish._read(d, "title.txt") else ""
    lang = publish._read(d, "lang.txt").strip() or "my"
    font = {"my": "Noto Sans Myanmar", "km": "Noto Sans Khmer", "en": "Open Sans"}[lang]
    dur = media_secs(vid)
    secs = max(10, min(secs, MAX_SECS, dur - 1))
    out = out or os.path.join(d, "short.mp4")

    # Skip the title card: the Short carries its own title, and the hook starts right after it.
    try:
        import recap
        start = recap.HOOK_SEC
    except Exception:
        start = 4.0
    if dur - start < secs:
        start = 0.0

    draw = ""
    for i, line in enumerate(wrap(title)):
        safe = line.replace("\\", "").replace("'", "").replace(":", "\\:").replace("%", "\\%")
        draw += (f",drawtext=text='{safe}':fontfile=/dev/null:font='{font}':fontsize=62:"
                 f"fontcolor=white:borderw=5:bordercolor=black@0.8:"
                 f"x=(w-text_w)/2:y={190 + i * 86}")

    cut = content_crop(vid, start, secs)
    vf = (f"{cut}split[bg][fg];"
          f"[bg]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},"
          f"gblur=sigma=26,eq=brightness=-0.12:saturation=0.8[bgb];"
          f"[fg]scale={W}:-2:flags=lanczos[fgs];"
          f"[bgb][fgs]overlay=0:(H-h)/2,setsar=1{draw},format=yuv420p")
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{start:.2f}", "-t", f"{secs:.2f}",
                    "-i", vid, "-filter_complex", vf, "-map", "0:a?",
                    "-c:v", "libx264", "-crf", "22", "-preset", "medium", "-r", "30",
                    "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", out], check=True)
    return out, secs, title


def main():
    ap = argparse.ArgumentParser(description="Cut a vertical Short from a finished recap")
    ap.add_argument("jobdir")
    ap.add_argument("--secs", type=float, default=50)
    ap.add_argument("--out", default="")
    a = ap.parse_args()
    if not os.path.isdir(a.jobdir):
        raise SystemExit("ERROR: no such job")
    out, secs, title = build(a.jobdir, a.secs, a.out)
    print(f"SHORT {out}")
    print(f"SECS {secs:.1f}")
    print(f"TITLE {title}")


if __name__ == "__main__":
    main()
