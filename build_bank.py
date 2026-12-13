#!/usr/bin/env python3
"""Add real recap-channel narration to style_bank/bank.jsonl, one language at a time.

    .venv/bin/python build_bank.py --lang en --channel "Movie Recaps" URL [URL ...]
    .venv/bin/python build_bank.py --list

Each video contributes up to two excerpts: a `hook` (the opening) and a `body` (the middle).
The excerpts are transcribed with Groq Whisper; Gemini writes the one-line English gist and the
genre that style_block() uses to pick the nearest examples for a new story.
"""
import argparse, collections, json, os, re, subprocess, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.argv = [sys.argv[0]]                      # recap.py parses argv at import time
import recap                                   # noqa: E402

BANK = os.path.join(HERE, "style_bank", "bank.jsonl")
EMB = os.path.join(HERE, "style_bank", "emb.json")
HOOK_CHARS, BODY_CHARS, MIN_CHARS = 1500, 1500, 300


def rows():
    try:
        return [json.loads(l) for l in open(BANK, encoding="utf-8") if l.strip()]
    except FileNotFoundError:
        return []


def video_id(url):
    m = re.search(r"(?:v=|youtu\.be/|/shorts/|/embed/)([\w-]{6,})", url)
    return m.group(1) if m else re.sub(r"\W+", "", url)[-11:]


def transcribe_url(url, workdir):
    """Download the audio of one video and return its transcript text."""
    out = os.path.join(workdir, "a.%(ext)s")
    r = subprocess.run([os.path.join(HERE, ".venv", "bin", "yt-dlp"), "--no-playlist", "-f", "bestaudio",
                        "-x", "--audio-format", "mp3", "--audio-quality", "9",
                        "--postprocessor-args", "-ac 1 -ar 16000", "-o", out, url],
                       capture_output=True, text=True)
    got = [f for f in os.listdir(workdir) if f.endswith(".mp3")]
    if r.returncode != 0 or not got:
        print(f"  download failed: {(r.stderr or '')[-200:]}")
        return ""
    timed, _ = recap.transcribe(os.path.join(workdir, got[0]), "")
    return recap.MARK_RE.sub("", timed).strip()


def gist_and_genre(text, lang_name):
    """One-line English summary + genre tag, used to match an excerpt to a new story."""
    prompt = (f"Below is a transcript excerpt of a {lang_name} movie-recap video. "
              'Reply with JSON only: {"gist": "<one English sentence: what happens in the story being '
              'recapped>", "genre": "<one of: crime-action, thriller, drama, romance, horror, '
              'sci-fi, fantasy, comedy, historical, war, mystery, survival>"}\n\n' + text[:4000])
    try:
        out = recap.gemini_text(prompt, tempfile.mkdtemp(prefix="bank_"), "gist", json_out=True)
        j = json.loads(re.search(r"\{.*\}", out, re.S).group(0))
        return j.get("gist", "").strip(), j.get("genre", "").strip()
    except Exception as e:
        print(f"  gist failed ({e}) — stored without one")
        return "", ""


def add(url, channel, lang, lang_name, have):
    vid = video_id(url)
    if any(r["vid"] == vid for r in have):
        print(f"  {vid}: already in the bank, skipped")
        return []
    with tempfile.TemporaryDirectory(prefix="bank_") as wd:
        text = transcribe_url(url, wd)
    if len(text) < MIN_CHARS * 2:
        print(f"  {vid}: transcript too short ({len(text)} chars), skipped")
        return []
    mid = max(len(text) // 2 - BODY_CHARS // 2, HOOK_CHARS)
    cuts = [("hook", text[:HOOK_CHARS]), ("body", text[mid:mid + BODY_CHARS])]
    gist, genre = gist_and_genre(text, lang_name)
    new = [{"vid": vid, "channel": channel, "kind": k, "genre": genre, "gist": gist,
            "lang": lang, "text": t.strip()}
           for k, t in cuts if len(t.strip()) >= MIN_CHARS]
    print(f"  {vid}: +{len(new)} excerpt(s), {len(text)} chars transcribed, genre={genre or '?'}")
    return new


def main():
    ap = argparse.ArgumentParser(description="Add recap-channel narration to the style bank")
    ap.add_argument("urls", nargs="*", help="video URLs of real recap channels in that language")
    ap.add_argument("--lang", default="my", choices=sorted(recap.LANGS), help="language of the narration")
    ap.add_argument("--channel", default="", help="channel name (kept so one channel cannot dominate the examples)")
    ap.add_argument("--list", action="store_true", help="show what the bank holds and exit")
    a = ap.parse_args()

    have = rows()
    if a.list or not a.urls:
        per = collections.Counter(r.get("lang", "my") for r in have)
        print(f"{len(have)} excerpts in {BANK}")
        for code in sorted(recap.LANGS):
            chans = {r["channel"] for r in have if r.get("lang", "my") == code}
            print(f"  {code} ({recap.LANGS[code]['label']}): {per.get(code, 0)} excerpts, {len(chans)} channel(s)"
                  + (f" — {', '.join(sorted(chans))}" if chans else ""))
        if not a.urls:
            print("\nAdd some:  build_bank.py --lang en --channel \"<name>\" <url> [<url> ...]")
        return
    if not a.channel:
        ap.error("--channel is required when adding (style_block picks one excerpt per channel)")

    added = []
    for url in a.urls:
        print(f"{url}")
        added += add(url, a.channel, a.lang, recap.LANGS[a.lang]["name"], have + added)
    if not added:
        print("nothing added")
        return
    os.makedirs(os.path.dirname(BANK), exist_ok=True)
    with open(BANK, "a", encoding="utf-8") as f:
        for r in added:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    print(f"added {len(added)} excerpt(s) for {a.lang}; bank now has {len(have) + len(added)}")


if __name__ == "__main__":
    main()
