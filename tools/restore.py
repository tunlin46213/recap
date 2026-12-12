"""Face restoration (runs in tools/rembg_venv): GFPGAN 1.4 (ONNX, CPU) on each cast portrait, blended back softly.

usage: restore.py CAST.json     (the list written by ai_thumb: [{frame, box:[x,y,w,h]}], frames are edited in place)
"""
import json, os, sys
import cv2, numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
TEMPLATE = np.array([[192.98, 239.95], [318.90, 240.19], [256.63, 314.01], [201.26, 371.41], [313.09, 371.15]], np.float32)
STRENGTH = 0.85

def iou(a, b):
    ax, ay, aw, ah = a; bx, by, bw, bh = b
    iw = max(0, min(ax + aw, bx + bw) - max(ax, bx)); ih = max(0, min(ay + ah, by + bh) - max(ay, by))
    return iw * ih / (aw * ah + bw * bh - iw * ih + 1e-9)

def restore(img, box, det, sess):
    h, w = img.shape[:2]
    det.setInputSize((w, h))
    _, fs = det.detect(img)
    if fs is None:
        return img, False
    f = max(fs, key=lambda f: iou(f[:4], box))
    if iou(f[:4], box) < 0.3:
        return img, False
    lm = f[4:14].reshape(5, 2).astype(np.float32)
    M, _ = cv2.estimateAffinePartial2D(lm, TEMPLATE, method=cv2.LMEDS)
    crop = cv2.warpAffine(img, M, (512, 512), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REFLECT)
    x = (crop[:, :, ::-1].astype(np.float32) / 255 - 0.5) / 0.5
    y = sess.run(None, {sess.get_inputs()[0].name: x.transpose(2, 0, 1)[None]})[0][0]
    out = ((y.transpose(1, 2, 0) * 0.5 + 0.5).clip(0, 1) * 255).astype(np.uint8)[:, :, ::-1]
    inv = cv2.invertAffineTransform(M)
    mask = np.zeros((512, 512), np.float32)
    cv2.ellipse(mask, (256, 280), (170, 215), 0, 0, 360, 1.0, -1)
    mask = cv2.GaussianBlur(mask, (0, 0), 28) * STRENGTH
    back = cv2.warpAffine(out, inv, (w, h), flags=cv2.INTER_CUBIC)
    m = cv2.warpAffine(mask, inv, (w, h))[..., None]
    return (img * (1 - m) + back * m).astype(np.uint8), True

def main():
    import onnxruntime as ort
    cast = json.load(open(sys.argv[1]))
    sess = ort.InferenceSession(os.path.join(HERE, "gfpgan_1.4.onnx"), providers=["CPUExecutionProvider"])
    det = cv2.FaceDetectorYN.create(os.path.join(HERE, "yunet.onnx"), "", (1920, 1080), 0.6)
    for c in cast:
        img = cv2.imread(c["frame"])
        new, ok = restore(img, c["box"], det, sess)
        if ok:
            cv2.imwrite(c["frame"], new)
        print("restored" if ok else "skipped", c["frame"], file=sys.stderr)

if __name__ == "__main__":
    main()
