"""Find the main characters of a film from sampled frames (runs in tools/rembg_venv).

usage: cast.py FRAME1 FRAME2 ... [--max 3]   (frames are 1920x1080)
Faces are detected (YuNet) and told apart (SFace embeddings), grouped into people, and the most frequent people are
returned with their best portrait frame. Prints JSON: [{"count": n, "frame": path, "box": [x,y,w,h], "t": index}, ...]
box is in 1920x1080 coordinates. Each portrait is the clearest, largest, sharpest face of that person (head top inside the frame preferred).
"""
import argparse, json, os, sys
import cv2, numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
SW, SH = 960, 540
JOIN = 0.34

def load(paths):
    det = cv2.FaceDetectorYN.create(os.path.join(HERE, "yunet.onnx"), "", (SW, SH), 0.85)
    rec = cv2.FaceRecognizerSF.create(os.path.join(HERE, "sface.onnx"), "")
    faces = []
    for i, p in enumerate(paths):
        im = cv2.resize(cv2.imread(p), (SW, SH))
        gray = cv2.cvtColor(im, cv2.COLOR_BGR2GRAY)
        det.setInputSize((SW, SH))
        _, fs = det.detect(im)
        for f in (fs if fs is not None else []):
            x, y, w, h = [float(v) for v in f[:4]]
            rel = h / SH
            if rel < 0.10 or rel > 0.7:
                continue
            feat = rec.feature(rec.alignCrop(im, f))[0]
            feat = feat / (np.linalg.norm(feat) + 1e-9)
            x0, y0 = int(max(x, 0)), int(max(y, 0))
            crop = gray[y0:int(y + h), x0:int(x + w)]
            sharp = cv2.Laplacian(crop, cv2.CV_64F).var() if crop.size else 0.0
            room = min(1.0, max(y, 0) / (0.45 * h))
            size = min(rel / 0.28, 1.0) if rel <= 0.5 else max(0.3, 1 - (rel - 0.5) * 2)
            q = float(f[-1]) * size * (0.35 + 0.65 * room) * (1 - abs((x + w / 2) / SW - 0.5) * 0.3) * np.sqrt(min(sharp, 400) + 20)
            faces.append({"i": i, "box": [x, y, w, h], "feat": feat, "q": q, "rel": rel})
    return faces

def cluster(faces):
    cl = []
    for f in sorted(faces, key=lambda f: -f["q"]):
        best, bs = None, JOIN
        for c in cl:
            s = float(np.dot(c["cent"], f["feat"]))
            if s > bs:
                best, bs = c, s
        if best is None:
            cl.append({"mem": [f], "cent": f["feat"].copy()})
        else:
            best["mem"].append(f)
            m = np.mean([x["feat"] for x in best["mem"]], axis=0)
            best["cent"] = m / (np.linalg.norm(m) + 1e-9)
    for c in cl:
        c["frames"] = len({m["i"] for m in c["mem"]})
        c["big"] = sum(1 for m in c["mem"] if m["rel"] >= 0.16)
    return cl

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("frames", nargs="+")
    ap.add_argument("--max", type=int, default=3)
    a = ap.parse_args()
    faces = load(a.frames)
    cl = [c for c in cluster(faces) if c["big"] >= 1]
    cl.sort(key=lambda c: -(c["frames"] + 0.5 * c["big"]))
    top = cl[0]["frames"] if cl else 0
    out = []
    for c in cl:
        if len(out) >= a.max:
            break
        if out and c["frames"] < max(2, 0.25 * top):      # skip extras / one-frame passers-by
            continue
        pool = [m for m in c["mem"] if m["rel"] >= 0.16]
        roomy = [m for m in pool if m["box"][1] >= 0.25 * m["box"][3]]      # head top inside the frame
        m = max(roomy or pool, key=lambda m: m["q"])
        if out and m["q"] < 0.4 * out[0]["q"]:                              # blurry / dark extra: not worth a panel
            continue
        out.append({"count": c["frames"], "frame": a.frames[m["i"]], "t": m["i"], "q": float(m["q"]),
                    "box": [v * 2 for v in m["box"]]})
    print(json.dumps(out))
    print("people:", [(c["frames"], c["big"]) for c in cl][:6], file=sys.stderr)

if __name__ == "__main__":
    main()
