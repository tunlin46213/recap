"""Thumbnail compositor (runs in tools/rembg_venv): 1-3 main characters as face-centred slanted panels with a gold
seam, embers, grade and vignette; the right side is left dark for the title. No face -> graded whole-frame poster.

usage: compose.py --cast CAST.json --out OUT.png     |     compose.py --frame F.png --out OUT.png
"""
import argparse, json, os, sys
import numpy as np
from PIL import Image, ImageFilter, ImageEnhance, ImageChops

W, H = 1920, 1080

def cover(im, w=W, h=H):
    s = max(w / im.width, h / im.height)
    im = im.resize((round(im.width * s), round(im.height * s)), Image.LANCZOS)
    x, y = (im.width - w) // 2, (im.height - h) // 2
    return im.crop((x, y, x + w, y + h))

def embers(rng=None):
    """Drifting sparks on black (add over the picture)."""
    rng = rng or np.random.default_rng(7)
    glow = Image.new("RGB", (W, H), (0, 0, 0))
    from PIL import ImageDraw
    for layer, (n, rmin, rmax, blur, k) in enumerate([(70, 1.2, 3.2, 0.8, 1.0), (28, 3, 7, 2.6, 0.8), (10, 8, 16, 6, 0.6)]):
        L = Image.new("RGB", (W, H), (0, 0, 0))
        d = ImageDraw.Draw(L)
        for _ in range(n):                                                     # embers rise toward the upper right
            cx = rng.uniform(W * 0.2, W * 0.98); cy = rng.uniform(H * 0.05, H * 0.98)
            r = rng.uniform(rmin, rmax)
            c = np.array([255, rng.uniform(110, 190), rng.uniform(20, 60)]) * k * rng.uniform(0.5, 1)
            d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=tuple(int(v) for v in c))
        glow = ImageChops.add(glow, L.filter(ImageFilter.GaussianBlur(blur)))
    return glow

def local_bg(frame, side="left"):
    """Cinematic backdrop built from the frame itself: dark blurred scene, warm light pool and shafts behind
    the subject, teal/orange grade, drifting embers."""
    rng = np.random.default_rng(7)
    bg = cover(frame).filter(ImageFilter.GaussianBlur(40))
    a = np.array(ImageEnhance.Brightness(bg).enhance(0.55)).astype(np.float32)
    y, x = np.ogrid[:H, :W]
    px = 0.30 if side == "left" else 0.70
    spot = np.exp(-(((x - W * (px + 0.12)) / (W * 0.40)) ** 2 + ((y - H * 0.50) / (H * 0.62)) ** 2))
    a += spot[..., None] * np.array([165, 70, 18], np.float32)
    rim = np.exp(-(((x - W * (px + 0.02)) / (W * 0.16)) ** 2 + ((y - H * 0.42) / (H * 0.5)) ** 2))
    a += rim[..., None] * np.array([40, 30, 20], np.float32)
    a += (1 - y / H)[..., None] * np.array([0, 12, 26], np.float32)          # cool top
    ang = (x - W * (px + 0.1)) / W + (y - H * 0.1) / H * 0.55                 # diagonal light shafts
    shafts = np.clip(np.sin(ang * 38) * 0.5 + 0.5, 0, 1) ** 6 * np.exp(-((x - W * (px + 0.12)) / (W * 0.5)) ** 2)
    a += (shafts * (1 - y / H * 0.6))[..., None] * np.array([55, 28, 8], np.float32)
    out = Image.fromarray(np.clip(a, 0, 255).astype(np.uint8)).convert("RGB")

    out = ImageChops.add(out, embers(rng))
    return out

def grade(im):
    """Teal shadows / warm highlights, a little contrast, then fine film grain."""
    a = np.array(im).astype(np.float32) / 255
    lum = a.mean(axis=2, keepdims=True)
    a = a + (1 - lum) * np.array([-0.02, 0.012, 0.035]) + lum * np.array([0.035, 0.008, -0.03])
    a = np.clip((a - 0.5) * 1.08 + 0.5, 0, 1)
    a += np.random.default_rng(3).normal(0, 0.012, a.shape[:2])[..., None]
    return Image.fromarray((np.clip(a, 0, 1) * 255).astype(np.uint8))

def vignette(im, strength=0.55):
    y, x = np.ogrid[:H, :W]
    d = np.sqrt(((x - W / 2) / (W / 2)) ** 2 + ((y - H / 2) / (H / 2)) ** 2)
    k = 1 - strength * np.clip(d - 0.35, 0, 1) ** 1.4
    return Image.fromarray(np.clip(np.array(im).astype(np.float32) * k[..., None], 0, 255).astype(np.uint8))

def panel_poster(cast, out):
    """No cut-outs: each character's own frame, face-centred, as a slanted panel feathered into its neighbour,
    over a graded backdrop with embers. Robust on dark/low-quality footage where background removal fails."""
    from PIL import ImageDraw
    n = len(cast)
    A = 1330                                                              # width of the character area (title is right)
    spans = {1: [(0, A)], 2: [(0, 840), (640, A)], 3: [(330, 1010), (0, 470), (870, A)]}[n]   # main first
    fh_t = {1: 0.46, 2: 0.42, 3: 0.40}[n]
    skew, f, pad = 0.16, 120.0, 100
    xs = np.arange(W, dtype=np.float32)[None, :]
    ys = np.arange(H, dtype=np.float32)[:, None]
    xp = xs + skew * (ys - H / 2)
    canvas = ImageEnhance.Brightness(local_bg(Image.open(cast[0]["frame"]).convert("RGB"), "left")).enhance(0.6)
    for i in reversed(range(n)):                                          # back to front: the main one last
        x0, x1 = spans[i]
        e0, e1 = max(x0 - pad, 0), min(x1 + pad, W)
        x, y, w, h = [float(v) for v in cast[i]["box"]]
        fr = Image.open(cast[i]["frame"]).convert("RGB")
        s = max(fh_t * H * (1.0 if i == 0 else 0.92) / h, 1.0)
        cw, ch = (e1 - e0) / s, H / s
        tx = (0.5 * (x0 + x1) if n > 1 else 0.40 * A) - e0                 # where the face should land inside the panel
        cx0 = x + w / 2 - tx / s
        cy0 = min(max(y + h / 2 - 0.40 * ch, 0), H - ch)
        offL = offR = 0                                                    # face near the frame edge: shift the panel, backdrop shows through
        if cx0 < 0:
            offL, cx0 = int(-cx0 * s), 0.0
        if cx0 + cw > W:
            offR = int((cx0 + cw - W) * s)
        sw = (e1 - e0) - offL - offR
        pan = fr.crop((int(cx0), int(cy0), int(cx0 + sw / s), int(cy0 + ch))).resize((sw, H), Image.LANCZOS)
        pan = ImageEnhance.Contrast(pan).enhance(1.08)
        if i > 0:
            pan = Image.blend(ImageEnhance.Brightness(pan).enhance(0.8), Image.new("RGB", pan.size, (20, 40, 70)), 0.12)
        full = Image.new("RGB", (W, H))
        full.paste(pan, (e0 + offL, 0))
        l0, r1 = max(x0, e0 + offL if offL else x0), min(x1, e1 - offR if offR else x1)
        lo = 1.0 if (x0 <= 0 and not offL) else np.clip((xp - l0) / f, 0, 1)
        hi = np.clip((r1 - xp) / (220.0 if x1 >= A else f), 0, 1)
        m = np.broadcast_to(lo * hi, (H, W))
        canvas = Image.composite(full, canvas, Image.fromarray((m * 255).astype(np.uint8)))
    d = ImageDraw.Draw(canvas)
    for i in range(1, n):                                                 # gold seam in the middle of each overlap with the main panel
        xb = (max(spans[0][0], spans[i][0]) + min(spans[0][1], spans[i][1])) / 2
        d.line([(xb - skew * H / 2, 0), (xb + skew * H / 2, H)], fill=(255, 200, 0), width=5)
    canvas = ImageChops.add(canvas, embers().point(lambda v: int(v * 0.8)))
    grade(vignette(canvas, 0.5)).save(out)
    print("ok", out, "panels", n)

def frame_poster(frame, scx, scy, out, zoom=1.28):
    """Whole frame, zoomed so the subject sits left of the title area, with vignette, grade and embers."""
    f = cover(frame)
    cw, ch = W / zoom, H / zoom
    x0 = min(max(scx - 0.33 * cw, 0), W - cw)
    y0 = min(max(scy - 0.5 * ch, 0), H - ch)
    f = f.crop((int(x0), int(y0), int(x0 + cw), int(y0 + ch))).resize((W, H), Image.LANCZOS)
    f = ImageEnhance.Contrast(f).enhance(1.1)
    im = grade(vignette(f, 0.6))
    im.save(out)
    print("ok", out, "frame poster")

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--frame", help="fallback: no usable face, use the whole frame")
    ap.add_argument("--cast", help="JSON file: [{frame, box}] main characters, most important first")
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    cast = json.load(open(a.cast)) if a.cast else []
    if cast:
        return panel_poster(cast[:3], a.out)
    if not a.frame:
        sys.exit("need --frame or --cast")
    frame_poster(Image.open(a.frame).convert("RGB"), 0.45 * W, 0.5 * H, a.out, 1.12)

if __name__ == "__main__":
    main()
