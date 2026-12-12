#!/usr/bin/env python3
"""AI thumbnail for a finished recap job dir.

Fully local and free: the frame with the clearest face is upscaled (Real-ESRGAN), the character is cut out
(rembg) over a graded cinematic backdrop (embers, light, grain), and the Burmese headline goes on top.
Writes <dir>/thumbnail_ai.jpg and prints "THUMBNAIL <path> at <t>s".

usage: ai_thumb.py JOBDIR [--at SEC] [--retitle]
"""
import argparse, json, os, re, shutil, subprocess, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import recap
from recap import run, log, esc, ass_header, media_info, best_frame, load_brand, YELLOW, HOOK_SEC

TOOLS = os.path.join(HERE, "tools")
PY = os.path.join(TOOLS, "rembg_venv", "bin", "python")
ESRGAN = os.path.join(TOOLS, "resrgan", "realesrgan-ncnn-vulkan")
W, H = 1920, 1080
VF = "crop=iw*0.88:trunc(ih*0.74/2)*2:iw*0.01:ih*0.03"     # same crop as --rethumb: no burned-in subs/logo

def split_lines(title):
    if "|" in title:
        return [x.strip() for x in title.split("|") if x.strip()]
    words = title.split()
    if len(words) < 2:
        return [title]
    n = 2 if len(title) <= 26 or len(words) < 3 else 3
    def ln(ws): return len(" ".join(ws))
    if n == 2:
        cuts = [(i,) for i in range(1, len(words))]
    else:
        cuts = [(i, j) for i in range(1, len(words) - 1) for j in range(i + 1, len(words))]
    def parts(c):
        b = (0,) + c + (len(words),)
        return [words[b[k]:b[k + 1]] for k in range(len(b) - 1)]
    best = min(cuts, key=lambda c: max(ln(p) for p in parts(c)))
    return [" ".join(p) for p in parts(best)]

def bars_crop(vid, t):
    """Letterbox-free crop filter (cropdetect) for the picture around t, '' when there are no bars."""
    r = subprocess.run(["ffmpeg", "-v", "info", "-ss", f"{max(t - 1, 0):.2f}", "-i", vid, "-t", "2", "-vf",
                        "cropdetect=limit=30:round=2", "-f", "null", "-"], capture_output=True, text=True)
    m = re.findall(r"crop=(\d+):(\d+):(\d+):(\d+)", r.stderr)
    if not m:
        return ""
    w, h, x, y = m[-1]
    if int(h) >= media_info(vid)["h"] - 4:
        return ""
    return f"crop={w}:{h}:{x}:{y},"

def extract(vid, t, out, crop=None):
    run(["ffmpeg", "-y", "-v", "error", "-ss", f"{t:.2f}", "-i", vid, "-frames:v", "1", "-vf",
         f"{bars_crop(vid, t) if crop is None else crop}{VF},scale={W}:{H}:force_original_aspect_ratio=increase:flags=lanczos,crop={W}:{H},"
         "hqdn3d=1.5:1.5:5:5,unsharp=5:5:0.7:5:5:0", out])

def pick_frame(vid, wd, at, n=14):
    """The frame with the clearest face (tools/pick.py) among n random ones of the story part; --at forces a time."""
    import random
    from concurrent.futures import ThreadPoolExecutor
    dur = media_info(vid)["dur"]
    hi = max(dur - HOOK_SEC - 1, 1.0)
    if at > 0:
        t = max(0.0, min(at, hi))
        out = os.path.join(wd, "frame.png")
        extract(vid, t, out)
        return out, t
    lo = min(dur * 0.08, hi)
    ts = sorted(random.uniform(lo, min(dur * 0.9, hi)) for _ in range(n))
    paths = [os.path.join(wd, f"cand_{i}.png") for i in range(len(ts))]
    with ThreadPoolExecutor(4) as ex:
        list(ex.map(lambda a: extract(vid, a[0], a[1]), zip(ts, paths)))
    r = subprocess.run([PY, os.path.join(TOOLS, "pick.py"), *paths], capture_output=True, text=True)
    best = r.stdout.strip().splitlines()[-1] if r.returncode == 0 and r.stdout.strip() else paths[0]
    log("frame scores: " + r.stderr.strip()[:400])
    return best, ts[paths.index(best)]

def sharpen_frame(vid, t, out, wd, crop=None):
    """Chosen frame again at native resolution -> Real-ESRGAN x4 -> 1920x1080 cover crop (a much cleaner face
    than a plain 2.4x lanczos stretch). Falls back to the plain extract when the GPU upscaler is missing."""
    tag = os.path.splitext(os.path.basename(out))[0]
    raw = os.path.join(wd, f"{tag}_native.png")
    run(["ffmpeg", "-y", "-v", "error", "-ss", f"{t:.2f}", "-i", vid, "-frames:v", "1", "-vf",
         f"{bars_crop(vid, t) if crop is None else crop}{VF}", raw])
    up = os.path.join(wd, f"{tag}_x4.png")
    u = subprocess.run([ESRGAN, "-i", raw, "-o", up, "-n", "realesrgan-x4plus", "-s", "4"], capture_output=True)
    if u.returncode != 0 or not os.path.exists(up):
        return
    run(["ffmpeg", "-y", "-v", "error", "-i", up, "-vf",
         f"scale={W}:{H}:force_original_aspect_ratio=increase:flags=lanczos,crop={W}:{H}", out])

def find_cast(vid, wd, at=0.0, n=36, maxn=3):
    """Main characters: n frames across the story part -> faces told apart by SFace (tools/cast.py) -> the 2-3 people
    who appear most, each with its best portrait. Returns [{frame, box, t}] (frames re-made with Real-ESRGAN)."""
    from concurrent.futures import ThreadPoolExecutor
    dur = media_info(vid)["dur"]
    hi = max(dur - HOOK_SEC - 1, 1.0)
    lo = min(dur * 0.05, hi)
    top = min(dur * 0.95, hi)
    ts = [lo + (top - lo) * (i + 0.5) / n for i in range(n)]
    if at > 0:
        ts, n, maxn = [max(0.0, min(at, hi))], 1, 1
    crop = bars_crop(vid, dur / 2)
    paths = [os.path.join(wd, f"cast_{i}.png") for i in range(n)]
    with ThreadPoolExecutor(4) as ex:
        list(ex.map(lambda a: extract(vid, a[0], a[1], crop), zip(ts, paths)))
    r = subprocess.run([PY, os.path.join(TOOLS, "cast.py"), *paths, "--max", str(maxn)], capture_output=True, text=True)
    log("cast: " + r.stderr.strip().splitlines()[-1][:200] if r.stderr.strip() else "cast: -")
    if r.returncode != 0 or not r.stdout.strip():
        return []
    found = json.loads(r.stdout.strip().splitlines()[-1])
    for i, c in enumerate(found):
        c["t"] = ts[c["t"]]
        sharp = os.path.join(wd, f"person_{i}.png")
        shutil.copy(c["frame"], sharp)
        sharpen_frame(vid, c["t"], sharp, wd, crop)
        c["frame"] = sharp
    if found:                                                              # GFPGAN face restoration on each portrait
        rj = os.path.join(wd, "restore.json")
        json.dump(found, open(rj, "w"))
        r = subprocess.run([PY, os.path.join(TOOLS, "restore.py"), rj], capture_output=True, text=True)
        log("restore: " + (" ".join(l.split()[0] for l in r.stderr.strip().splitlines()[-3:]) or "-"))
    return found

def title_overlay(comp, title, brand, out, wd):
    lines = split_lines(title)
    longest = max((len(x) for x in lines), default=1)
    fs = int(min(150, 0.52 * W / (0.265 * max(longest, 1))))
    ass = os.path.join(wd, "ai_thumb.ass")
    WHITE = "&H00FFFFFF"
    st = [f"Style: T,Noto Sans Myanmar Black,{fs},{WHITE},&H000000FF,&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,"
          f"9,5,6,60,70,60,1\n",
          "Style: B,Noto Sans Black,40,&H00FFFFFF,&H000000FF,&H001E1EC8,&H00000000,-1,0,0,0,100,100,6,0,3,14,0,9,"
          "50,50,44,1\n"]
    body = ""
    for i, ln in enumerate(lines):
        col = YELLOW if i == len(lines) - 1 else WHITE
        body += ("\\N" if i else "") + f"{{\\c{col}&}}{ln}"
    with open(ass, "w") as f:
        glow = "\\N".join(ln for ln in lines)
        f.write(ass_header(W, H, st) +
                f"Dialogue: 0,0:00:00.00,0:00:10.00,T,,0,0,0,,{{\\blur16\\bord20\\1a&HFF&\\3c&H0090FF&\\3a&H60&\\shad0}}{glow}\n"
                f"Dialogue: 1,0:00:00.00,0:00:10.00,T,,0,0,0,,{{\\blur1.2}}{body}\n"
                f"Dialogue: 1,0:00:00.00,0:00:10.00,B,,0,0,0,,RECAP\n")
    grad = ("color=s=%dx%d:d=1,format=yuva420p,geq=lum='0':cb='128':cr='128':"
            "a='clip(215*pow(clip((X/W-0.38)/0.62,0,1),1.1),0,215)'[g]" % (W, H))
    inputs, graph = ["-i", comp], [grad, "[0:v]format=yuv420p[bg];[bg][g]overlay=format=auto,"
                                        f"drawbox=x=iw-14:w=14:h=ih:color=0xFFC800@1:t=fill,subtitles='{esc(ass)}'[t]"]
    last = "[t]"
    if brand["logo"]:
        inputs += ["-i", brand["logo"]]
        lw = int(W * 0.105)
        graph.append(f"[1:v]scale={lw}:-1[lg];[t][lg]overlay=W-w-60:H-h-44[t2]")
        last = "[t2]"
    run(["ffmpeg", "-y", "-v", "error", *inputs, "-filter_complex", ";".join(graph),
         "-map", last, "-frames:v", "1", "-q:v", "2", out])

def options(d, title, wd, force=False):
    """3-5 thumbnail headlines (best first) from the two-model debate, cached in <dir>/thumb_options.json."""
    op = os.path.join(d, "thumb_options.json")
    if os.path.exists(op) and not force:
        try:
            o = json.load(open(op, encoding="utf-8"))
            if o:
                return o
        except Exception:
            pass
    sp = os.path.join(d, "recap.txt")
    if not os.path.exists(sp):
        return [title] if title else []
    import headline as hl
    rd = lambda f: open(os.path.join(d, f), encoding="utf-8").read() if os.path.exists(os.path.join(d, f)) else ""
    import collections, re
    en = rd("story_en.txt")
    cnt = collections.Counter(re.findall(r"(?<![.!?\"] )(?<!^)\b([A-Z][a-z]{2,})\b", en))
    stop = {"The", "And", "But", "Then", "When", "She", "His", "Her", "They", "This", "That", "With", "After", "Seven", "Star"}
    names = [w for w, n in cnt.most_common(8) if n >= 3 and w not in stop][:4]
    try:
        o = hl.debate(rd("recap.txt"), en, title, names, wd, os.path.join(d, "thumb_debate.txt"))
    except Exception as e:
        log(f"headline debate failed ({e}) - keeping the title")
        return [title] if title else []
    json.dump(o, open(op, "w", encoding="utf-8"), ensure_ascii=False)
    return o

def headline(d, title, wd, force):
    """The chosen headline (<dir>/thumb_title.txt); else the debate's best option."""
    hp = os.path.join(d, "thumb_title.txt")
    if os.path.exists(hp) and not force:
        t = open(hp, encoding="utf-8").read().strip()
        if t:
            return t
    o = options(d, title, wd, force)
    t = o[0] if o else title
    open(hp, "w", encoding="utf-8").write(t)
    return t

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("jobdir")
    ap.add_argument("--at", type=float, default=0.0)
    ap.add_argument("--retitle", action="store_true", help="write a new thumbnail headline even if one exists")
    ap.add_argument("--options", action="store_true", help="only write 3-5 headline options (thumb_options.json), no image")
    ap.add_argument("--title", default="", help="use exactly this headline (line1 | line2 | line3)")
    ap.add_argument("--frame", default="", help="use this image as the character frame instead of picking one")
    a = ap.parse_args()
    d = a.jobdir
    vid = next((os.path.join(d, f) for f in ("recap_hd.mp4", "recap.mp4") if os.path.exists(os.path.join(d, f))), None)
    if not vid and not a.frame:
        sys.exit(f"no recap video in {d}")
    tp = os.path.join(d, "title.txt")
    title = open(tp, encoding="utf-8").read().strip() if os.path.exists(tp) else ""
    if not os.path.exists(PY):
        sys.exit("tools/rembg_venv missing - AI thumbnail not installed")
    wd = tempfile.mkdtemp(prefix="aithumb_")
    try:
        if a.options:
            o = options(d, title, wd, a.retitle)
            print("OPTIONS " + str(len(o)), flush=True)
            return
        if a.title.strip():
            title = a.title.strip()
            open(os.path.join(d, "thumb_title.txt"), "w", encoding="utf-8").write(title)
            import headline as hl
            hl.record_pick(title)
        else:
            title = headline(d, title, wd, a.retitle)
        cast = [] if a.frame else find_cast(vid, wd, a.at)
        cmd = [PY, os.path.join(TOOLS, "compose.py"), "--out", os.path.join(wd, "comp.png")]
        if cast:
            cp = os.path.join(wd, "cast.json")
            json.dump(cast, open(cp, "w"))
            cmd += ["--cast", cp]
            t = cast[0]["t"]
            log(f"{len(cast)} main character(s) on the poster")
        else:
            if a.frame:
                frame, t = a.frame, 0.0
            else:
                frame, t = pick_frame(vid, wd, a.at)
                sharpen_frame(vid, t, frame, wd)
            log("no clear main character - whole-frame poster")
            cmd += ["--frame", frame]
        comp = os.path.join(wd, "comp.png")
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode != 0:
            sys.exit("compose failed: " + r.stderr.strip()[-300:])
        log("compose: " + " | ".join(r.stdout.strip().splitlines())[:200])
        out = os.path.join(d, "thumbnail_ai.jpg")
        title_overlay(comp, title, load_brand(), out, wd)
        print(f"THUMBNAIL {out} at {t:.0f}s", flush=True)
    finally:
        shutil.rmtree(wd, ignore_errors=True)

if __name__ == "__main__":
    main()
