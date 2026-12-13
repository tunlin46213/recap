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
_argv = sys.argv[1:]
sys.argv = [sys.argv[0]]                      # recap.py parses argv at import time
import recap                                   # noqa: E402

BANK = os.path.join(HERE, "style_bank", "bank.jsonl")
EMB = os.path.join(HERE, "style_bank", "emb.json")
HOOK_CHARS, BODY_CHARS, MIN_CHARS = 1500, 1500, 300
WINDOW = 260          # seconds of audio transcribed per excerpt: ~3500 chars, far more than we keep


def rows():
    try:
        return [json.loads(l) for l in open(BANK, encoding="utf-8") if l.strip()]
    except FileNotFoundError:
        return []


def video_id(url):
    m = re.search(r"(?:v=|youtu\.be/|/shorts/|/embed/)([\w-]{6,})", url)
    return m.group(1) if m else re.sub(r"\W+", "", url)[-11:]


def captions(url, lang, workdir):
    """The channel's own narration as text, from YouTube's captions (manual first, then auto).
    Whisper mis-transcribes Khmer badly, and captions are exact for every language, so try these first."""
    base = os.path.join(workdir, "sub")
    subprocess.run([os.path.join(HERE, ".venv", "bin", "yt-dlp"), "--no-warnings", "--skip-download",
                    "--write-subs", "--write-auto-subs", "--sub-lang", lang, "--sub-format", "vtt",
                    "-o", base, url], capture_output=True, text=True)
    got = [f for f in os.listdir(workdir) if f.endswith(".vtt")]
    if not got:
        return []
    out, seen = [], ""
    for raw in open(os.path.join(workdir, got[0]), encoding="utf-8"):
        line = re.sub(r"<[^>]+>", "", raw).strip()
        if not line or "-->" in line or line.startswith(("WEBVTT", "Kind:", "Language:")) or line.isdigit():
            continue
        if line != seen:                      # rolling auto-captions repeat the previous line
            out.append(line)
            seen = line
    return out

def fetch_audio(url, workdir):
    """Download one video's audio as 16 kHz mono mp3. Returns (path, duration) or ("", 0)."""
    out = os.path.join(workdir, "a.%(ext)s")
    r = subprocess.run([os.path.join(HERE, ".venv", "bin", "yt-dlp"), "--no-playlist", "-f", "bestaudio",
                        "-x", "--audio-format", "mp3", "--audio-quality", "9",
                        "--postprocessor-args", "-ac 1 -ar 16000", "-o", out, url],
                       capture_output=True, text=True)
    got = [f for f in os.listdir(workdir) if f.endswith(".mp3")]
    if r.returncode != 0 or not got:
        print(f"  download failed: {(r.stderr or '')[-200:]}")
        return "", 0
    path = os.path.join(workdir, got[0])
    return path, recap.media_info(path)["dur"]

def transcribe_window(audio, start, workdir, tag):
    """Transcribe WINDOW seconds from `start`: enough for one excerpt, a fraction of the whole video."""
    cut = os.path.join(workdir, f"w{tag}.mp3")
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{start:.0f}", "-t", str(WINDOW),
                    "-i", audio, "-c", "copy", cut], capture_output=True)
    if not os.path.exists(cut):
        return ""
    data = recap._groq_call(cut, "")
    return (data or {}).get("text", "").strip()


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
        lines = captions(url, lang, wd)
        if lines:
            text = " ".join(lines)
            mid = max(len(text) // 2 - BODY_CHARS // 2, HOOK_CHARS)
            hook, body = text[:HOOK_CHARS], text[mid:mid + BODY_CHARS]
            dur = 0.0
            print(f"  captions: {len(text)} chars")
        else:
            audio, dur = fetch_audio(url, wd)
            if not audio:
                return []
            print("  no captions — transcribing the audio instead")
            hook = transcribe_window(audio, 0, wd, "h")
            body = transcribe_window(audio, max(dur / 2 - WINDOW / 2, WINDOW), wd, "b") if dur > WINDOW * 2.5 else ""
        gist, genre = gist_and_genre(hook + "\n" + body, lang_name)
    cuts = [("hook", hook[:HOOK_CHARS]), ("body", body[:BODY_CHARS])]
    new = [{"vid": vid, "channel": channel, "kind": k, "genre": genre, "gist": gist,
            "lang": lang, "text": t.strip()}
           for k, t in cuts if len(t.strip()) >= MIN_CHARS]
    print(f"  {vid}: +{len(new)} excerpt(s), genre={genre or '?'}")
    return new


def main():
    ap = argparse.ArgumentParser(description="Add recap-channel narration to the style bank")
    ap.add_argument("urls", nargs="*", help="video URLs of real recap channels in that language")
    ap.add_argument("--lang", default="my", choices=sorted(recap.LANGS), help="language of the narration")
    ap.add_argument("--channel", default="", help="channel name (kept so one channel cannot dominate the examples)")
    ap.add_argument("--list", action="store_true", help="show what the bank holds and exit")
    a = ap.parse_args(_argv)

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
