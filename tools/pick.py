"""Pick the best character frame (runs in tools/rembg_venv): a clear, sharp, reasonably large face (YuNet).

usage: pick.py FRAME1 FRAME2 ...   -> prints the best path (falls back to the sharpest frame if no face is found)
"""
import os, sys
import cv2

MODEL = os.path.join(os.path.dirname(os.path.abspath(__file__)), "yunet.onnx")
SW, SH = 960, 540

def faces_of(im, det):
    det.setInputSize((SW, SH))
    _, faces = det.detect(im)
    out = []
    for f in (faces if faces is not None else []):
        x, y, w, h, conf = f[0], f[1], f[2], f[3], f[-1]
        rel = h / SH
        if conf < 0.8 or rel < 0.14 or rel > 0.65:
            continue
        cx = (x + w / 2) / SW
        room = min(1.0, max(y, 0) / (0.45 * h))          # head-top room above the face box: 0 = hair cut off by the frame
        out.append((conf * min(rel / 0.3, 1.0) * (1.0 - abs(cx - 0.5) * 0.6) * (0.35 + 0.65 * room), (x, y, w, h)))
    return out

def score(path, det):
    im = cv2.resize(cv2.imread(path), (SW, SH))
    sharp = cv2.Laplacian(cv2.cvtColor(im, cv2.COLOR_BGR2GRAY), cv2.CV_64F).var()
    fs = faces_of(im, det)
    return (max(fs)[0] if fs else 0.0), sharp, (max(fs)[1] if fs else None)

def face_covered(path, box):
    """Share of the face box that the background remover keeps (a hat or a prop alone would score ~0)."""
    import numpy as np, rembg
    from PIL import Image
    global _session
    if _session is None:
        _session = rembg.new_session("isnet-general-use")
    im = Image.open(path).convert("RGB").resize((SW, SH))
    al = np.array(rembg.remove(im, session=_session).split()[-1]) > 100
    x, y, w, h = [int(v) for v in box]
    reg = al[max(y, 0):y + h, max(x, 0):x + w]
    ys, xs = np.nonzero(al)
    fill = al.sum() / max((ys.max() - ys.min() + 1) * (xs.max() - xs.min() + 1), 1) if ys.size else 1.0
    if fill > 0.72:       # blobby/rectangular cut-out: dark hair or clothes merged with the background
        return 0.0
    return float(reg.mean()) if reg.size else 0.0

_session = None

def main():
    det = cv2.FaceDetectorYN.create(MODEL, "", (SW, SH), 0.8)
    rows = [(p, *score(p, det)) for p in sys.argv[1:]]
    with_face = sorted([r for r in rows if r[1] > 0], key=lambda r: -(r[1] * r[2]))
    best = None
    for r in with_face[:5]:
        cov = face_covered(r[0], r[3])
        print(f"{os.path.basename(r[0])} cover={cov:.2f}", file=sys.stderr)
        if cov >= 0.75:
            best = r
            break
    if best is None:
        best = with_face[0] if with_face else max(rows, key=lambda r: r[2])
    print(best[0])
    print(" ".join(f"{os.path.basename(p)}:f={f:.2f},s={s:.0f}" for p, f, s, _ in rows), file=sys.stderr)

if __name__ == "__main__":
    main()
