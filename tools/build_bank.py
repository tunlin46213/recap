"""Build style_bank/bank.jsonl: short verbatim excerpts of human Burmese recap narration (style reference only).

usage: python3 tools/build_bank.py            (adds videos not yet in the bank)
Audio snippets are downloaded to a temp dir, transcribed by Gemini (audio input), then deleted; only the text is kept.
"""
import base64, json, os, subprocess, sys, tempfile, urllib.request, urllib.error
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
from recap import gemini_keys, log

BANK = os.path.join(ROOT, "style_bank", "bank.jsonl")
YT = os.path.join(ROOT, ".venv", "bin", "yt-dlp")
# (video id, channel) - narrated Burmese recaps with 800K+ views; snippets: the hook (0:05-1:15) and the body (5:00-6:15)
VIDEOS = [("fAyS7ETUeC4", "AHP Recap"), ("03Py8M7wvbY", "Kyaw Zin Recaps"), ("E3Z9x712X20", "Deywa Studio 2"),
          ("uYXRjjK6Fs0", "Recappian Myanmar 2.0"), ("E7edqsMioaI", "Recappian Myanmar 2.0"),
          ("4DmPwxgM--k", "Story Essence"), ("3sXNbBKdbzE", "Zat Eain Movie Recap"), ("OZUWHpMxjJI", "Zat Eain Movie Recap"),
          ("Hwd1edYW2kk", "Burmese Top Movie"), ("QbaZC_IOnLA", "Trillion Recap"), ("lzTSlzHgvMk", "Series4u"),
          ("94OoW2BmZA4", "top recap"), ("c4OuczZ-Jpo", "top recap")]
SECTIONS = {"hook": (5, 80), "body": (300, 375)}
PROMPT = ("This audio is a Burmese YouTube movie-recap narrator. Transcribe ONLY the narrator's speech, verbatim, in Burmese "
          "script exactly as spoken (keep colloquial particles and sentence endings; do not correct, translate or summarise). "
          "End each sentence with ။. Ignore music and film dialogue. Also give a one-sentence English gist and the genre "
          "(one of: crime-action, romance-drama, wuxia-fantasy, horror-thriller, comedy, scifi, animation-family). "
          'Reply JSON only: {"text": "...", "gist": "...", "genre": "..."}')

def gemini_audio(path):
    data = base64.b64encode(open(path, "rb").read()).decode()
    body = json.dumps({"contents": [{"parts": [{"inline_data": {"mime_type": "audio/mpeg", "data": data}}, {"text": PROMPT}]}],
                       "generationConfig": {"temperature": 0.0, "maxOutputTokens": 8000, "responseMimeType": "application/json"}}).encode()
    last = ""
    for model in ("gemini-flash-latest", "gemini-3-flash-preview", "gemini-2.5-flash"):
        for key in gemini_keys():
            req = urllib.request.Request(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}",
                                         body, {"Content-Type": "application/json"})
            try:
                j = json.load(urllib.request.urlopen(req, timeout=180))
                return json.loads("".join(p.get("text", "") for p in j["candidates"][0]["content"]["parts"]))
            except urllib.error.HTTPError as e:
                last = f"{model} HTTP {e.code}"
            except Exception as e:
                last = f"{model} {e}"
    raise RuntimeError(last)

def main():
    os.makedirs(os.path.dirname(BANK), exist_ok=True)
    have = set()
    if os.path.exists(BANK):
        have = {(r["vid"], r["kind"]) for r in map(json.loads, open(BANK, encoding="utf-8")) if r.get("vid")}
    wd = tempfile.mkdtemp(prefix="bank_")
    for vid, ch in VIDEOS:
        for kind, (a, b) in SECTIONS.items():
            if (vid, kind) in have:
                continue
            out = os.path.join(wd, f"{vid}_{kind}.mp3")
            r = subprocess.run([YT, "-q", "--no-warnings", "-f", "bestaudio", "--download-sections", f"*{a}-{b}", "--force-keyframes-at-cuts",
                                "-x", "--audio-format", "mp3", "--audio-quality", "5", "-o", out[:-4] + ".%(ext)s",
                                f"https://www.youtube.com/watch?v={vid}"], capture_output=True, text=True, timeout=300)
            if not os.path.exists(out):
                log(f"{vid} {kind}: download failed ({(r.stderr or '')[-120:].strip()})")
                continue
            try:
                j = gemini_audio(out)
            except Exception as e:
                log(f"{vid} {kind}: transcription failed ({e})")
                continue
            finally:
                os.remove(out)
            text = str(j.get("text", "")).strip()
            if len(text) < 80:
                log(f"{vid} {kind}: too short, skipped")
                continue
            with open(BANK, "a", encoding="utf-8") as f:
                f.write(json.dumps({"vid": vid, "channel": ch, "kind": kind, "genre": j.get("genre", ""),
                                    "gist": j.get("gist", ""), "text": text}, ensure_ascii=False) + "\n")
            log(f"{vid} {kind}: {len(text)} chars [{j.get('genre')}]")

if __name__ == "__main__":
    main()
