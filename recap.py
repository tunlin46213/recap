#!/usr/bin/env python3
"""
Local RecapMaster-style pipeline (Linux, no server needed).

URL (YouTube / RedNote) or local video  ->  Burmese recap video

Stages:
  1. source      yt-dlp (YouTube) / page scrape (RedNote) / local file
  2. audio       ffmpeg -> small mono mp3 (keeps Groq under its 25MB limit)
  3. transcribe  Groq Whisper                         -> transcript.txt
  4. recap       FreeModel, two steps:
                   a) transcript -> faithful English retelling   -> story_en.txt
                   b) English    -> spoken-style Burmese script  -> recap.txt
                 (auto-continues when the model hits its output limit)
  5. voiceover   edge-tts my-MM per sentence, short pauses, loudness -16 LUFS,
                 subtitles split into short cues                 -> narration.mp3, recap.srt
  6. render      hook teaser + title card | story | outro card (brand/)
                 every sentence cut to its own scene (Whisper timestamps -> [m:ss] markers
                 kept through the LLM steps), 0.85-1.12x speed per clip,
                 watermark + original subtitles cropped off, 16:9 frame with a subtitle band,
                 ASS subtitles with highlighted names, original music/SFX under the voice
                 (speech removed, ducked), optional music bed (music/)
                                                  -> recap.mp4, thumbnail.jpg, title.txt
  Branding: brand/brand.json {"channel": "...", "outro_text": "...", "corner_logo": true},
            brand/logo.png (optional). Music: drop royalty-free tracks into music/.

Run:
  ./.venv/bin/python recap.py "https://youtu.be/XXXX"
  ./.venv/bin/python recap.py "http://xhslink.com/o/XXXX"          # RedNote: zh + crop automatic
  ./.venv/bin/python recap.py ./local.mp4 --female --max-mb 48      # Telegram-size output
"""
import contextlib, argparse, os, sys, subprocess, json, re, tempfile, shutil, asyncio, wave, time

# --- keys: environment first, then the git-ignored .api_keys.json next to this file ---
def _secret(name):
    if os.environ.get(name):
        return os.environ[name]
    try:
        return json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".api_keys.json"))).get(name, "")
    except Exception:
        return ""

GROQ_KEY = _secret("GROQ_API_KEY")
FM_KEY   = _secret("FREEMODEL_API_KEY")

GROQ_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
FM_URL   = "https://freemodel.in/v1/chat/completions"
FM_MODEL = "claude-haiku-5.5"
HERE     = os.path.dirname(os.path.abspath(__file__))
TTS_CHARS_PER_SEC = 15.0   # measured: Burmese edge-tts speaks ~15 chars/second

# ---------- output languages ----------
# cps = characters the TTS speaks per second, used to size each paragraph of the script.
LANGS = {
    "my": {"name": "Burmese", "label": "မြန်မာ", "cps": 15.0,
           "font": "Noto Sans Myanmar", "font_bold": "Noto Sans Myanmar Black",
           "edge": ("my-MM-ThihaNeural", "my-MM-NilarNeural"),
           "outro": "ကြိုက်ရင် Like နဲ့ Subscribe လေး လုပ်ပေးခဲ့ပါဦး",
           "fallback_title": "ရုပ်ရှင် ဇာတ်လမ်းအကျဉ်း",
           "end": "Every sentence ends with ။.",
           "spoken": "everyday spoken Burmese (no သည်/၏/၌/မည်/သော/နှင့်/ထို/၍)",
           "script_re": r"[\u1000-\u109F]", "sent_re": r"(?<=။)", "strip": "။", "clause_re": r"(?<=၊)",
           "ask_re": r"(လား|လဲ|ဘူးလား|ပါသလား)\s*[။?]?\s*$"},
    "km": {"name": "Khmer", "label": "ខ្មែរ", "cps": 13.0,
           "font": "Noto Sans Khmer", "font_bold": "Noto Sans Khmer Black",
           "edge": ("km-KH-PisethNeural", "km-KH-SreymomNeural"),
           "outro": "បើចូលចិត្ត សូមចុច Like និង Subscribe ផង",
           "fallback_title": "សេចក្តីសង្ខេបរឿង",
           "end": "Every sentence ends with the Khmer sign ។ (never the Burmese ။).",
           "spoken": "everyday spoken Khmer",
           "script_re": r"[\u1780-\u17FF]", "sent_re": r"(?<=[។.!?])\s*", "strip": "។", "clause_re": r"(?<=[,៖])\s*",
           "ask_re": r"(\?|ទេ|ឬ|អ្វី|នរណា|ហេតុអ្វី)\s*[។?]?\s*$"},
    "en": {"name": "English", "label": "English", "cps": 14.0,
           "font": "Noto Sans", "font_bold": "Noto Sans Bold",
           "edge": ("en-US-GuyNeural", "en-US-AriaNeural"),
           "outro": "If you enjoyed this, hit Like and Subscribe",
           "fallback_title": "Movie Recap",
           "end": "Every sentence ends with a full stop.",
           "spoken": "natural spoken English",
           "script_re": r"[A-Za-z]", "sent_re": r"(?<=[.!?])\s+", "strip": "", "clause_re": r"(?<=[,;:])\s+",
           "ask_re": r"\?\s*$"},
}
CPS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".voice_cps.json")

def record_cps(cps):
    """Remember how fast the voice really speaks, so the next script is sized for it."""
    try:
        d = json.load(open(CPS_FILE))
    except Exception:
        d = {}
    d.setdefault(LANG_CODE, []).append(round(cps, 2))
    d[LANG_CODE] = d[LANG_CODE][-10:]
    json.dump(d, open(CPS_FILE, "w"))

def record_overshoot(ratio):
    """How much longer than its budget the finished script came out, so the next ask can compensate."""
    try:
        d = json.load(open(CPS_FILE))
    except Exception:
        d = {}
    d.setdefault("over_" + LANG_CODE, []).append(round(ratio, 3))
    d["over_" + LANG_CODE] = d["over_" + LANG_CODE][-10:]
    json.dump(d, open(CPS_FILE, "w"))

def len_ask(base):
    """Scale the per-part ask by the overshoot the last runs actually produced."""
    try:
        v = sorted(json.load(open(CPS_FILE)).get("over_" + LANG_CODE, []))
    except Exception:
        v = []
    if len(v) < 3:
        return base
    return max(0.4, min(1.0, base / v[len(v) // 2]))

def measured_cps(default):
    """Median of the last runs in this language, or the table default until there is history."""
    try:
        v = sorted(json.load(open(CPS_FILE)).get(LANG_CODE, []))
    except Exception:
        v = []
    return v[len(v) // 2] if len(v) >= 3 else default

LANG_CODE = "my"            # set from --lang-out before the pipeline runs
LANG = LANGS[LANG_CODE]

MOBILE_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 "
             "(KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1")
REDNOTE_RE = r"xhslink\.com|xiaohongshu\.com|rednote\.com|xhs\.cn"

_T0 = time.time()

def log(msg):
    """Every line carries minutes since the job started. Without it, finding out that the script
    stage ate 73% of a three-hour run meant reading file timestamps off the output directory."""
    print(f"  \033[90m{(time.time() - _T0) / 60:5.1f}m\033[0m \033[36m->\033[0m {msg}", flush=True)
def die(msg): print(f"\033[31mERROR:\033[0m {msg}", file=sys.stderr, flush=True); sys.exit(1)

def run(cmd, **kw):
    r = subprocess.run(cmd, capture_output=True, text=True, **kw)
    if r.returncode != 0:
        die(f"command failed: {' '.join(cmd[:3])} ...\n{r.stderr[-1200:]}")
    return r

def media_info(path):
    j = json.loads(run(["ffprobe", "-v", "error", "-print_format", "json",
                        "-show_format", "-show_streams", path]).stdout)
    a = [s for s in j["streams"] if s["codec_type"] == "audio"]
    v = [s for s in j["streams"] if s["codec_type"] == "video"]
    fdur = float(j["format"].get("duration", 0) or 0)
    vdur = float(v[0].get("duration", 0) or 0) if v else 0.0
    return {"dur": fdur, "vdur": min(vdur or fdur, fdur),
            "w": int(v[0].get("width", 0) or 0) if v else 0,
            "h": int(v[0].get("height", 0) or 0) if v else 0,
            "has_audio": bool(a),
            "channels": int(a[0].get("channels", 0)) if a else 0}

# ---------- 1. source ----------
def get_rednote(src, workdir):
    """RedNote/Xiaohongshu: fetch share page with mobile UA, regex the CDN mp4."""
    log(f"RedNote: scraping share page {src}")
    html = run(["curl", "-sL", "--max-time", "60", "-A", MOBILE_UA, src]).stdout
    norm = html.replace("\\u002F", "/")
    urls = re.findall(r"https?://sns-[a-z0-9]+\.(?:rednotecdn|xhscdn)\.com/(?:stream|pre_post)[^\"'\s\\]+?\.mp4", norm)
    urls = list(dict.fromkeys(u.replace("http://", "https://", 1) for u in urls))
    if not urls:
        die("RedNote: no video URL found in page (private/expired link?)")
    urls.sort(key=lambda u: "_114" not in u)
    out = os.path.join(workdir, "source.mp4")
    for pick in urls:
        log(f"downloading RedNote mp4 ({'_114' if '_114' in pick else 'hq'} variant)")
        subprocess.run(["curl", "-sL", "--max-time", "900", "-A", MOBILE_UA, "-e", "https://www.rednote.com/", "-o", out, pick])
        if os.path.exists(out) and os.path.getsize(out) > 100_000:
            break
    else:
        die("RedNote: video links found in the page but the CDN no longer has the file (old/deleted post?)")
    log(f"video size: {os.path.getsize(out)/1e6:.1f} MB")
    return out

def get_video(src, workdir):
    if os.path.isfile(src):
        log(f"local file: {src}")
        return os.path.abspath(src)
    if re.search(REDNOTE_RE, src):
        return get_rednote(src, workdir)
    out = os.path.join(workdir, "source.%(ext)s")
    log(f"downloading with yt-dlp: {src}")
    yt = os.path.join(HERE, ".venv", "bin", "yt-dlp")
    cmd = [yt, "-f", "bv*[height<=1080][ext=mp4]+ba[ext=m4a]/bv*[height<=1080]+ba/b[height<=1080]/b",
           "--merge-output-format", "mp4", "-o", out, "--no-playlist", src]
    if shutil.which("node"):
        cmd[1:1] = ["--js-runtimes", "node"]
    run(cmd)
    for f in os.listdir(workdir):
        if f.startswith("source."):
            return os.path.join(workdir, f)
    die("download produced no file")

# ---------- 2. audio for transcription ----------
def extract_audio(video, workdir):
    out = os.path.join(workdir, "audio.mp3")
    log("extracting audio (mono 16kHz 48k mp3 — small enough for Groq)")
    run(["ffmpeg", "-y", "-i", video, "-vn", "-ac", "1", "-ar", "16000", "-b:a", "48k", out])
    mb = os.path.getsize(out) / 1e6
    log(f"audio size: {mb:.1f} MB")
    if mb > 24:
        log("WARNING: >24MB, Groq may reject. Consider a shorter clip.")
    return out

# ---------- 3. transcribe ----------
GROQ_RETRY_HTTP = {408, 409, 425, 429, 500, 502, 503, 504}

def _groq_call(path, lang):
    cmd = ["curl", "-sS", "--max-time", "300", "-w", "\n%{http_code}", GROQ_URL,
           "-H", f"Authorization: Bearer {GROQ_KEY}",
           "-F", "model=whisper-large-v3", "-F", f"file=@{path}", "-F", "response_format=verbose_json"]
    if lang:
        cmd += ["-F", f"language={lang}"]
    tries, err = 8, ""
    for attempt in range(tries):
        r = subprocess.run(cmd, capture_output=True, text=True)
        body, _, code = r.stdout.rpartition("\n")
        if r.returncode == 0 and code == "200":
            try:
                data = json.loads(body)
            except Exception:
                die(f"Groq non-JSON: {body[:300]}")
            if "text" not in data:
                die(f"Groq error: {json.dumps(data)[:400]}")
            return data
        if r.returncode == 0 and code.isdigit() and int(code) not in GROQ_RETRY_HTTP:
            die(f"Groq HTTP {code}: {body[:300]}")      # bad key / bad request: retrying cannot help
        err = (r.stderr.strip() or f"HTTP {code}: {body[:120]}")[-160:]
        log(f"Groq upload failed (try {attempt + 1}/{tries}), retrying: {err}")
        time.sleep(min(30, 4 * (attempt + 1)))          # rate limits need a longer back-off than a dropped TLS session
    log(f"WARNING: this part could not be transcribed, carrying on without it: {err}")
    return None

def transcribe(audio, lang):
    log(f"transcribing with Groq Whisper (lang={lang or 'auto'})")
    chunk = 300
    tmp = tempfile.mkdtemp(prefix="groqchunks_")
    run(["ffmpeg", "-y", "-v", "error", "-i", audio, "-f", "segment", "-segment_time", str(chunk),
         "-c", "copy", os.path.join(tmp, "c%03d.mp3")])
    parts = sorted(f for f in os.listdir(tmp) if f.endswith(".mp3"))
    txts, segs = [], []
    for i, f in enumerate(parts):
        data = _groq_call(os.path.join(tmp, f), lang)
        if data is None:
            continue
        txts.append(data["text"].strip())
        for s in data.get("segments") or []:
            s = dict(s)
            s["start"] = float(s.get("start", 0)) + i * chunk
            s["end"] = float(s.get("end", 0)) + i * chunk
            segs.append(s)
    shutil.rmtree(tmp, ignore_errors=True)
    txt = " ".join(t for t in txts if t)
    if not txt:
        die("Groq transcribe failed for every part — check the network and try again")
    timed = timed_transcript(segs) or txt
    log(f"transcript: {len(txt)} chars, {len(segs)} timed segments")
    return timed, segs

def mmss(sec):
    return f"{int(sec // 60)}:{int(sec % 60):02d}"

def timed_transcript(segs, every=12.0):
    """Whisper segments -> lines '[m:ss] text', one line per ~12 s of video."""
    lines, start, buf = [], None, []
    for s in segs:
        if start is None:
            start = float(s.get("start", 0))
        buf.append((s.get("text") or "").strip())
        if float(s.get("end", 0)) - start >= every:
            lines.append(f"[{mmss(start)}] {' '.join(buf)}")
            start, buf = None, []
    if buf:
        lines.append(f"[{mmss(start)}] {' '.join(buf)}")
    return "\n".join(lines)

# ---------- 4. recap (two-step LLM) ----------
FM_LOCK, FM_SERIAL = __import__('threading').Lock(), [False]

def fm_chat(messages, workdir, tag, max_tokens=8000, temperature=0.5, max_rounds=5):
    """Chat completion that keeps asking the model to continue while finish_reason == 'length'."""
    msgs, out = list(messages), ""
    for rnd in range(max_rounds):
        body = {"model": FM_MODEL, "messages": msgs, "temperature": temperature,
                "max_tokens": max_tokens}
        bpath = os.path.join(workdir, f"fm_{tag}_{rnd}.json")
        with open(bpath, "w") as f:
            json.dump(body, f, ensure_ascii=False)
        for wait in range(20):              # account allows max 3 concurrent requests (1 when tokens run low): wait & retry
            with (FM_LOCK if FM_SERIAL[0] else contextlib.nullcontext()):
                r = run(["curl", "-s", "--max-time", "300", FM_URL,
                         "-H", f"Authorization: Bearer {FM_KEY}",
                         "-H", "Content-Type: application/json", "--data", f"@{bpath}"])
            if '"rate_limit_error"' not in r.stdout and '"too_many' not in r.stdout:
                break
            if "too_many_concurrent" in r.stdout:
                FM_SERIAL[0] = True         # from now on one FreeModel request at a time
            time.sleep(3 + min(2 * wait, 15))
        if "tokens_exhausted" in r.stdout or "insufficient_quota" in r.stdout:
            die("FreeModel free tokens are used up")
        try:
            data = json.loads(r.stdout)
            choice = data["choices"][0]
            part = choice["message"]["content"] or ""
        except Exception:
            if max_tokens > 4096:   # endpoint may cap max_tokens: retry smaller
                log("FreeModel rejected max_tokens, retrying with 4096")
                max_tokens = 4096
                continue
            die(f"FreeModel bad response: {r.stdout[:400]}")
        out += part
        if choice.get("finish_reason") != "length":
            return out.strip()
        log(f"[{tag}] output hit the length limit — asking the model to continue")
        msgs = msgs + [{"role": "assistant", "content": part},
                       {"role": "user", "content": "Continue exactly where you stopped. "
                        "Do not repeat anything already written. Finish the story."}]
    log(f"WARNING: [{tag}] still truncated after {max_rounds} rounds")
    return out.strip()

def story_english(transcript, lang, workdir):
    log("step a: transcript -> faithful English retelling")
    prompt = (
        f"Below is an automatic speech transcript (language: {lang or 'auto-detected'}) of a video that "
        "narrates or recaps a movie. It may contain speech-recognition errors.\n\n"
        "Write a faithful, detailed English retelling of the WHOLE story in chronological order.\n"
        "- Identify each character's role clearly and name them consistently "
        "(e.g. 'Luke, an ex-fighter', 'the Russian mob boss', 'the boss's son'). "
        "If a name is unclear, use a short role description instead of inventing a name.\n"
        "- Fix obvious recognition errors from context, but do not add events that are not there.\n"
        "- Keep every plot point, including the ending.\n"
        "- Plain prose paragraphs only: no headings, lists or commentary.\n"
        "- TIME MARKERS: transcript lines start with [m:ss], the time in the video. Start EVERY "
        "paragraph of your retelling with the [m:ss] marker of the transcript line where that part "
        "of the story begins (markers in increasing order). Begin a new paragraph about every "
        "20-40 seconds of video.\n\n"
        "Transcript:\n" + transcript)
    try:
        return fm_chat([{"role": "user", "content": prompt}], workdir, "story", temperature=0.3)
    except SystemExit:
        log("step a: FreeModel unavailable - Gemini writes the English retelling")
        out = gemini_text(prompt, workdir, "story", temperature=0.3)
        if not out:
            die("no model available for the English retelling")
        return out

def watch_story(video, lang, transcript, workdir):
    """Gemini watches (and listens to) a small copy of the video and writes the timed English retelling,
    using on-screen text, picture and sound; the Whisper transcript is only a hint. None -> caller falls back."""
    import base64, urllib.request, urllib.error
    keys = gemini_keys()
    if not keys:
        return None
    watch_path, small = os.path.join(workdir, "watch.mp4"), ""
    for h, fps, crf in ((360, 2, 32), (270, 1, 36), (240, 1, 40)):
        r = run(["ffmpeg", "-y", "-v", "error", "-i", video, "-vf", f"scale=-2:{h},fps={fps}", "-c:v", "libx264",
                 "-preset", "veryfast", "-crf", str(crf), "-c:a", "aac", "-b:a", "48k", "-ac", "1", watch_path])
        if os.path.exists(watch_path) and os.path.getsize(watch_path) <= 14 * 1024 * 1024:
            small = watch_path
            break
    if not small or not os.path.exists(small):
        log("video watch skipped: the video is too long to send inline")
        return None
    log(f"step a: Gemini watching the video ({os.path.getsize(small) / 1e6:.1f} MB) -> English retelling")
    prompt = (
        "You are watching a video that narrates or recaps a movie/story (spoken language: "
        f"{lang or 'auto-detected'}; it may also carry on-screen subtitles or captions). Write a faithful, detailed "
        "English retelling of the WHOLE story in chronological order, using what you SEE, HEAR and READ on screen.\n"
        "- Name characters consistently; use their on-screen/spoken names or titles exactly as the video does "
        "(e.g. 'the marshal', 'the emperor'); never swap one title for another for the same person. If a name is unclear, "
        "use a short role description instead of inventing a name.\n"
        "- The narrator's speech and the on-screen subtitles are the PRIMARY source of events; the picture only confirms or "
        "clarifies them. State only what is spoken, written or unmistakably visible. No guesses, no invented objects, places, "
        "animals, weapons, feelings, motives or similes. If you are unsure of a detail, leave it out.\n"
        "- If the video is cut off before an outcome is shown or said, STOP at the last thing shown; never guess or invent "
        "how a fight or scene ends.\n"
        "- CLARITY: whenever there is a fight, duel, round, contest, bet or negotiation, spell out for EACH one: who faces "
        "whom, how it ends (winner/loser/score), what is at stake, and whether it is the deciding one. Make cause and effect "
        "explicit (who orders or allows what, why someone flees, who saves whom).\n"
        "- Keep every plot point, including the ending (if the video is cut off, end where it ends).\n"
        "- NOT part of the story, so never retell them: opening title cards, studio/production/sponsor logos and "
        "names, 'presented by' or funding notices, and the end credits (cast, crew, artwork, thanks). Begin at the "
        "first real story event. When the end credits start, write ONE final paragraph that is exactly "
        "'END CREDITS' after its [m:ss] marker, and nothing else.\n"
        "- Plain prose paragraphs only: no headings, lists or commentary.\n"
        "- TIME MARKERS: start EVERY paragraph with the [m:ss] video time where that part begins (increasing order; begin a "
        "new paragraph about every 20-40 seconds of video).\n\n"
        "A noisy automatic transcript follows ONLY as a hint (it may contain errors; trust the video over it):\n" + transcript[:8000])
    vid = base64.b64encode(open(small, "rb").read()).decode()

    def ask(text, models):
        body = json.dumps({"contents": [{"parts": [{"inline_data": {"mime_type": "video/mp4", "data": vid}}, {"text": text}]}],
                           "generationConfig": {"temperature": 0.2, "maxOutputTokens": 16000}}).encode()
        last = ""
        for model in models:
            for key in keys:
                req = urllib.request.Request(
                    f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}",
                    body, {"Content-Type": "application/json"})
                try:
                    j = json.load(urllib.request.urlopen(req, timeout=420))
                    gemini_count(key, model)
                    txt = "".join(p.get("text", "") for p in j["candidates"][0]["content"]["parts"] if not p.get("thought")).strip()
                    if len(txt) > 500 and len(MARK_RE.findall(txt)) >= 3:
                        return txt, model
                    last = f"{model} reply too short/unmarked ({len(txt)} chars)"
                except urllib.error.HTTPError as e:
                    last = f"{model} HTTP {e.code}"
                except Exception as e:
                    last = f"{model} {e}"
        log(f"video watch failed ({last})")
        return None, ""

    models = ["gemini-flash-latest", "gemini-3.5-flash", "gemini-3-flash-preview"]
    draft, m1 = ask(prompt, models)
    if not draft:
        log("falling back to the transcript")
        return None
    log(f"video watched by {m1}: {len(draft)} chars, {len(MARK_RE.findall(draft))} time markers")
    # second, different model re-watches the video and strikes everything it cannot see/hear/read (vision models invent details)
    check = (
        "You are a strict fact-checker. Watch the video again and read the DRAFT retelling below. Return the corrected retelling: "
        "KEEP every detail you can clearly see, hear or read on screen; REMOVE or FIX every detail you cannot verify in the video "
        "(invented objects, places, animals, weapons, feelings, motives, exaggerations, wrong who-did-what or wrong winner). "
        "Every event must be backed by the narrator's speech, the on-screen subtitles, or something unmistakably visible; "
        "remove any outcome or scene detail that none of these support. "
        "Do not add new embellishments. Keep the same format: plain prose paragraphs, each starting with its [m:ss] marker, "
        "all clarity facts kept (who faces whom, how each round ends, whether it decides).\n\nDRAFT:\n" + draft)
    fixed, m2 = ask(check, [m for m in models if m != m1] + [m1])
    if fixed:
        log(f"video fact-check by {m2}: {len(draft)} -> {len(fixed)} chars")
        return fixed
    return draft

STYLE_EXAMPLE = (
    "ရွာလေးတစ်ရွာမှာ ငါးဖမ်းသမား ကိုဘအောင်ဆိုတဲ့ လူတစ်ယောက် ရှိပါတယ်။ "
    "တစ်နေ့တော့ သူ့ပိုက်ကွန်ထဲကို ထူးဆန်းတဲ့ သေတ္တာလေးတစ်လုံး ပါလာလေရဲ့။ "
    "သေတ္တာကို ဖွင့်လိုက်တဲ့အခါ၊ သူ မျက်လုံးပြူးသွားပါတော့တယ်။ "
    "အထဲမှာ ငွေတွေ အပြည့်ရှိနေခဲ့တာကိုး။ "
    "ဒါပေမဲ့ ဒီငွေတွေကြောင့်ပဲ သူ့ဘဝက ဒုက္ခတွေထဲ ရောက်ရတော့မှာပါ။")

def burmese_script(story, target_chars, workdir, allowed=""):
    lang = LANG["name"]
    log(f"step b: English -> spoken {lang} narration (target ~{target_chars} chars)")
    prompt = (
        f"You are a popular {lang} YouTube movie-recap narrator. Turn the English story below into a "
        f"{lang} voice-over script.\n\n"
        + style_rules() +
        f"- Translate roles naturally and transliterate names into {lang} once, keeping them identical "
        "throughout.\n"
        "- First sentence is a hook; last sentence closes the story. Cover the ending fully.\n"
        "- Every 3-4 paragraphs, end with a short suspense line or rhetorical question to keep viewers hooked.\n"
        f"- Length: about {target_chars} {lang} characters (~{target_chars // 55} sentences). "
        "Summarise minor details; keep the main plot points.\n"
        "- TIME MARKERS: each English paragraph starts with a video time marker like [3:25]. Start each "
        f"{lang} paragraph with the SAME marker (ASCII digits in square brackets) of the English paragraph "
        "it retells, in order. If you merge paragraphs, keep the first marker. "
        f"Allowed markers (use ONLY these, never invent other times): {allowed}\n"
        f"- Output only the {lang} script: no title, headings, markdown or notes "
        "(the [m:ss] markers are the only non-script text allowed).\n\n"
        + ("Style example (different story, imitate only the tone):\n" + STYLE_EXAMPLE + "\n\n"
           if LANG_CODE == "my" else "")
        + "English story:\n" + story)
    return fm_chat([{"role": "user", "content": prompt}], workdir, "burmese", temperature=0.6)

STYLE_RULES_MY = (
    "STYLE (very important):\n"
    "- Natural SPOKEN Burmese (ပြောဟန်), like talking to the audience. Never use literary forms: "
    "သည်, ၏, ၌, မည်, ၍, သော, နှင့်, ထို, သို့သော်. Use instead: တယ်/ပါတယ်, ရဲ့, မှာ, မယ်, ပြီး, တဲ့, နဲ့, "
    "အဲဒီ, ဒါပေမဲ့.\n"
    "- Vary sentence endings: …တယ်။ …ပါတယ်။ …လိုက်တယ်။ …ပါတော့တယ်။ …လေရဲ့။ …သွားပါရော။ …တာကိုး။ …တာပေါ့။ "
    "Never end two sentences in a row the same way.\n"
    "- Short-to-medium sentences (max ~25 words). Use ၊ for pauses. End every sentence with ။\n"
    "- Output only Burmese narration: no title, headings, markdown, English or notes.\n")

STYLE_RULES_KM = (
    "STYLE (very important):\n"
    "- Natural SPOKEN Khmer, like talking to the audience. Avoid stiff formal or literary register.\n"
    "- Put a space between phrases (normal Khmer practice) so a subtitle can break there.\n"
    "- Vary sentence shapes; never end two sentences in a row the same way.\n"
    "- Short-to-medium sentences (max ~25 words).\n"
    "- Output only Khmer narration: no title, headings, markdown, English or notes.\n")

STYLE_RULES_EN = (
    "STYLE (very important):\n"
    "- Natural spoken English, like talking to the audience. Conversational, not essayistic.\n"
    "- Vary sentence shapes; never start two sentences in a row the same way.\n"
    "- Short-to-medium sentences (max ~25 words).\n"
    "- Output only the narration: no title, headings, markdown or notes.\n")

STYLE_RULES_ALL = {"my": STYLE_RULES_MY, "km": STYLE_RULES_KM, "en": STYLE_RULES_EN}

def style_rules():
    return STYLE_RULES_ALL[LANG_CODE]

CREDITS_RE = re.compile(r"\b(?:end|closing|final)\s+credits\b|\bcredits?\s+(?:roll|begin|start|sequence)", re.I)

def cut_credits(story, src_dur):
    """Drop a trailing end-credits paragraph the watcher marked, and stop using footage from there on."""
    marks = [(int(m[1]) * 60 + int(m[2]), m.start(), m.end()) for m in MARK_RE.finditer(story)]
    if not marks:
        return story, src_dur
    t, start, body = marks[-1]
    tail = story[body:].strip()
    if t < src_dur * 0.5 or len(tail) > 300 or not CREDITS_RE.search(tail):
        return story, src_dur
    log(f"end credits start at {mmss(t)} — left out of the story and the footage")
    return story[:start].rstrip() + "\n", min(src_dur, float(t))

def story_paragraphs(story, end, min_len=12.0):
    """English story with [m:ss] paragraph markers -> [(t0, t1, text)] covering 0..end.
    Paragraphs shorter than min_len seconds are merged into the next one."""
    marks = [(int(m[1]) * 60 + int(m[2]), m.start(), m.end()) for m in MARK_RE.finditer(story)]
    paras = []
    for i, (t, a, b) in enumerate(marks):
        txt = story[b: marks[i + 1][1] if i + 1 < len(marks) else len(story)]
        txt = re.sub(r"[*#_`]+", "", txt).strip()
        if txt and t < end and (not paras or t > paras[-1][0]):
            paras.append([t, txt])
        elif txt and paras:
            paras[-1][1] += " " + txt
    if len(paras) < 3:
        return []
    paras[0][0] = 0
    out = []
    for i, (t, txt) in enumerate(paras):
        t1 = paras[i + 1][0] if i + 1 < len(paras) else end
        if out and out[-1][1] - out[-1][0] < min_len:       # previous too short: absorb this one
            out[-1] = (out[-1][0], t1, out[-1][2] + " " + txt)
        else:
            out.append((t, t1, txt))
    if len(out) > 1 and out[-1][1] - out[-1][0] < min_len:  # short last one -> merge back
        a, b = out.pop(), out.pop()
        out.append((b[0], a[1], b[2] + " " + a[2]))
    return out

def name_glossary(story, workdir):
    gp = os.path.join(workdir, "glossary.json")
    try:
        g = json.load(open(gp, encoding="utf-8"))
        if g:
            return g
    except Exception:
        pass
    g = _name_glossary(story, workdir)
    if g:
        json.dump(g, open(gp, "w"), ensure_ascii=False)
    return g

def _name_glossary(story, workdir):
    lang = LANG["name"]
    hint = ("mob boss = ဂိုဏ်းခေါင်း, boss's son = ဂိုဏ်းခေါင်းရဲ့သား, boxer = လက်ဝှေ့သမား, police = ရဲ, "
            "mayor = မြို့တော်ဝန်, secretary = အတွင်းရေးမှူး" if LANG_CODE == "my" else
            "use the ordinary everyday word for the role")
    prompt = (f"List the characters of this story with a {lang} transliteration of each name (or a short "
              f"{lang} role word when unnamed: {hint}). "
              'Reply with JSON only: {"English name or role": "' + lang + '", ...}\n\nStory:\n' + story[:8000])
    try:
        try:
            out = fm_chat([{"role": "user", "content": prompt}], workdir, "glossary", max_tokens=800,
                          temperature=0.2, max_rounds=1)
        except SystemExit:
            out = gemini_text(prompt, workdir, "glossary", json_out=True, temperature=0.2) or ""
        g = json.loads(re.search(r"\{.*\}", out, re.S).group(0))
        g = {k: v for k, v in g.items() if isinstance(v, str) and v.strip()}
    except Exception as e:
        log(f"glossary: none ({e})"); g = {}
    log("names: " + ", ".join(f"{k}={v}" for k, v in list(g.items())[:8]))
    return g

# ---------- Gemini text (script writer: most natural spoken Burmese in our tests) ----------
GEMINI_TEXT_MODEL = "gemini-3.8-flash"
GEMINI_BATCH = 8            # story paragraphs per request (free tier has a small daily request quota)
GEMINI_LEN_ASK = 0.65       # ask for less than the budget: models overshoot (recalibrate from logs)

RECAP_VOICE_MY = """How top Burmese movie-recap narrators talk (follow this closely):
- Pure everyday spoken Burmese, as if telling a friend an exciting story. NOT a translation: rebuild every
  sentence the way a Burmese person would naturally say it. No literary words (သည်/၏/၌/မည်/သော/နှင့်/ထို).
- Natural connectors: ဆိုတော့၊ အဲ့ဒီအချိန်မှာပဲ၊ ဒါပေမဲ့၊ ပြီးတော့၊ ဒီလိုနဲ့၊ တကယ်တော့၊ ထင်မထားတာက။
- Burmese idioms and vivid words where they fit (e.g. တစ်ကောင်ကြွက်ဘဝ၊ ဝမ်းရေးအတွက်၊ အသက်မွေးရရှာတယ်).
- Lively, varied endings: …တယ်။ …လိုက်တယ်။ …ပါတော့တယ်။ …သွားပါရော။ …တာပေါ့။ …လေ။ …ပဲ။ …တာကိုး။
  Never the same ending twice in a row.
- Short punchy sentences mixed with medium ones (max ~25 words). Build tension, show the characters' feelings.
- Professional craft: the very first sentence is a curiosity-gap hook (the most shocking moment or a sharp question), never a
  flat "this movie is about". Plant a micro-cliffhanger before each turning point (ဒါပေမဲ့ ထင်မထားတာက…). Tell each beat ONCE -
  never restate an event. Prefer vivid concrete verbs to flat translation. Keep every name spelled identically, no spaces
  inside a name. Use ပါတော့တယ် rarely (about 1 sentence in 12). End the last part with a punchy memorable line.
- Clarity for viewers who have not seen the film: for every fight/duel/round/contest say WHO faces WHOM, how it ENDS and whether
  it decides the outcome; say who orders or allows an action; use each person's title exactly as in the English (never swap
  e.g. marshal/king); introduce a character with their role at first mention.
- Faithful: use ONLY facts in the English text. Never add objects, weapons, foods, feelings, motives or similes that are not there.
- Every sentence ends with ။"""

RECAP_VOICE_KM = """How top Khmer movie-recap narrators talk (follow this closely):
- Pure everyday spoken Khmer, as if telling a friend an exciting story. NOT a word-for-word translation:
  rebuild every sentence the way a Cambodian would naturally say it. Avoid stiff formal/literary register.
- Natural connectors: ប៉ុន្តែ, បន្ទាប់មក, នៅពេលនោះ, តាមពិត, អ្វីដែលមិននឹកស្មានគឺ, ដូច្នេះ.
- Lively, varied sentence endings; never the same shape twice in a row.
- Short punchy sentences mixed with medium ones (max ~25 words). Build tension, show the characters' feelings.
- Professional craft: the very first sentence is a curiosity-gap hook (the most shocking moment or a sharp question), never a
  flat "this movie is about". Plant a micro-cliffhanger before each turning point. Tell each beat ONCE -
  never restate an event. Prefer vivid concrete verbs to flat translation. Keep every name spelled identically, no spaces
  inside a name. End the last part with a punchy memorable line.
- Clarity for viewers who have not seen the film: for every fight/duel/round/contest say WHO faces WHOM, how it ENDS and whether
  it decides the outcome; say who orders or allows an action; use each person's title exactly as in the English (never swap
  e.g. marshal/king); introduce a character with their role at first mention.
- Faithful: use ONLY facts in the English text. Never add objects, weapons, foods, feelings, motives or similes that are not there.
- Khmer has no spaces inside a word, but writers put a space between phrases. Do that: it is what lets the
  subtitle break lines at a phrase instead of mid-word.
- Every sentence ends with the Khmer sign ។ (never the Burmese ။)."""

RECAP_VOICE_EN = """How top English movie-recap narrators talk (follow this closely):
- Natural spoken English, as if telling a friend an exciting story. Conversational, not essayistic.
- Lively, varied sentence shapes; never start two sentences in a row the same way.
- Short punchy sentences mixed with medium ones (max ~25 words). Build tension, show the characters' feelings.
- Professional craft: the very first sentence is a curiosity-gap hook (the most shocking moment or a sharp question), never a
  flat "this movie is about". Plant a micro-cliffhanger before each turning point. Tell each beat ONCE -
  never restate an event. Prefer vivid concrete verbs. Keep every name spelled identically.
  End the last part with a punchy memorable line.
- Clarity for viewers who have not seen the film: for every fight/duel/round/contest say WHO faces WHOM, how it ENDS and whether
  it decides the outcome; say who orders or allows an action; use each person's title exactly as in the source (never swap
  e.g. marshal/king); introduce a character with their role at first mention.
- Faithful: use ONLY facts in the English text. Never add objects, weapons, foods, feelings, motives or similes that are not there.
- Every sentence ends with a full stop."""

RECAP_VOICES = {"my": RECAP_VOICE_MY, "km": RECAP_VOICE_KM, "en": RECAP_VOICE_EN}

def recap_voice():
    return RECAP_VOICES[LANG_CODE]

# Each model carries its own 20-a-day, so a short list throws quota away: with four names the
# day ran out while seven other models sat untouched. Ordered by what a Burmese test actually
# showed - the lite models answered in 2s against 8-10s for the rest, with the same clean spoken
# Burmese and better instruction-following - and wide enough that a model being overloaded, which
# several were when this was measured, just moves to the next one.
GEMINI_TEXT_FALLBACK = ["gemini-3.7-flash", "gemini-3.6-flash", "gemini-flash-latest",
                        "gemini-3.5-flash", "gemini-3.1-flash-lite", "gemini-flash-lite-latest",
                        "gemini-3.5-flash-lite", "gemini-3-flash-preview",
                        "gemini-3.1-flash-lite-preview"]

def gemini_text(prompt, workdir, tag, model=GEMINI_TEXT_MODEL, json_out=False, temperature=0.7,
                deadline=0.0):
    """Gemini text request: the preferred model first, then the other flash models, over every key,
    whenever a daily quota is used up. None when everything is exhausted.

    `deadline` (seconds) is for callers that have a usable answer without Gemini - a description
    can be cut from the script - and would rather take it than wait out every model on a bad day.
    """
    keys = gemini_keys()
    used = gemini_usage()["used"]
    stop = time.time() + deadline if deadline else 0
    spent = lambda m, key: used.get(_kid(key), {}).get(m, 0) >= GEMINI_DAILY
    for m in [model] + [x for x in GEMINI_TEXT_FALLBACK if x != model]:
        for ki, key in enumerate(keys or [""]):
            if stop and time.time() > stop:
                log(f"Gemini text: gave up after {deadline:.0f}s - the caller has a fallback")
                return None
            if key and spent(m, key):
                continue                    # already out for today: asking again just burns time
            out = _gemini_text_one(prompt, workdir, tag, m, json_out, temperature, key)
            if out is not None:
                if (m, ki) != (model, 0):
                    log(f"Gemini text: answered by {m} (key #{ki + 1})")
                return out
            used = gemini_usage()["used"]   # _gemini_text_one may have just marked this pair spent
    return None

def _gemini_text_one(prompt, workdir, tag, model, json_out, temperature, key):
    """One Gemini text request. Waits on per-minute limits; None on daily quota or error."""
    body = {"contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": temperature, "maxOutputTokens": 32000}}
    if json_out:
        body["generationConfig"]["responseMimeType"] = "application/json"
    bpath = os.path.join(workdir, f"gtxt_{tag}.json")
    with open(bpath, "w") as f:
        json.dump(body, f, ensure_ascii=False)
    for attempt in range(5):
        r = subprocess.run(["curl", "-s", "--max-time", "400", "-w", "\n%{http_code}",
                            GEMINI_URL.format(model), "-H", f"x-goog-api-key: {key}",
                            "-H", "Content-Type: application/json", "--data", f"@{bpath}"],
                           capture_output=True, text=True)
        txt, _, code = r.stdout.rpartition("\n")
        if code == "200":
            try:
                parts = json.loads(txt)["candidates"][0]["content"]["parts"]
                return "".join(x.get("text", "") for x in parts if not x.get("thought")).strip()
            except Exception:
                log(f"Gemini text: empty reply ({txt[:150]})"); return None
        if code in ("000", "502", "504"):                # network drop / gateway error: just retry
            wait = 5 * (attempt + 1)
            log(f"Gemini TTS: connection problem (HTTP {code}), retrying in {wait}s")
            time.sleep(wait)
            continue
        if code in ("429", "500", "503"):
            if "PerDay" in txt:
                gemini_count(key, model, full=True)     # remember, so the next call skips this pair
                log(f"Gemini text: {model} daily free quota used up"); return None
            # "This model is currently experiencing high demand" is about the model, not the key,
            # so waiting out five escalating backoffs and then trying the same model on the next
            # key wastes minutes to learn nothing. Give it one short retry, then let the caller
            # move on to a different model - which may well be free.
            if "UNAVAILABLE" in txt or "high demand" in txt:
                if attempt == 0:
                    log(f"Gemini text: {model} is overloaded, one retry")
                    time.sleep(4)
                    continue
                log(f"Gemini text: {model} is overloaded - trying another model"); return None
            m = re.search(r"retry in ([\d.]+)s", txt)
            wait = min(float(m[1]) + 1 if m else 15 * (attempt + 1), 90)
            log(f"Gemini text: busy/rate limit, waiting {wait:.0f}s"); time.sleep(wait)
            continue
        log(f"Gemini text error HTTP {code}: {txt[:200]}"); return None
    return None

def length_guard(parts, budgets, n, workdir, tag, over_by=1.3):
    """Shorten parts that run past their scene. Called again after the edit passes, which rewrite
    sentences at up to 1.5x and can push a part back over its budget."""
    over = [k for k in range(n) if len(parts[k]) > budgets[k] * over_by and len(parts[k]) > 200]
    if over and gemini_key():
        _shorten_parts(parts, budgets, over, workdir, tag)
    _trim_parts(parts, budgets, n, over_by, tag)

def _shorten_parts(parts, budgets, over, workdir, tag):
    sp = (f"Shorten each {LANG['name']} narration part to the target length. Keep the spoken style, the names, the clarity facts "
          "(who fights whom, results, why) and the key events; drop minor detail; keep the {m:ss} time at the start of every "
          f"sentence you keep. {LANG['end']}\n"
          'Reply JSON only: {"parts": [{"part": <number>, "text": "<shortened>"}]}\n\n' +
          "\n\n".join(f"### PART {k + 1} - target about {int(budgets[k] * 0.95)} characters (now {len(parts[k])})\n{parts[k]}"
                       for k in over))
    out = gemini_text(sp, workdir, "shorten", json_out=True, temperature=0.4)
    try:
        j, _ = json.JSONDecoder().raw_decode(out[out.index("{"):])
        for x in j.get("parts", []):
            k = int(x["part"]) - 1
            v = spoken_fix(str(x["text"]), quiet=True)
            if k in over and 0.4 * budgets[k] < len(v) < len(parts[k]):
                parts[k] = v
        log(f"{tag}: {len(over)} overlong parts shortened")
    except Exception as e:
        log(f"{tag} skipped ({e})")
def _trim_parts(parts, budgets, n, over_by, tag):
    """The model shortens towards the target but can land well short of it, and the caller accepts
    any reduction at all - so a part that began at 3.5x its scene is still 3x over and nothing says
    so. Drop whole sentences off the end of whatever is still too long: a part that outruns its
    footage is what makes the picture race the voice."""
    for k in range(n):
        if len(parts[k]) <= budgets[k] * over_by or len(parts[k]) <= 200:
            continue
        sents = [x for x in re.split(LANG["sent_re"], parts[k]) if x.strip()]
        while len(sents) > 1 and len("".join(sents)) > budgets[k] * 1.05:
            sents.pop()
        cut = "".join(sents).strip()
        if cut and len(cut) < len(parts[k]):
            log(f"{tag}: part {k + 1} still {len(parts[k]) / max(budgets[k], 1):.1f}x its scene — "
                f"dropped {len(parts[k]) - len(cut)} chars from the end")
            parts[k] = cut

def burmese_by_paragraph(paras, story, workdir, scale=1.0, fine=""):
    """Translate each story paragraph separately with a character budget from its scene length,
    so the narration of every paragraph lines up with its own footage."""
    from concurrent.futures import ThreadPoolExecutor
    gl = name_glossary(story, workdir)
    gl_txt = "\n".join(f"- {k} = {v}" for k, v in gl.items()) or "- (none)"
    n = len(paras)
    budgets = [max(60, int((t1 - t0) * TTS_CHARS_PER_SEC * 0.92 * scale)) for t0, t1, _ in paras]
    log(f"step b: {n} paragraphs -> {LANG['name']}, each sized to its scene "
        f"({sum(budgets)} chars total ≈ {sum(budgets)/TTS_CHARS_PER_SEC/60:.1f} min)")
    context = MARK_RE.sub("", re.sub(r"[*#_`]+", "", story))[:7000]
    try:
        import humanize
        humanize.set_lang(LANG_CODE, LANG["name"], LANG["spoken"], LANG["end"])
        style_txt = humanize.style_block(story, gemini_keys())
        log(f"human style bank: {'examples loaded' if style_txt else 'no ' + LANG['name'] + ' examples yet'}")
    except Exception as e:
        humanize, style_txt = None, ""
        log(f"human style bank unavailable ({e})")

    def roles(k):
        role = []
        if k == 0:
            role.append("This is the OPENING: start with one gripping hook sentence that makes viewers "
                        "want to keep watching.")
        if k == n - 1:
            role.append("This is the ENDING: finish the story clearly with a closing sentence.")
        elif k % 3 == 2:
            role.append("End this part with a short suspense line or rhetorical question"
                        + (" (e.g. …ဘာဖြစ်သွားမလဲ။ / …ထင်ထားသလိုဖြစ်မလား။)" if LANG_CODE == "my" else "")
                        + " to keep viewers hooked.")
        return role

    def timed_lines(k):
        t0, t1, _ = paras[k]
        lines = []
        for l in fine.splitlines():
            m = MARK_RE.match(l)
            if m and t0 - 1 <= int(m[1]) * 60 + int(m[2]) < t1:
                lines.append("{" + f"{m[1]}:{m[2]}" + "}" + l[m.end():])
        return lines

    def one(k):
        t0, t1, en = paras[k]
        ask = int(budgets[k] * 0.68)                      # model overshoots ~25-45%
        role = roles(k)
        prev = paras[k - 1][2][-400:] if k else ""
        lines = timed_lines(k)
        timing = ""
        if lines:
            timing = (
                "- SENTENCE TIMES: start EVERY sentence with the time {m:ss} of the moment in the video it "
                "describes, taken from the timed transcript of this part below (between {" + mmss(t0) +
                "} and {" + mmss(t1) + "}). Times must never go backwards."
                + (" Example: {1:05} ဂျေဆင်က …။ {1:09} ဒါပေမဲ့ …။" if LANG_CODE == "my" else "") + "\n")
        prompt = (
            f"You are a popular {LANG['name']} YouTube movie-recap narrator. Write the {LANG['name']} voice-over "
            f"for ONE part (part {k + 1} of {n}) of a movie recap.\n\n" + style_rules() +
            "- Use these names/roles exactly:\n" + gl_txt + "\n"
            f"- LENGTH: about {ask} {LANG['name']} characters (~{max(1, round(ask / 55))} sentences). "
            "This part is shown over a fixed piece of video, so do not go longer. Summarise if needed.\n"
            "- Narrate ONLY the events of THIS PART, in order. Do not add events, do not repeat earlier "
            "parts, do not jump ahead.\n" + timing + "".join(f"- {r}\n" for r in role) +
            ("\n" + style_txt + "\n" if style_txt else "") +
            "\nWhole story (context only, do NOT retell it):\n" + context +
            ("\n\nPrevious part (already narrated):\n" + prev if prev else "") +
            "\n\nTHIS PART to narrate:\n" + en +
            ("\n\nTimed transcript of this part (original language, may have recognition errors):\n"
             + "\n".join(lines) if lines else ""))
        out = fm_chat([{"role": "user", "content": prompt}], workdir, f"para{k}", max_tokens=2000,
                      temperature=0.6, max_rounds=2)
        if len(out) > budgets[k] * 1.2:
            out = fm_chat([{"role": "user", "content":
                            f"Shorten this {LANG['name']} narration to about {ask} characters. Keep the spoken "
                            "style, the names and the key events; keep the {m:ss} time at the start of "
                            f"each sentence; output only the {LANG['name']} text.\n\n" + out}],
                          workdir, f"para{k}s", max_tokens=2000, temperature=0.4, max_rounds=1)
        return spoken_fix(out, quiet=True)

    def gemini_batch(ids, tag):
        """Several parts in one Gemini request -> {k: text}."""
        blocks = []
        for k in ids:
            t0, t1, en = paras[k]
            ask = int(budgets[k] * len_ask(GEMINI_LEN_ASK))
            lines = timed_lines(k)
            blocks.append(
                f"### PART {k + 1} (video {mmss(t0)}-{mmss(t1)}) — about {ask} {LANG['name']} characters "
                f"(~{max(1, round(ask / 55))} sentences)\n"
                + "".join(f"Note: {r}\n" for r in roles(k))
                + "English:\n" + en
                + ("\nTimed transcript (original language):\n" + "\n".join(lines) if lines else ""))
        prompt = (
            f"You are a hugely popular {LANG['name']} YouTube movie-recap narrator. "
            f"Write the {LANG['name']} voice-over for the parts below (parts of {n}).\n\n" + recap_voice() +
            ("\n\n" + style_txt if style_txt else "") + "\n\nRules:\n"
            "- Use these names/roles exactly:\n" + gl_txt + "\n"
            "- Each part plays over a fixed piece of video: keep each part close to its character count.\n"
            "- Narrate ONLY the events of each part, in order; do not add events or repeat other parts.\n"
            "- Start EVERY sentence with the time {m:ss} of the moment it describes, taken from that part's "
            "timed transcript and inside that part's video range. Times never go backwards. "
            + ("Example: {1:05} ဂျေဆင်က …။ {1:09} ဒါပေမဲ့ …။\n" if LANG_CODE == "my" else "")
            + '- Reply with JSON only: {"parts": [{"part": <number>, "text": "<narration>"}]}\n\n'
            "Whole story (context only, do NOT retell it):\n" + context + "\n\n" + "\n\n".join(blocks))
        for attempt in range(2):
            out = gemini_text(prompt, workdir, f"{tag}_{attempt}", json_out=True)
            if out is None:
                return None                              # quota / request error
            try:                                         # first JSON object only (ignore trailing text)
                j, _ = json.JSONDecoder().raw_decode(out[out.index("{"):])
                got = {int(x["part"]) - 1: str(x["text"]) for x in j.get("parts", []) if x.get("text")}
                return {k: spoken_fix(v, quiet=True) for k, v in got.items() if k in ids}
            except Exception as e:
                log(f"Gemini text: could not read the reply ({e}) — asking again")
        return {}

    parts = [None] * n
    if gemini_key():
        groups = [list(range(i, min(i + GEMINI_BATCH, n))) for i in range(0, n, GEMINI_BATCH)]
        log(f"script writer: {GEMINI_TEXT_MODEL} ({len(groups)} requests)")
        for g, ids in enumerate(groups):
            got = gemini_batch(ids, f"b{g}")
            if got is None:
                break                                        # quota/error: the rest goes to FreeModel
            for k, v in got.items():
                parts[k] = v
    missing = [k for k in range(n) if not parts[k]]
    if missing:
        log(f"script writer: {FM_MODEL} for {len(missing)} of {n} parts")
        with ThreadPoolExecutor(max_workers=3) as ex:   # FreeModel: max 3 concurrent requests
            for k, v in zip(missing, ex.map(one, missing)):
                parts[k] = v
    length_guard(parts, budgets, n, workdir, "length guard")
    if humanize and os.environ.get("RECAP_POLISH", "1") != "0":
        try:
            parts = humanize.polish(parts, paras, story, workdir, sys.modules[__name__], style_txt)
        except Exception as e:
            log(f"humanize polish skipped ({e})")
        if os.environ.get("RECAP_EDITOR", "1") != "0":
            try:
                parts = humanize.editor_pass(parts, paras, story, workdir, sys.modules[__name__], gl, style_txt)
            except Exception as e:
                log(f"editor pass skipped ({e})")
        if os.environ.get("RECAP_AUDIT", "1") != "0":
            try:
                parts = humanize.audit_pass(parts, paras, story, fine, workdir, sys.modules[__name__], gl, style_txt)
            except Exception as e:
                log(f"audit pass skipped ({e})")
    length_guard(parts, budgets, n, workdir, "length guard (after edits)", over_by=1.2)
    marked = "\n\n".join(f"[{mmss(t0)}] {re.sub(chr(10), ' ', p)}" for (t0, _, _), p in zip(paras, parts))
    got = [len(p) for p in parts]
    off = [g / b for g, b in zip(got, budgets)]
    record_overshoot(sum(got) / max(sum(budgets), 1))
    log(f"script: {sum(got)} chars (budget {sum(budgets)}), per-part fit {min(off):.2f}-{max(off):.2f}x")
    return marked

LLM_LENGTH_OVERSHOOT = 0.75  # the model writes ~1.35x what it is asked for; ask for less

def ending_stats(text):
    """(sentence count, share of the most common sentence ending, that ending).
    An ending = last 5 characters, so ပါတယ် repeats count, but ခဲ့တယ်/နေတယ်/သွားတယ် differ."""
    sents = [s.strip().rstrip(LANG["strip"]).strip() for s in re.split(LANG["sent_re"], text) if s.strip()]
    found = [s[-5:] for s in sents if s]
    if not found:
        return 0, 0.0, ""
    top = max(set(found), key=found.count)
    return len(found), found.count(top) / len(found), top

def revise_script(text, target_chars, workdir, max_rounds=2, allowed=""):
    """Condense to the target length and diversify endings when the draft misses either."""
    for rnd in range(max_rounds):
        n, share, top = ending_stats(text)
        too_long, too_short = len(text) > target_chars * 1.2, len(text) < target_chars * 0.7
        monotone = share > 0.3
        if not (too_long or too_short or monotone):
            break
        why = ", ".join(w for w, c in [(f"length {len(text)} vs target {target_chars}", too_long or too_short),
                                      (f"'{top}' ends {share:.0%} of sentences", monotone)] if c)
        log(f"revising script (round {rnd+1}): {why}")
        ask = int(target_chars * LLM_LENGTH_OVERSHOOT)
        lang = LANG["name"]
        vary = ("- Vary sentence endings: no single ending (for example ပါတယ်) in more than 1 of every 3 "
                "sentences. Mix တယ်, လိုက်တယ်, ပါတော့တယ်, လေရဲ့, တာပါ, ပါရော, တာကိုး, ခဲ့ပြီ, တာပေါ့.\n"
                "- Keep natural SPOKEN Burmese (no သည်/၏/၌/မည်/သော/နှင့်/ထို).\n"
                if LANG_CODE == "my" else
                "- Vary sentence shapes: never end or start two sentences in a row the same way.\n"
                f"- Keep natural spoken {lang}.\n")
        prompt = (
            f"Revise this {lang} movie-recap voice-over script.\n"
            f"- Make it about {ask} {lang} characters long (it is now {len(text)}), "
            f"about {ask // 55} sentences: merge short sentences and drop minor details, "
            "but keep every key plot point and the ending.\n"
            + vary + f"- {LANG['end']}\n"
            "- Keep the [m:ss] time markers at the start of paragraphs, in order. When you merge "
            "paragraphs keep the first marker; never invent or change the time values. "
            f"Allowed markers: {allowed}\n"
            f"- Output only the revised {lang} script.\n\nScript:\n" + text)
        text = fm_chat([{"role": "user", "content": prompt}], workdir, f"revise{rnd}", temperature=0.5)
    n, share, top = ending_stats(text)
    log(f"script: {len(text)} chars, {n} sentences, top ending '{top}' {share:.0%}")
    return text

SPOKEN_FIXES = [  # safety net: literary -> spoken forms (all grammatical substitutions)
    (r"သို့သော်", "ဒါပေမဲ့"), (r"သဖြင့်", "လို့"), (r"သောအခါ", "တဲ့အခါ"),
    # သည် as a verb ending / topic marker only — not inside nouns like ဒုက္ခသည်, ကိုယ်ဝန်သည်, သည်းခံ
    (r"(?<!ဒုက္ခ)(?<!ဝန်)သည်(?=[။၊])", "တယ်"), (r"(?<!အ)မည်(?=[။၊])", "မယ်"),
    (r"(?<!ဒုက္ခ)(?<!ဝန်)သည်(?=\s)", "ဟာ"),
    (r"သော(?=\s)", "တဲ့"), (r"၏", "ရဲ့"), (r"နှင့်", "နဲ့"), (r"၌", "မှာ"),
    (r"ထို(?![း့]|[က-အ]်)", "အဲဒီ"), (r"၍", "ပြီး"),
]

def spoken_fix(text, quiet=False):
    text = re.sub(r"[*#_`>]+", "", text)                 # stray markdown
    text = re.sub(r"(\[\d{1,3}:\d{2}\])[ \t]*\n+", r"\1 ", text)   # marker alone on a line -> join
    if LANG_CODE != "en":   # drop stray English commentary lines (not when English is the output)
        text = "\n".join(l for l in text.splitlines()
                         if not re.fullmatch(r"[\sA-Za-z0-9.,:;!?'\"()\-]*", l) or not l.strip())
    n = 0
    for pat, rep in (SPOKEN_FIXES if LANG_CODE == "my" else []):
        text, k = re.subn(pat, rep, text)
        n += k
    ends = (re.findall(r"(\S{1,4})။", text) if LANG_CODE == "my"
            else re.findall(r"(\S{1,12})[។.!?]", text))
    top = max((ends.count(e) for e in set(ends)), default=0)
    if not quiet:
        log(f"style: {n} literary forms converted; {len(ends)} sentences, "
            f"most common ending used {top}x")
    return text.strip()

MARK_RE = re.compile(r"\[(\d{1,3}):(\d{2})\]")
SENT_MARK_RE = re.compile(r"\{(\d{1,3}):(\d{2})\}")

def parse_script(text, src_dur, valid=None):
    """Script with [m:ss] paragraph markers -> (clean text, sentences, anchors, paragraph-end flags).
    anchors[i] = source time (s) the sentence talks about. Markers are snapped to the story's real
    markers (`valid`); invented/out-of-range ones are interpolated by text position.
    anchors is None when the model did not keep enough usable markers."""
    chunks, pos, cur = [], 0, None
    for m in MARK_RE.finditer(text):
        chunks.append((cur, text[pos:m.start()]))
        cur, pos = int(m[1]) * 60 + int(m[2]), m.end()
    chunks.append((cur, text[pos:]))
    chunks = [(t, c) for t, c in chunks if split_sentences(SENT_MARK_RE.sub("", c))]
    clean = "\n\n".join(re.sub(r"[ \t]+", " ", SENT_MARK_RE.sub("", c)).strip() for _, c in chunks)
    end = src_dur or 0.0

    def snap(t):
        if t is None or (end and t > end):
            return None
        if valid:
            near = min(valid, key=lambda v: abs(v - t))
            return near if abs(near - t) <= 8 and (not end or near <= end) else None
        return t
    raw = [snap(t) for t, _ in chunks]
    bad = sum(1 for (t, _), r in zip(chunks, raw) if t is not None and r is None)
    # keep known times monotone: drop any that go backwards
    last = -1.0
    for k, r in enumerate(raw):
        if r is not None:
            if r < last:
                raw[k] = None
            else:
                last = r
    lens = [sum(len(s) for s in split_sentences(c)) for _, c in chunks]
    cpos = [sum(lens[:k]) for k in range(len(lens))]
    tot = sum(lens) or 1
    # a marker that leaves far too little video for the text still to come is drifted: drop it
    if end:
        for k, r in enumerate(raw):
            if r is not None and k > 0 and (end - r) / end < 0.35 * (tot - cpos[k]) / tot:
                raw[k] = None; bad += 1
    known = sum(r is not None for r in raw)
    usable = bool(end) and known >= 3
    # fill unknown paragraph starts by character position between known neighbours
    pts = [(0, raw[0] if raw[0] is not None else 0.0)] + \
          [(cpos[k], r) for k, r in enumerate(raw) if r is not None and k > 0] + [(tot, end or 0.0)]
    starts = []
    for k in range(len(chunks)):
        if raw[k] is not None:
            starts.append(raw[k]); continue
        lo = max((p for p in pts if p[0] <= cpos[k]), key=lambda p: p[0])
        hi = min((p for p in pts if p[0] > cpos[k]), key=lambda p: p[0])
        starts.append(lo[1] + (hi[1] - lo[1]) * (cpos[k] - lo[0]) / max(hi[0] - lo[0], 1))
    sents, anchors, para_end = [], [], []
    hits = total_s = 0
    for k, (_, c) in enumerate(chunks):
        ss = []
        for raw_s in split_sentences(c):                  # sentence-level {m:ss} times
            m = SENT_MARK_RE.search(raw_s)
            txt = SENT_MARK_RE.sub("", raw_s).strip()
            if re.search(LANG["script_re"], txt):
                ss.append((txt, int(m[1]) * 60 + int(m[2]) if m else None))
        t0 = starts[k]
        t1 = starts[k + 1] if k + 1 < len(starts) else (end or t0)
        sub_tot, acc = sum(len(x) for x, _ in ss) or 1, 0
        for j, (x, tm) in enumerate(ss):
            prev = anchors[-1] if anchors else 0.0
            a = t0 + max(t1 - t0, 0) * acc / sub_tot
            total_s += 1
            if tm is not None and t0 - 2 <= tm <= t1 + 2 and tm >= prev:
                a = tm; hits += 1
            sents.append(x)
            anchors.append(max(a, prev))
            para_end.append(j == len(ss) - 1)
            acc += len(x)
    if hits:
        log(f"sentence timing: {hits}/{total_s} sentences pinned to their exact moment")
    log(f"script: {len(chunks)} paragraphs, {known} usable time markers"
        + (f", {bad} invented/out-of-range markers re-timed" if bad else "")
        + ("" if usable else " — not enough markers, pictures will follow the story proportionally"))
    return clean, sents, (anchors if usable else None), para_end

def title_and_names(script, workdir):
    """Hook-style title + main character names (for title card, thumbnail, name highlight)."""
    lang = LANG["name"]
    prompt = (
        f"Below is a {lang} movie-recap script. Reply with JSON only, no other text:\n"
        '{"title": "<YouTube title of a top ' + lang + ' recap channel: spoken style, max 35 characters, no emoji, no quotes. It must '
        "create a curiosity gap or promise a payoff with the most striking person/moment/number from the story (a "
        "question or a shocking result), NOT a flat description like 'X and Y fight'. Use the "
        'character names exactly as spelled in the script.>", '
        '"names": ["<main character names exactly as spelled in the script, max 6>"]}\n\nScript:\n'
        + script[:6000])
    title, names = LANG["fallback_title"], []
    out = None
    try:
        out = fm_chat([{"role": "user", "content": prompt}], workdir, "title", max_tokens=400,
                      temperature=0.7, max_rounds=1)
    except BaseException as e:
        log(f"title: FreeModel unavailable ({e}) - Gemini writes it")
        out = gemini_text(prompt, workdir, "title", json_out=True)
    try:
        j = json.loads(re.search(r"\{.*\}", out, re.S).group(0))
        if j.get("title", "").strip():
            title = j["title"].strip().strip('"“”')[:60]
        names = [n.strip() for n in j.get("names", []) if isinstance(n, str) and len(n.strip()) >= 2
                 and n.strip() in script][:6]
    except Exception as e:
        log(f"title: fallback ({e})")
    log(f"title: {title}  |  names: {', '.join(names) or '—'}")
    return title, names

# ---------- Gemini TTS (premium voice) ----------
# Free-tier quotas are per model (3 requests/min, 10 requests/day each), so the models below are
# used in order: a recap goes to the first model with enough requests left today.
GEMINI_TTS_MODELS = ["gemini-3.8-flash-tts"]
# Google's own figure, read off a 429: "limit: 20 ... requests per day limit exceeded on Free
# Tier". It is counted PerProjectPerModel, not per key - so keys that share a Google Cloud project
# share one allowance of 20, and the usable total is 20 x (number of projects), not x (number of
# keys). Nothing in the API says which project a key belongs to, so a key is only known to be out
# when Google says so.
GEMINI_DAILY = 20
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{}:generateContent"
GEMINI_VOICES = {"male": "Charon", "female": "Kore"}
ENGINE_CPS = {"edge": 15.0, "gemini": 15.0}   # legacy default; the per-language cps in LANGS wins
GEMINI_CHUNK_CHARS = 2200                      # ~2.5 min of audio per request -> ~3 requests per recap
GEMINI_USAGE_FILE = os.path.join(HERE, ".gemini_usage.json")

def _pacific_day():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo("America/Los_Angeles")).strftime("%Y-%m-%d")   # quota resets at PT midnight

def gemini_usage():
    """{"day":<pacific>, "used":{<keyid>:{<model>:count}}}. Quota is per key (project) per model."""
    try:
        u = json.load(open(GEMINI_USAGE_FILE))
    except Exception:
        u = {}
    if u.get("day") != _pacific_day():
        u = {"day": _pacific_day(), "used": {}}
    used = u.setdefault("used", {})
    if used and all(isinstance(v, int) for v in used.values()):   # migrate old flat {model:int} format
        ks = gemini_keys()
        u["used"] = {_kid(ks[0]): used} if ks else {}
    return u

def gemini_count(key, model, full=False):
    u = gemini_usage()
    d = u["used"].setdefault(_kid(key), {})
    d[model] = GEMINI_DAILY if full else d.get(model, 0) + 1
    json.dump(u, open(GEMINI_USAGE_FILE, "w"))

def gemini_pick(needed, skip=()):
    """First (key, model) with >= `needed` free requests left today; (None, None) if none. `skip` holds
    already-tried (key, model) pairs."""
    used = gemini_usage()["used"]
    for key in gemini_keys():
        ku = used.get(_kid(key), {})
        for m in GEMINI_TTS_MODELS:
            if (key, m) not in skip and ku.get(m, 0) + needed <= GEMINI_DAILY:
                return key, m
    return None, None

def gemini_keys():
    """All Gemini API keys, in order: env first, then .gemini_keys (one per line), then .gemini_key.
    Each free key is a separate project with its own 10 TTS requests/day, so more keys = more quota."""
    keys, seen = [], set()
    def add(k):
        k = k.strip()
        if k and k not in seen:
            seen.add(k); keys.append(k)
    add(os.environ.get("GEMINI_API_KEY", ""))
    for fn in (".gemini_keys", ".gemini_key"):
        p = os.path.join(HERE, fn)
        if os.path.exists(p):
            for line in open(p):
                add(line)
    return keys

def _kid(key):
    import hashlib
    return hashlib.sha1(key.encode()).hexdigest()[:8]

def gemini_key():
    """The first key, used for text generation (no daily cap, only a per-minute one)."""
    ks = gemini_keys()
    return ks[0] if ks else ""

def gemini_tts(text, voice, style, out_wav, workdir, tag, model, key=None):
    """One Gemini TTS request -> 24 kHz mono wav. Waits on per-minute limits.
    Returns True, "quota" (daily quota used up) or False."""
    if key is None:
        key = gemini_key()
    import base64
    body = {"contents": [{"parts": [{"text": style + "\n\n" + text}]}],
            "generationConfig": {"responseModalities": ["AUDIO"],
                                 "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice}}}}}
    bpath = os.path.join(workdir, f"gtts_{tag}.json")
    with open(bpath, "w") as f:
        json.dump(body, f, ensure_ascii=False)
    empties = 0
    for attempt in range(6):
        r = subprocess.run(["curl", "-s", "--max-time", "600", "-w", "\n%{http_code}", GEMINI_URL.format(model),
                            "-H", f"x-goog-api-key: {key}", "-H", "Content-Type: application/json",
                            "--data", f"@{bpath}"], capture_output=True, text=True)
        txt, _, code = r.stdout.rpartition("\n")
        if code == "200":
            gemini_count(key, model)
            try:
                part = json.loads(txt)["candidates"][0]["content"]["parts"][0]["inlineData"]
                raw = base64.b64decode(part["data"])
            except Exception:
                empties += 1
                log(f"Gemini TTS: no audio in reply ({txt[:150]}) — try {empties}/3")
                if empties >= 3:
                    return False
                time.sleep(3)
                continue
            if raw[:4] == b"RIFF":
                open(out_wav, "wb").write(raw)
            else:                                   # raw 16-bit PCM
                with wave.open(out_wav, "wb") as wf:
                    wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(24000); wf.writeframes(raw)
            return True
        if code in ("429", "500", "503"):
            if "PerDay" in txt:
                gemini_count(key, model, full=True)
                log(f"Gemini TTS: {model} daily free quota used up")
                return "quota"
            m = re.search(r"retry in ([\d.]+)s", txt)
            wait = min(float(m[1]) + 1 if m else 15 * (attempt + 1), 90)
            log(f"Gemini TTS: rate limit, waiting {wait:.0f}s")
            time.sleep(wait)
            continue
        log(f"Gemini TTS error HTTP {code}: {txt[:200]}")
        return False
    return False

def _syl(t):
    """Rough Burmese syllable count (consonant starts that are not stacked/final) - a better pace proxy than characters."""
    return max(1, len(re.findall(r"[\u1000-\u1021\u1025-\u1027\u1029\u102A](?![\u103A\u1039])", re.sub(r"\u1039.", "", t))))

def heard_sentence_times(wav, sents, workdir, tag):
    """Ask Gemini to listen to the recording and give each numbered sentence's start/end (seconds). None on failure.
    Only an estimate (+-0.5 s): the caller snaps it to real pauses."""
    import base64, urllib.request, urllib.error
    mp3 = os.path.join(workdir, f"hear_{tag}.mp3")
    run(["ffmpeg", "-y", "-v", "error", "-i", wav, "-ac", "1", "-b:a", "64k", mp3])
    data = base64.b64encode(open(mp3, "rb").read()).decode()
    prompt = ("This audio is a Burmese narrator reading the numbered sentences below, in order, with pauses between them. "
              "For EVERY sentence give the time in seconds (1 decimal) when the narrator starts saying it and when she/he "
              "finishes it. Use the sentence TEXT to decide: a short breath inside a sentence is not a sentence boundary. "
              'Reply JSON only: {"t":[{"n":1,"start":0.0,"end":3.4}]}\n\n' +
              "\n".join(f"{i + 1}. {x}" for i, x in enumerate(sents)))
    body = json.dumps({"contents": [{"parts": [{"inline_data": {"mime_type": "audio/mpeg", "data": data}}, {"text": prompt}]}],
                       "generationConfig": {"temperature": 0, "maxOutputTokens": 8000, "responseMimeType": "application/json"}}).encode()
    for model in ("gemini-flash-latest", "gemini-3-flash-preview", "gemini-2.5-flash"):
        for key in gemini_keys():
            try:
                req = urllib.request.Request(
                    f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}",
                    body, {"Content-Type": "application/json"})
                j = json.load(urllib.request.urlopen(req, timeout=240))
                txt = "".join(p.get("text", "") for p in j["candidates"][0]["content"]["parts"] if not p.get("thought"))
                t = sorted(json.loads(txt)["t"], key=lambda x: int(x["n"]))
                if [int(x["n"]) for x in t] != list(range(1, len(sents) + 1)):
                    continue
                st = [float(x["start"]) for x in t]; en = [float(x["end"]) for x in t]
                if all(b >= a for a, b in zip(st, st[1:])):
                    return st, en
            except Exception:
                continue
    return None

def split_by_silence(wav, sents, workdir, tag):
    """Cut a multi-sentence recording into one wav per sentence at the pauses nearest to where
    each sentence should end (by character share)."""
    dur = media_info(wav)["dur"]
    r = subprocess.run(["ffmpeg", "-nostats", "-i", wav, "-af", "silencedetect=n=-38dB:d=0.12",
                        "-f", "null", "-"], capture_output=True, text=True)
    st = [float(x) for x in re.findall(r"silence_start: ([\d.]+)", r.stderr)]
    en = [float(x) for x in re.findall(r"silence_end: ([\d.]+)", r.stderr)]
    sil = list(zip(st, en + [dur] * (len(st) - len(en))))
    lead = sil[0][1] if sil and sil[0][0] < 0.05 else 0.0
    tail = sil[-1][0] if sil and sil[-1][1] >= dur - 0.05 else dur
    inner = []
    for a, b in sil:                                   # merge pauses split by a tiny blip
        if a > lead + 0.05 and b < tail - 0.05:
            if inner and a - inner[-1][1] < 0.1:
                inner[-1] = (inner[-1][0], b)
            else:
                inner.append((a, b))
    L = [_syl(x) for x in sents]
    tot, n, m = sum(L) or 1, len(sents), len(inner)
    exp = [lead + (tail - lead) * sum(L[:i + 1]) / tot for i in range(n - 1)]
    unit = (tail - lead) / max(n, 1)                   # average sentence length (s)
    bonus = 4.0
    heard = heard_sentence_times(wav, sents, workdir, tag) if n > 1 else None
    if heard:
        st, en = heard
        guess = [(min(en[i], st[i + 1]) + st[i + 1]) / 2 for i in range(n - 1)]
        shift = sum(abs(a - b) for a, b in zip(guess, exp)) / max(len(guess), 1)
        # Gemini's timings are trusted over the length guess, so check they are self-consistent first:
        # a sentence that ends up far shorter than its text needs leaves its subtitle flashing unreadably.
        edges = [lead] + guess + [tail]
        ratio = [(edges[i + 1] - edges[i]) / max((tail - lead) * L[i] / tot, 0.01) for i in range(n)]
        # a non-positive span means Gemini's times ran backwards: treat it as the worst possible
        worst = min([max(r, 0.0) for r in ratio] + [1 / r for r in ratio if r > 0])
        off = sum(1 for r in ratio if not 0.4 <= r <= 2.5)
        # one sentence squeezed to a third of the time its text needs is enough to make a cue unreadable
        if worst < 0.3 or off > max(1, n // 5):
            log(f"sentence alignment ({tag}): Gemini's timing disagrees with the text "
                f"({off}/{n} sentences off, worst {worst:.2f}x) - using the length-based guess instead")
            heard = None
        else:
            log(f"sentence alignment ({tag}): Gemini listened to the audio "
                f"(differs {shift:.1f}s on average from the length-based guess)")
            exp, unit, bonus = guess, 1.0, 1.0
    if not heard:
        log(f"sentence alignment ({tag}): using the length-based guess")
    def cost(i, j):                                    # far from expected = bad, long pause = good
        a, b = inner[j]
        return (((a + b) / 2 - exp[i]) / unit) ** 2 - bonus * (b - a)
    cuts = list(exp)
    if 0 < n - 1 <= m:                                 # DP: best ordered choice of n-1 pauses
        INF = float("inf")
        dp = [[INF] * m for _ in range(n - 1)]
        bk = [[-1] * m for _ in range(n - 1)]
        for j in range(m):
            dp[0][j] = cost(0, j)
        for i in range(1, n - 1):
            best, arg = INF, -1
            for j in range(i, m):
                if dp[i - 1][j - 1] < best:
                    best, arg = dp[i - 1][j - 1], j - 1
                if best < INF:
                    dp[i][j] = best + cost(i, j); bk[i][j] = arg
        j = min(range(m), key=lambda x: dp[n - 2][x])
        picks = []
        for i in range(n - 2, -1, -1):
            picks.append(j); j = bk[i][j]
        cuts = [sum(inner[j]) / 2 for j in reversed(picks)]
    edges = [0.0] + cuts + [dur]
    # A chosen pause can still leave one sentence far less audio than its text needs - it then reads
    # at twice the voice's pace on screen. Give every sentence at least 60% of its share, taking the
    # time from the longest neighbour, which has slack by definition.
    # characters, not syllables: what we are protecting is how fast the subtitle has to be read
    C = [max(len(x), 1) for x in sents]
    want = [(tail - lead) * x / sum(C) for x in C]
    widened = []
    for _ in range(n):
        short = [i for i in range(n) if edges[i + 1] - edges[i] < 0.59 * want[i] and i not in widened]
        if not short:
            break
        i = min(short, key=lambda k: (edges[k + 1] - edges[k]) / max(want[k], 0.01))
        had = (edges[i + 1] - edges[i]) / max(want[i], 0.01)
        need = 0.6 * want[i] - (edges[i + 1] - edges[i])
        nb = [k for k in (i - 1, i + 1) if 0 <= k < n]
        k = max(nb, key=lambda k: (edges[k + 1] - edges[k]) - want[k], default=None)
        spare = (edges[k + 1] - edges[k]) - want[k] if k is not None else 0.0
        widened.append(i)                 # attempted: do not consider it again, even if it cannot be fixed
        if k is None or spare <= 0.05:
            continue                      # no neighbour can lend: leave this one, try the next
        take = min(need, spare)
        edges[i if k < i else i + 1] += -take if k < i else take
        log(f"sentence {i} had {100 * had:.0f}% of the time its text needs - "
            f"widened to {100 * (edges[i + 1] - edges[i]) / max(want[i], 0.01):.0f}% from the neighbour")
    trim = ("silenceremove=start_periods=1:start_threshold=-45dB,areverse,"
            "silenceremove=start_periods=1:start_threshold=-45dB,areverse")
    outs = []
    for i in range(n):
        o = os.path.join(workdir, f"g_{tag}_{i:02d}.wav")
        run(["ffmpeg", "-y", "-v", "error", "-i", wav, "-ss", f"{edges[i]:.3f}", "-to", f"{edges[i+1]:.3f}",
             "-af", trim, "-ac", "1", "-ar", "24000", "-c:a", "pcm_s16le", o])
        outs.append(o)
    return outs

def beat(sent, last, para_end):
    """How long to leave after a sentence, as a multiple of the base gap.

    A narrator who leaves the same gap after every sentence sounds like a machine reading a list.
    The gaps that matter are the ones that carry meaning: a question wants to hang in the air
    before it is answered, and the end of a scene wants a breath before the next one starts.
    """
    if last:
        return 4.0
    if para_end:
        return 3.0
    ask = LANG.get("ask_re")
    if ask and re.search(ask, sent.strip()):
        return 2.4                     # let the question land before answering it
    if len(sent.strip()) <= 28:
        return 1.7                     # a short line is a beat - give it one
    return 1.0

GEMINI_STYLES = {
    "A": ("You are the narrator of a {lang} movie-recap channel with a large audience, and the one "
          "thing that keeps them watching is that you never sound like you are reading. Perform this "
          "in {lang}:\n"
          "- Vary the pace. Press forward through action. Slow down and drop your voice on a death, "
          "a betrayal or a reveal, and let the important word land.\n"
          "- Lean on the word that carries the sentence; throw away the words that do not.\n"
          "- Lift at the end of a question. Fall at the end of a statement. Never sing the same "
          "shape twice in a row.\n"
          "- Sound interested in what happens next, because the audience takes that from you.\n"
          "Each line is one sentence: pause for about a second at the end of every line. "
          "Read only the text, with no commentary."),
    "B": ("Perform this in {lang} the way someone tells a friend a story they cannot wait to get to the "
          "end of - warm, close, like you are leaning in:\n"
          "- Drop almost to a whisper on the shocking part, then come back up.\n"
          "- Let the pace run away a little in the chase, and pull right back before the turn.\n"
          "- Break the rhythm. Rush a clause, then stop. Nothing metronomic.\n"
          "- Sound like you want them to hear the next line, not like you are getting through it.\n"
          "Each line is one sentence: pause for about a second at the end of every line. "
          "Read only the text, with no commentary."),
}
GEMINI_ALL_VOICES = ("Charon", "Fenrir", "Orus", "Kore")

def gemini_voiceover(sents, para_end, female, workdir, voice="", style_key="A"):
    """Premium Burmese narration with Gemini TTS, ~2.5 min per request; one wav per sentence.
    Returns None (caller falls back to edge-tts) if any request fails."""
    voice = voice or GEMINI_VOICES["female" if female else "male"]
    base_style = GEMINI_STYLES.get(style_key, GEMINI_STYLES["A"]).format(lang=LANG["name"])
    chunks, cur = [], []
    for i, s_ in enumerate(sents):
        cur.append(i)
        size = sum(len(sents[j]) for j in cur)
        if (para_end[i] and size >= GEMINI_CHUNK_CHARS * 0.6) or size >= GEMINI_CHUNK_CHARS:
            chunks.append(cur); cur = []
    if cur:
        chunks.append(cur)
    tried, errors = [], 0
    while True:
        key, model = gemini_pick(len(chunks), skip=tried)
        if not key:
            log(f"Gemini TTS: no key/model has {len(chunks)} free requests left today "
                f"({len(gemini_keys())} key(s); resets at midnight US Pacific)")
            return None
        tried.append((key, model))
        log(f"Gemini TTS ({model}, voice {voice}, key …{_kid(key)}): "
            f"{len(sents)} sentences in {len(chunks)} requests")
        files, failed = [], None
        for k, idx in enumerate(chunks):
            style = (base_style
                     + (" Deliver the first sentence as a gripping hook." if k == 0 else "")
                     + (" Close the story calmly at the end." if k == len(chunks) - 1 else ""))
            wav = os.path.join(workdir, f"gtts_{k:02d}.wav")
            ok = gemini_tts("\n".join(sents[j] for j in idx), voice, style, wav, workdir, f"{k:02d}", model, key)
            if ok is not True:
                failed = ok; break
            files += split_by_silence(wav, [sents[j] for j in idx], workdir, f"{k:02d}")
            log(f"Gemini TTS: part {k + 1}/{len(chunks)} done")
        if failed is None:
            return files
        if failed != "quota":
            errors += 1
            if errors >= 3:
                return None        # keeps failing: give up on Gemini for this recap
            log(f"Gemini TTS failed — retrying the whole narration with another key/model ({errors}/3)")
        # quota ran out mid-way: redo the whole narration with the next model (one voice per recap)

# ---------- 5. voiceover ----------
def split_sentences(text):
    parts = re.split(LANG["sent_re"], text.replace("\n", " "))
    return [p.strip() for p in parts if len(p.strip()) > 1]

QUESTION_RE = re.compile(r"(လား|လဲ|နည်း|မလား|ဘူးလား)\s*[။?]?$|\?\s*$")

def prosody(i, n, sentence, base_rate):
    """Per-sentence delivery: slower hook and ending, raised pitch on questions."""
    rate, pitch = base_rate, 0
    if i == 0:
        rate -= 6                       # hook: slow and clear
    if i == n - 1:
        rate -= 8                       # closing line
    if QUESTION_RE.search(sentence):
        rate -= 3; pitch += 8           # questions rise
    return f"{rate:+d}%", f"{pitch:+d}Hz"

def _is_syllable_start(s, i):
    """True if s[i] starts a new syllable of the output language (a safe place to cut a line)."""
    if i <= 0 or i >= len(s):
        return False
    c = s[i]
    if c == " ":
        return True
    if LANG_CODE == "km":
        if not ("\u1780" <= c <= "\u17A2"):              # a Khmer consonant opens a cluster
            return False
        if s[i - 1] == "\u17D2":                          # COENG: this consonant is subscripted
            return False
        if i + 1 < len(s) and s[i + 1] == "\u17D2":       # a subscript follows: keep them together
            return False
        return True
    if LANG_CODE == "en":
        return False                                     # English only ever breaks at spaces
    if not ("\u1000" <= c <= "\u1021" or "\u1023" <= c <= "\u102A"):
        return False
    if s[i - 1] == "\u1039":                              # stacked consonant
        return False
    if i + 1 < len(s) and s[i + 1] in "\u103A\u1039":     # final consonant / stacker
        return False
    return True

def sub_chunks(sentence, maxc=70):
    """Split one sentence into subtitle cues of <= maxc chars, at ၊ / spaces / syllables."""
    pieces = []
    for p in [x.strip() for x in re.split(LANG["clause_re"], sentence) if x.strip()]:
        while len(p) > maxc:
            cut = p.rfind(" ", 0, maxc)
            if cut < maxc * 0.4:
                cut = next((i for i in range(maxc, int(maxc * 0.4), -1)
                            if _is_syllable_start(p, i)), cut if cut > 0 else maxc)
            pieces.append(p[:cut].strip())
            p = p[cut:].strip()
        if p:
            pieces.append(p)
    out = []
    for p in pieces:
        if out and len(out[-1]) + 1 + len(p) <= maxc:
            out[-1] += " " + p
        else:
            out.append(p)
    return out

MIN_CUE_SEC = 1.2
MAX_CPS = 24.0        # characters per second a viewer can still read off a subtitle
# How fast a clip may be played to cover more of its scene. A feature film is always far longer
# than its recap, so nearly every clip ends up at this cap - and at 1.25x people visibly walk and
# talk too fast, which reads as the picture running ahead of the voice. Showing less of each
# scene is the better trade.
MAX_SPEED = 1.12
HD_CRF = 20           # YouTube re-encodes anyway; 18 only tripled the upload size

def srt_time(sec):
    ms = int(round(sec * 1000))
    h, ms = divmod(ms, 3600000); m, ms = divmod(ms, 60000); s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"

def clip_edges(wav, dur):
    """(lead, end, pauses) of one sentence clip: where the voice starts, where it stops, and midpoints of the audible pauses
    in between. The clip itself carries half a pause of silence on each side."""
    r = subprocess.run(["ffmpeg", "-nostats", "-i", wav, "-af", "silencedetect=n=-38dB:d=0.1", "-f", "null", "-"],
                       capture_output=True, text=True)
    st = [float(x) for x in re.findall(r"silence_start: ([\d.]+)", r.stderr)]
    en = [float(x) for x in re.findall(r"silence_end: ([\d.]+)", r.stderr)]
    iv = [(a, en[i] if i < len(en) else dur) for i, a in enumerate(st)]
    lead, end = 0.0, dur
    if iv and iv[0][0] < 0.05:
        lead = iv[0][1]; iv = iv[1:]
    if iv and iv[-1][1] >= dur - 0.05:
        end = iv[-1][0]; iv = iv[:-1]
    if end - lead < 0.3:
        return 0.0, dur, []
    return lead, end, [(a + b) / 2 for a, b in iv if lead + 0.25 < (a + b) / 2 < end - 0.25]

def cue_bounds(chunks, d, pauses):
    """Cue boundaries inside one sentence: share of syllables, snapped to a real pause when one is within 0.5 s."""
    w = [_syl(c) for c in chunks]; tot = sum(w) or 1
    out, acc, last = [0.0], 0, 0.0
    for k in range(len(chunks) - 1):
        acc += w[k]
        t = d * acc / tot
        near = [p for p in pauses if abs(p - t) <= 0.5 and p > last + 0.3]
        if near:
            t = min(near, key=lambda p: abs(p - t))
        out.append(t); last = t
    out.append(d)
    # Syllables set the pace of the voice, characters set the pace of reading: snapping to a pause can
    # leave one cue with far too little time for its text. Shift boundaries to keep each under MAX_CPS.
    need = [len(c) / MAX_CPS for c in chunks]
    if sum(need) > d:
        # the sentence is spoken faster than anyone reads: at least give every cue the same
        # characters-per-second instead of leaving one of them three times worse than the rest
        cl = [len(c) for c in chunks] or [1]
        acc, cum = [0.0], 0
        for x in cl[:-1]:
            cum += x
            acc.append(d * cum / sum(cl))
        acc.append(d)
        return acc
    for _ in range(len(chunks)):
        tight = [i for i in range(len(chunks)) if out[i + 1] - out[i] < need[i] - 1e-6]
        if not tight:
            break
        i = min(tight, key=lambda k: (out[k + 1] - out[k]) - need[k])
        short = need[i] - (out[i + 1] - out[i])
        after = sum((out[k + 1] - out[k]) - need[k] for k in range(i + 1, len(chunks)))
        if i + 1 < len(chunks) and after >= short:
            out[i + 1] += short                      # push the next boundary later
        elif i > 0:
            out[i] -= short                          # or start this cue earlier
        else:
            break
        out = sorted(out)
    return out

async def _tts_all(sents, voice, styles, workdir):
    import edge_tts
    sem = asyncio.Semaphore(6)
    async def one(i, s):
        p = os.path.join(workdir, f"tts_{i:03d}.mp3")
        rate, pitch = styles[i]
        async with sem:
            for attempt in range(3):
                try:
                    await edge_tts.Communicate(s, voice, rate=rate, pitch=pitch).save(p)
                    return p
                except Exception:
                    if attempt == 2:
                        raise
                    await asyncio.sleep(2)
    return await asyncio.gather(*(one(i, s) for i, s in enumerate(sents)))

def voiceover(sents, para_end, voice, rate, gap, workdir, engine="edge", female=False,
              gvoice="", gstyle="A"):
    """Returns (norm_wav, mp3, srt, total, spans, cues, engine_used). spans[i] = (start, end incl. pause)."""
    if not sents:
        die("no sentences to narrate")
    srcs, used = None, "edge"
    if engine == "gemini":
        srcs = gemini_voiceover(sents, para_end, female, workdir, gvoice, gstyle)
        if srcs:
            used = "gemini"
        else:
            log("Gemini TTS unavailable — falling back to edge-tts")
    if srcs is None:
        log(f"generating Burmese voiceover (edge-tts {voice}, rate {rate}, pause {gap}s / "
            f"{gap*3:.1f}s after paragraphs, expressive questions/hook/ending)")
        base = int(re.sub(r"[^\d\-+]", "", rate) or 0)
        styles = [prosody(i, len(sents), s, base) for i, s in enumerate(sents)]
        srcs = asyncio.run(_tts_all(sents, voice, styles, workdir))
    sr = 24000
    tempo = 1.0
    if used == "gemini":                     # keep the pace the script was sized for
        speech = sum(media_info(p)["dur"] for p in srcs) or 1
        cps = sum(len(x) for x in sents) / speech
        tempo = max(1.0, min(1.15, LANG["cps"] / cps))
        log(f"Gemini voice pace {cps:.1f} chars/s" + (f" -> sped up x{tempo:.2f}" if tempo > 1.01 else ""))
        record_cps(cps)
    frames, durs, gaps, paus = [], [], [], []
    for i, p in enumerate(srcs):
        w = os.path.join(workdir, f"tts_{i:03d}.wav")
        af = ["-af", f"atempo={tempo:.3f}"] if tempo > 1.01 else []
        run(["ffmpeg", "-y", "-v", "error", "-i", p, *af, "-ac", "1", "-ar", str(sr), "-c:a", "pcm_s16le", w])
        with wave.open(w) as wf:
            data = wf.readframes(wf.getnframes())
        g = gap * beat(sents[i], i == len(sents) - 1, para_end[i])
        frames.append(data + b"\x00\x00" * int(sr * g))
        durs.append(len(data) / 2 / sr)
        paus.append(clip_edges(w, durs[-1]) if used == "gemini" else (0.0, durs[-1], []))
        gaps.append(int(sr * g) / sr)
    raw = os.path.join(workdir, "narration_raw.wav")
    with wave.open(raw, "wb") as wf:
        wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(sr)
        wf.writeframes(b"".join(frames))
    norm = os.path.join(workdir, "narration.wav")
    run(["ffmpeg", "-y", "-v", "error", "-i", raw, "-af", "loudnorm=I=-16:TP=-1.5:LRA=11",
         "-ar", "48000", "-ac", "1", norm])
    mp3 = os.path.join(workdir, "narration.mp3")
    run(["ffmpeg", "-y", "-v", "error", "-i", norm, "-b:a", "128k", mp3])

    srt = os.path.join(workdir, "subs.srt")
    spans, cues, t = [], [], 0.0
    with open(srt, "w") as f:
        for s, d, g, pz in zip(sents, durs, gaps, paus):
            chunks = sub_chunks(s)
            total_len = sum(_syl(c) for c in chunks)
            # Merge a cue that would flash for < 1.2 s into its neighbour - but only while the merged
            # cue stays readable: merging adds text without adding time, so past MAX_CPS it makes the
            # subtitle worse than the flash it was fixing.
            while len(chunks) > 1:
                short = [i for i, c in enumerate(chunks) if d * _syl(c) / total_len < MIN_CUE_SEC]
                if not short:
                    break
                i = short[0]
                j = i - 1 if i > 0 and (i == len(chunks) - 1 or len(chunks[i - 1]) <= len(chunks[i + 1])) else i + 1
                a, b = sorted((i, j))
                merged = chunks[a] + " " + chunks[b]
                if len(merged) / max(d * _syl(merged) / total_len, 0.01) > MAX_CPS:
                    break
                chunks[a:b + 1] = [merged]
            lead, vend, inner = pz
            bnd = [lead + x for x in cue_bounds(chunks, vend - lead, [q - lead for q in inner])]
            bnd[0] = max(0.0, lead - 0.12)               # appear a breath before the voice, not in the pause before it
            bnd[-1] = min(d + g, vend + 0.25)
            for c, a, b in zip(chunks, bnd, bnd[1:]):
                cues.append([t + a, t + b, c])
            spans.append((t, t + d + g))
            t += d + g
        for i in range(len(cues) - 1):                   # no blank flicker between neighbouring cues
            if 0 < cues[i + 1][0] - cues[i][1] < 1.2:
                cues[i][1] = cues[i + 1][0]
        cues = [tuple(c) for c in cues]
        for n, (a, b, c) in enumerate(cues, 1):
            f.write(f"{n}\n{srt_time(a)} --> {srt_time(b)}\n{c}\n\n")
    log(f"voiceover ({used}): {len(sents)} sentences, {len(cues)} subtitle cues, {t:.1f}s")
    return norm, mp3, srt, t, spans, cues, used

# ---------- 6. render ----------
FPS = 30
HOOK_SEC = 4.0
OUTRO_SEC = 4.0
MUSIC_DIR = os.path.join(HERE, "music")
BRAND_DIR = os.path.join(HERE, "brand")
YELLOW = "&H0000D7FF"          # ASS colours are &HAABBGGRR
CUT = "pan=stereo|c0=c0-c1|c1=c1-c0"   # centre-cut: removes centre-panned speech

def measure_lufs(path, af):
    r = subprocess.run(["ffmpeg", "-nostats", "-i", path, "-vn", "-af", f"{af},ebur128",
                        "-f", "null", "-"], capture_output=True, text=True)
    m = re.findall(r"I:\s+(-?[\d.]+) LUFS", r.stderr)
    return float(m[-1]) if m else -99.0

def load_brand():
    b = {"channel": "", "outro_text": LANG["outro"], "intro_text": "", "corner_logo": True}
    try:
        cfg = json.load(open(os.path.join(BRAND_DIR, "brand.json")))
        # outro_text and intro_text may be one string (the Burmese channel's own) or {lang: text}
        for field, fallback in (("outro_text", LANG["outro"]), ("intro_text", "")):
            v = cfg.pop(field, None)
            if isinstance(v, dict):
                b[field] = v.get(LANG_CODE, fallback)
            elif isinstance(v, str) and LANG_CODE == "my":
                b[field] = v
        b.update(cfg)
    except Exception:
        pass
    logo = os.path.join(BRAND_DIR, "logo.png")
    b["logo"] = logo if os.path.isfile(logo) else ""
    return b

def pick_music(seed):
    if not os.path.isdir(MUSIC_DIR):
        return ""
    files = sorted(f for f in os.listdir(MUSIC_DIR)
                   if f.lower().endswith((".mp3", ".m4a", ".wav", ".ogg", ".flac", ".opus")))
    if not files:
        return ""
    return os.path.join(MUSIC_DIR, files[sum(map(ord, seed)) % len(files)])

def content_end(video, dur, crop_vf="", tail=25.0):
    """End of real content: drops a frozen/static end card (e.g. a 'follow me' screen) at the end."""
    if dur < tail * 2:
        return dur
    r = subprocess.run(["ffmpeg", "-v", "info", "-ss", f"{dur - tail:.2f}", "-i", video, "-an",
                        "-vf", (crop_vf + "," if crop_vf else "") + "freezedetect=n=0.003:d=0.8",
                        "-f", "null", "-"],
                       capture_output=True, text=True)
    starts = [float(x) for x in re.findall(r"freeze_start: ([\d.]+)", r.stderr)]
    ends = [float(x) for x in re.findall(r"freeze_end: ([\d.]+)", r.stderr)]
    if starts and (len(ends) < len(starts) or ends[-1] >= tail - 0.5):
        cut = dur - tail + starts[-1]
        if dur - cut > 0.5:
            log(f"source ends with {dur - cut:.1f}s of still frames — using footage up to {mmss(cut)}")
            return cut
    return dur

def find_hook(video, src, stereo, length=HOOK_SEC):
    """Start time of the most energetic `length` seconds (music/SFX peak) — the teaser."""
    win = 0.5
    af = (CUT + "," if stereo else "") + \
        f"aresample=8000,asetnsamples=n={int(8000*win)}:p=0,astats=metadata=1:reset=1," \
        "ametadata=mode=print:key=lavfi.astats.Overall.RMS_level:file=-"
    r = subprocess.run(["ffmpeg", "-v", "error", "-i", video, "-vn", "-af", af, "-f", "null", "-"],
                       capture_output=True, text=True)
    lv = []
    for v in re.findall(r"RMS_level=(-?[\d.]+|-inf)", r.stdout):
        lv.append(-120.0 if v == "-inf" else float(v))
    k = int(length / win)
    lo, hi = int(src * 0.08 / win), int((src * 0.92 - length) / win)
    if len(lv) < k or hi <= lo:
        return max(0.0, min(src * 0.6, src - length))
    best = max(range(lo, min(hi, len(lv) - k)), key=lambda i: sum(lv[i:i + k]))
    return best * win

def plan_segments(spans, anchors, src, offset):
    """One source clip per narration sentence. Each clip starts at the scene the sentence talks
    about, sped 0.85-1.12x to fill the sentence; merged when consecutive and continuous."""
    plan, cursor = [], 0.0
    for i, (t0, t1) in enumerate(spans):
        n = t1 - t0
        a = anchors[i]
        nxt = anchors[i + 1] if i + 1 < len(anchors) else src
        start = cursor if (a < cursor < a + 8) else a      # no tiny rewinds; big jumps = new scene
        avail = nxt - start
        speed = min(MAX_SPEED, max(0.85, avail / n)) if avail > 0.3 else 1.0
        speed = round(speed * 20) / 20
        need = n * speed
        if start + need > src:
            start = max(0.0, src - need)
        if plan and abs(plan[-1]["src_end"] - start) < 0.05 and plan[-1]["speed"] == speed:
            plan[-1]["t1"] = t1 + offset
            plan[-1]["src_end"] = start + need
        else:
            plan.append({"t0": t0 + offset, "t1": t1 + offset, "start": start,
                         "speed": speed, "src_end": start + need})
        cursor = start + need
    return plan

def nframes(t0, t1):
    return int(round(t1 * FPS)) - int(round(t0 * FPS))

def make_clip(video, seg, vf_base, af_base, has_audio, out):
    sp, n = seg["speed"], nframes(seg["t0"], seg["t1"])
    dur = n / FPS
    # -map/-sn: a source with subtitle or data tracks would otherwise carry them into the clip, and
    # their original timestamps make the container far longer than the clip, which breaks concat.
    cmd = ["ffmpeg", "-y", "-v", "error", "-threads", "2",
           "-ss", f"{seg['start']:.3f}", "-t", f"{dur * sp + 1:.3f}", "-i", video,
           "-map", "0:v:0", "-sn", "-dn",
           "-vf", f"setpts=(PTS-STARTPTS)/{sp},fps={FPS},{vf_base},tpad=stop_mode=clone:stop=-1",
           "-frames:v", str(n), "-c:v", "libx264", "-preset", "veryfast", "-crf", "16"]
    if has_audio:
        cmd += ["-map", "0:a:0",
                "-af", f"asetpts=PTS-STARTPTS,{af_base},atempo={sp},apad,atrim=end={dur:.4f}",
                "-c:a", "pcm_s16le"]
    run(cmd + [out])
    return out

def make_outro(video, at, vf_base, has_audio, t0, workdir):
    png = os.path.join(workdir, "outro.png")
    run(["ffmpeg", "-y", "-v", "error", "-ss", f"{at:.2f}", "-i", video, "-vf", vf_base,
         "-frames:v", "1", png])
    out = os.path.join(workdir, "clip_outro.mkv")
    n = nframes(t0, t0 + OUTRO_SEC)
    cmd = ["ffmpeg", "-y", "-v", "error", "-loop", "1", "-framerate", str(FPS), "-i", png]
    if has_audio:
        cmd += ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
    cmd += ["-vf", "boxblur=14:2,eq=brightness=-0.28,format=yuv420p", "-frames:v", str(n),
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "16"]
    if has_audio:
        cmd += ["-af", f"atrim=end={n / FPS:.4f}", "-c:a", "pcm_s16le"]
    run(cmd + [out])
    return out

def ass_time(sec):
    cs = int(round(sec * 100))
    h, cs = divmod(cs, 360000); m, cs = divmod(cs, 6000); s, cs = divmod(cs, 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"

def ass_header(W, H, styles):
    return ("[Script Info]\nScriptType: v4.00+\nWrapStyle: 0\nScaledBorderAndShadow: yes\n"
            f"PlayResX: {W}\nPlayResY: {H}\n\n[V4+ Styles]\n"
            "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
            "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
            "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n" + "".join(styles) +
            "\n[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n")

def style(name, font, size, colour, outline, shadow, align, margin_v, margin_lr=20, box=False):
    """box=True draws the text on a tinted plate (BorderStyle 3), which keeps it readable over a
    bright or busy frame; `outline` then sets the padding around the glyphs instead of a stroke."""
    return (f"Style: {name},{font},{size},{colour},&H000000FF,&H00000000,"
            f"{'&H60000000' if box else '&H96000000'},"
            f"-1,0,0,0,100,100,0,0,{3 if box else 1},{outline},{shadow},{align},"
            f"{margin_lr},{margin_lr},{margin_v},1\n")

def highlight(text, names):
    for nm in sorted(names, key=len, reverse=True):
        text = text.replace(nm, "\x00" + nm + "\x01")
    return text.replace("\x00", "{\\c" + YELLOW + "&}").replace("\x01", "{\\r}")

def write_ass(path, cues, W, H, band, offset, title, outro_t0, end, names, brand):
    fs = round(H * 0.085)
    two_lines = fs * 1.9
    margin_v = int(max(H * 0.02, (band - two_lines) / 2)) if band else int(H * 0.06)
    fn, fb = LANG["font"], LANG["font_bold"]
    styles = [style("Sub", fn, fs, "&H00FFFFFF", max(6, round(H / 60)), 0, 2, margin_v, box=True),
              style("Title", fb, round(H * 0.13), YELLOW, max(3, round(H / 110)),
                    2, 5, 0, int(W * 0.06)),
              style("Small", fn, round(H * 0.07), "&H00FFFFFF", 2, 1, 2, int(H * 0.10))]
    ev = [f"Dialogue: 1,{ass_time(0.15)},{ass_time(offset - 0.1)},Title,,0,0,0,,"
          f"{{\\fad(350,350)\\blur1}}{title}"]
    for a, b, c in cues:
        ev.append(f"Dialogue: 0,{ass_time(a + offset)},{ass_time(b + offset)},Sub,,0,0,0,,"
                  f"{highlight(c, names)}")
    outro = brand["outro_text"] + (f"\\N{{\\c{YELLOW}&}}{brand['channel']}" if brand["channel"] else "")
    ev.append(f"Dialogue: 1,{ass_time(outro_t0 + 0.2)},{ass_time(end)},Small,,0,0,0,,"
              f"{{\\fad(300,300)}}{outro}")
    if not brand["logo"]:
        ev.append(f"Dialogue: 1,{ass_time(outro_t0 + 0.2)},{ass_time(end)},Title,,0,0,0,,"
                  f"{{\\fad(300,300)}}{title}")
    with open(path, "w") as f:
        f.write(ass_header(W, H, styles) + "\n".join(ev) + "\n")

def split_title(title):
    """Break a Burmese title into two balanced lines at word spaces."""
    words = title.split()
    if len(words) < 2:
        return [title]
    cut = min(range(1, len(words)),
              key=lambda i: abs(len(" ".join(words[:i])) - len(" ".join(words[i:]))))
    return [" ".join(words[:cut]), " ".join(words[cut:])]

def _luma(vid, t, vf):
    r = subprocess.run(["ffmpeg", "-v", "info", "-ss", f"{t:.2f}", "-i", vid, "-frames:v", "1", "-vf",
                        (vf + "," if vf else "") + "scale=160:-2,signalstats,metadata=print:key=lavfi.signalstats.YAVG",
                        "-f", "null", "-"], capture_output=True, text=True)
    m = re.search(r"YAVG=([\d.]+)", r.stderr + r.stdout)
    return float(m[1]) if m else 0.0

def best_frame(vid, vf, lo, hi, n=16, extra=()):
    """Time of the best thumbnail frame: sharp (no motion blur), neither black nor blown out."""
    import random
    from concurrent.futures import ThreadPoolExecutor
    if hi <= lo:
        return max(lo, 0.0)
    cands = sorted(random.uniform(lo, hi) for _ in range(n)) + [t for t in extra if lo <= t <= hi]
    def score(t):
        y = _luma(vid, t, vf)
        if y < 35 or y > 220:
            return 0.0
        return _sharpness(vid, t, vf) * min(1.0, y / 70)
    with ThreadPoolExecutor(4) as ex:
        sc = list(ex.map(score, cands))
    return cands[max(range(len(cands)), key=lambda i: sc[i])]

def make_thumbnail(video, t, crop_vf, title, brand, out, workdir):
    """1920x1080 thumbnail: the frame at t (black bars trimmed, graded, sharpened), a smooth dark gradient,
    a big two-line title (white + gold, heavy outline), gold accent bar, RECAP tag and the channel logo."""
    W, H = 1920, 1080
    frame = os.path.join(workdir, "thumb_frame.png")
    pre = (crop_vf + "," if crop_vf else "")
    r = subprocess.run(["ffmpeg", "-v", "info", "-ss", f"{t:.2f}", "-t", "0.3", "-i", video, "-vf",
                        pre + "cropdetect=limit=28:round=2:reset=1", "-f", "null", "-"],
                       capture_output=True, text=True)
    bars = re.findall(r"crop=(\d+):(\d+):(\d+):(\d+)", r.stderr)
    trim = ""
    if bars:                       # drop letterbox bars, but never more than 30% of the picture
        w, h, x, y = map(int, bars[-1])
        full = subprocess.run(["ffmpeg", "-v", "info", "-ss", f"{t:.2f}", "-i", video, "-frames:v", "1", "-vf",
                               pre + "showinfo", "-f", "null", "-"], capture_output=True, text=True).stderr
        m = re.search(r"s:(\d+)x(\d+)", full)
        fw, fh = (int(m[1]), int(m[2])) if m else (0, 0)
        if m and w * h >= 0.7 * fw * fh and (w < fw or h < fh):
            trim = f"crop={w}:{h}:{x}:{y},"
    run(["ffmpeg", "-y", "-v", "error", "-ss", f"{t:.2f}", "-i", video, "-frames:v", "1", "-vf",
         pre + trim + f"scale={W}:{H}:force_original_aspect_ratio=increase:flags=lanczos,crop={W}:{H},"
         "hqdn3d=1.5:1.5:5:5,unsharp=5:5:0.9:5:5:0,eq=contrast=1.1:saturation=1.3:gamma=0.95,"
         "vignette=angle=0.55", frame])

    lines = split_title(title)
    longest = max((len(x) for x in lines), default=1)
    fs = int(min(172, 0.9 * W / (0.235 * max(longest, 1))))
    ass = os.path.join(workdir, "thumb.ass")
    WHITE, GOLD = "&H00FFFFFF", YELLOW
    st = [f"Style: T,Noto Sans Myanmar Black,{fs},{WHITE},&H000000FF,&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,"
          f"9,5,2,60,60,64,1\n",
          "Style: B,Noto Sans Black,40,&H00FFFFFF,&H000000FF,&H001E1EC8,&H00000000,-1,0,0,0,100,100,6,0,3,14,0,9,"
          "50,50,44,1\n"]
    body = ""
    for i, ln in enumerate(lines):
        col = GOLD if i == len(lines) - 1 and len(lines) > 1 or len(lines) == 1 else WHITE
        body += ("\\N" if i else "") + f"{{\\c{col}&}}{ln}"
    with open(ass, "w") as f:
        f.write(ass_header(W, H, st) + f"Dialogue: 0,0:00:00.00,0:00:10.00,T,,0,0,0,,{{\\blur1.2}}{body}\n"
                f"Dialogue: 1,0:00:00.00,0:00:10.00,B,,0,0,0,,RECAP\n")
    grad = ("color=s=%dx%d:d=1,format=yuva420p,geq=lum='0':cb='128':cr='128':"
            "a='clip(240*pow(clip((Y/H-0.36)/0.64,0,1),1.35),0,240)'[g]" % (W, H))
    inputs, graph = ["-i", frame], [grad,
                                    "[0:v]format=yuv420p[bg];[bg][g]overlay=format=auto,"
                                    f"drawbox=y=ih-12:w=iw:h=12:color=0xFFC800@1:t=fill,subtitles='{esc(ass)}'[t]"]
    last = "[t]"
    if brand["logo"]:
        inputs += ["-i", brand["logo"]]
        graph.append(f"[1:v]scale={int(W*0.115)}:-1[lg];[t][lg]overlay=44:40[t2]")
        last = "[t2]"
    run(["ffmpeg", "-y", "-v", "error", *inputs, "-filter_complex", ";".join(graph),
         "-map", last, "-frames:v", "1", "-q:v", "2", out])
    log(f"thumbnail: {out}")

def esc(p):
    return p.replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")

def detect_bands(video, dur, n=24):
    """Where a source has burned-in captions, a watermark or letterbox bars, as (top%, bottom%).

    Those sit on the same rows in every frame they appear in and are full of small hard edges,
    while real scenery moves and is mostly smooth, so an edge-density profile spikes on them.
    A fixed guess per site cannot work: the same site serves 9:16 and 16:9 posts whose caption
    line lands at a different height.

    A row counts as text when it is busy in a quarter of the frames, which catches a subtitle
    only on screen while someone is speaking - an average over the whole video dilutes that one
    away. Rows are then merged across small gaps, because the strokes of a line of text cluster
    on its x-height and baseline with quiet rows between, and a band has to be thick enough to
    be a line of text: loosening that is what starts cropping scenery off a clean film.

    Letterbox bars are found by brightness instead. They are black in every frame, which no
    stretch of picture is, so they need none of the guesswork the text rule does.
    """
    h = media_info(video)["h"]
    if not h:
        return 0.0, 0.0
    lum, edge = [], []
    for i in range(n):
        t = dur * (0.06 + 0.88 * i / max(n - 1, 1))
        # one pass, two profiles: mean brightness per row and mean edge density per row
        d = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{t:.2f}", "-i", video, "-frames:v", "1",
                            "-vf", f"format=gray,split[a][b];[a]scale=1:{h}:flags=area[l];"
                                   f"[b]edgedetect=low=0.25:high=0.45,scale=1:{h}:flags=area[e];"
                                   f"[l][e]hstack",
                            "-f", "rawvideo", "-pix_fmt", "gray", "-"], capture_output=True).stdout
        if len(d) >= 2 * h:
            lum.append([d[2 * y] for y in range(h)])
            edge.append([d[2 * y + 1] / 255 for y in range(h)])
    if len(edge) < 4:
        log("band check: too few frames readable - cropping nothing")
        return 0.0, 0.0

    def bar(rows):
        """How many rows from the start are black in nearly every frame.

        The row where the bar meets the picture is a blend of the two and is not black, so a
        few rows past the last black one go as well - otherwise a dark seam survives the crop.
        """
        for k, ys in enumerate(rows):
            if sum(1 for v in ys if v < 18) < len(ys) * 0.9:
                return k + max(2, int(h * .006)) if k else 0
        return 0

    dark_top = bar([[f[y] for f in lum] for y in range(int(h * .35))])
    dark_bot = bar([[f[h - 1 - y] for f in lum] for y in range(int(h * .35))])

    seen = [0] * h
    for f in edge:
        mid = sorted(f[int(h * .2):int(h * .8)])
        thr = max(mid[len(mid) // 2] * 6, 0.04)
        for y in range(h):
            if f[y] > thr:
                seen[y] += 1
    hot = [y for y in range(h) if seen[y] / len(edge) >= 0.25]
    gap, span, pad = int(h * .03), int(h * .01), int(h * .012)

    def bands(lo, hi):
        out = []
        for y in (y for y in hot if lo <= y < hi):
            if out and y - out[-1][1] <= gap:
                out[-1][1] = y
            else:
                out.append([y, y])
        return [(x, z) for x, z in out if z - x >= span]

    top, bot = bands(0, int(h * .35)), bands(int(h * .55), h)
    ct = min(max((top[-1][1] + pad) / h * 100 if top else 0.0, dark_top / h * 100), 20.0)
    cb = min(max((h - bot[0][0] + pad) / h * 100 if bot else 0.0, dark_bot / h * 100), 38.0)
    if ct + cb > 45:
        cb = max(0.0, 45 - ct)
    where = ", ".join([f"y{x}-{z}" for x, z in top + bot]
                      + ([f"{dark_top}px black bar"] if dark_top else [])
                      + ([f"{dark_bot}px black bar"] if dark_bot else []))
    log(f"band check: top {ct:.1f}% / bottom {cb:.1f}%"
        + (f" (burned-in rows {where})" if where else " - nothing burned in"))
    return ct, cb

def crop_filter(cover_top, cover_bottom):
    ct, cb = cover_top / 100, cover_bottom / 100
    return (f"crop=iw:trunc(ih*{1-ct-cb:.4f}/2)*2:0:trunc(ih*{ct:.4f}/2)*2" if ct + cb > 0 else "")

def sync_report(path, fps=None):
    """Check a finished file for the ways picture and sound have come apart here before.

    Two bugs got out already - a muxer stretching timestamps when the audio came up short, and
    clips played at 1.25x so the picture ran ahead - and both were found by hand, after the video
    had been watched. Measure it every time instead, and say so in the log.
    """
    fps = fps or FPS
    try:
        j = json.loads(run(["ffprobe", "-v", "error", "-print_format", "json",
                            "-show_format", "-show_streams", path]).stdout)
    except Exception as e:
        log(f"sync check: could not read the file ({e})")
        return [f"could not read the file ({e})"]
    v = next((x for x in j["streams"] if x["codec_type"] == "video"), None)
    a = next((x for x in j["streams"] if x["codec_type"] == "audio"), None)
    if not v or not a:
        log("sync check: the file has no video or no audio stream")
        return ["the file has no video or no audio stream"]
    bad = []
    vd, ad = float(v.get("duration", 0) or 0), float(a.get("duration", 0) or 0)
    vs, as_ = float(v.get("start_time", 0) or 0), float(a.get("start_time", 0) or 0)
    if abs(vs - as_) > 0.05:
        bad.append(f"the streams start {abs(vs - as_):.2f}s apart (video {vs:.2f}s, audio {as_:.2f}s)")
    if vd and ad and abs(vd - ad) > max(1.0, vd * 0.01):
        bad.append(f"audio is {abs(vd - ad):.1f}s {'shorter' if ad < vd else 'longer'} than the picture")
    # Constant frame spacing: the drift bug showed up as the muxer quietly restretching it.
    want, seen = 1.0 / fps, []
    for t in (5, vd * 0.3, vd * 0.6, max(vd - 20, 0)):
        if t <= 0 or t >= vd:
            continue
        r = subprocess.run(["ffprobe", "-v", "error", "-read_intervals", f"{t:.0f}%+3",
                            "-select_streams", "v:0", "-show_entries", "frame=pts_time",
                            "-of", "csv=p=0", path], capture_output=True, text=True)
        pts = sorted(float(x) for x in r.stdout.split() if x.strip())
        if len(pts) > 10:
            gap = (pts[-1] - pts[0]) / (len(pts) - 1)
            seen.append(gap)
            if abs(gap - want) > want * 0.02:
                bad.append(f"frames are {gap * 1000:.1f}ms apart at {t:.0f}s, not {want * 1000:.1f}ms")
    log("sync check: " + ("; ".join(bad) if bad else
        f"picture and sound line up (frame gap {min(seen) * 1000:.2f}ms, "
        f"streams within {abs(vd - ad):.2f}s)" if seen else "no frames read"))
    return bad

def render(video, narration, total, spans, anchors, cues, out, title="", names=(),
           cover_top=0.0, cover_bottom=0.0, max_mb=0.0, bg="auto", bg_target=-24.0,
           music="auto", thumb_out="", workdir=".", src_end=0.0, quality="auto"):
    info = media_info(video)
    src = (min(src_end, info["vdur"]) if src_end else info["vdur"]) or total
    has_audio = info["has_audio"]
    stereo = has_audio and info["channels"] >= 2
    brand = load_brand()

    # ---- picture: crop watermark/original subs, 16:9 canvas with a subtitle band
    # HD master: 1080p when the (cropped) source is tall enough, else 720p
    crop_h = info["h"] * (1 - (cover_top + cover_bottom) / 100) / 0.8
    if quality == "1080":
        W, H = 1920, 1080
    elif quality == "720":
        W, H = 1280, 720
    else:
        W, H = (1920, 1080) if crop_h >= 900 else (1280, 720)
    ct, cb = cover_top / 100, cover_bottom / 100
    # A band of its own for the subtitles, but only for a source taller than the canvas: anything
    # wider already letterboxes and the cue lands in that bar. Keying this off "we cropped
    # something" would carve 20% out of a 16:9 film just because it had a logo in the corner.
    tall = info["w"] and info["h"] and info["w"] / (info["h"] * max(1 - ct - cb, 0.01)) < W / H
    band = int(round(H * 0.20 / 2)) * 2 if tall else 0
    ph = H - band
    crop_vf = crop_filter(cover_top, cover_bottom)
    if crop_vf:
        log(f"cropping off top {cover_top:.1f}% / bottom {cover_bottom:.1f}%"
            + (f", subtitles in their own {band}px band" if band else ", subtitles over the picture"))
    look = "eq=contrast=1.06:saturation=1.15,unsharp=5:5:0.6:5:5:0"
    fit = (f"scale={W}:{ph}:force_original_aspect_ratio=decrease,"
           f"scale=trunc(iw/2)*2:trunc(ih/2)*2,{look}")
    # A phone-shaped source fitted to a 16:9 canvas leaves nearly half the width empty. Black
    # bars there read as a letterboxed rip; the same frame blown up and blurred behind the
    # picture is what recap channels use, and it costs no picture area.
    shown = ph * info["w"] / max(info["h"] * (1 - ct - cb), 1) if info["h"] else W
    if shown < W * 0.97:
        log(f"filling the {(W - shown) / W * 100:.0f}% of the width beside the picture "
            f"with a blurred copy instead of black bars")
        # Blur a thumbnail of the frame rather than the frame: at this radius the result is the
        # same picture and the filter does a thirty-sixth of the work.
        bw, bh = W // 6 // 2 * 2, H // 6 // 2 * 2
        vf_base = (f"{crop_vf + ',' if crop_vf else ''}split[bgv][fgv];"
                   f"[bgv]scale={bw}:{bh}:force_original_aspect_ratio=increase,crop={bw}:{bh},"
                   f"gblur=sigma={max(2, round(H / 180))},scale={W}:{H},"
                   f"eq=brightness=-0.10:saturation=0.75[bgb];"
                   f"[fgv]{fit}[fgs];"
                   f"[bgb][fgs]overlay=(W-w)/2:({ph}-h)/2,setsar=1,format=yuv420p")
    else:
        vf_base = ",".join(x for x in [crop_vf, fit,
                                       f"pad={W}:{H}:(ow-iw)/2:({ph}-ih)/2:black", "setsar=1",
                                       "format=yuv420p"] if x)

    # ---- background level: original music/SFX with speech removed
    use_bg = bg != "none" and has_audio
    remove_speech = use_bg and stereo and bg in ("auto", "cut")
    base_af = CUT if remove_speech else "anull"
    gain, bg_lufs = -60.0, -99.0
    silent_frac = 1.0
    if use_bg:
        bg_lufs = measure_lufs(video, base_af)
        r = subprocess.run(["ffmpeg", "-nostats", "-i", video, "-vn", "-af",
                            f"{base_af},silencedetect=n=-55dB:d=0.4", "-f", "null", "-"],
                           capture_output=True, text=True)
        silent_frac = sum(float(x) for x in re.findall(r"silence_duration: ([\d.]+)", r.stderr)) / max(src, 1)
        if bg_lufs < -55:
            log("background: nothing left after removing speech")
            use_bg = False
        else:
            gain = max(-20.0, min(15.0, bg_target - bg_lufs))
            log(f"background: original {'music/SFX (speech removed)' if remove_speech else 'audio'} "
                f"at {bg_lufs:.1f} LUFS -> {bg_target:.0f} LUFS, ducked under narration")
    if not use_bg:
        log("background: original audio fully muted (licensed music bed only)")
    af_base = (f"{base_af},volume={gain:.1f}dB," if use_bg else "volume=0,") + "aformat=sample_rates=48000:channel_layouts=stereo"

    # ---- music bed (music/ folder): when the original background is weak, or always
    mfile = ""
    if music not in ("none", ""):
        mfile = music if os.path.isfile(music) else pick_music(video)
        weak = not use_bg or bg_lufs < -40 or silent_frac > 0.12
        if use_bg:
            log(f"background check: {silent_frac:.0%} of the original background is silent"
                + (" — weak, a music bed helps" if weak else ""))
        if mfile:
            log(f"music bed: {os.path.basename(mfile)}")
            name = os.path.splitext(os.path.basename(mfile))[0].replace("_", " ")
            credit = f'Music: "{name}"'
            if os.path.dirname(os.path.abspath(mfile)) == MUSIC_DIR and \
                    os.path.exists(os.path.join(MUSIC_DIR, "CREDITS.txt")):
                credit += " Kevin MacLeod (incompetech.com), CC BY 4.0"
            open(os.path.join(os.path.dirname(out), "music.txt"), "w").write(credit + "\n")
        else:
            if music in ("auto", "always") and not mfile:
                log("music bed: music/ is empty — add royalty-free tracks to get one")
            mfile = ""

    # ---- timeline: hook | story (scene-matched) | outro
    hook_at = find_hook(video, src, stereo) if src > HOOK_SEC * 3 else 0.0
    if anchors is None:
        F = src / total
        anchors = [(a * F) if F >= 0.75 else (a % src) for a, _ in spans]
        log(f"sync: no scene markers — pictures follow the story proportionally (x{F:.2f})")
    plan = plan_segments(spans, anchors, src, HOOK_SEC)
    speeds = [p["speed"] for p in plan]
    jumps = sum(1 for a, b in zip(plan, plan[1:]) if abs(b["start"] - a["src_end"]) > 1.0)
    log(f"sync: {len(spans)} sentences -> {len(plan)} scene clips, {jumps} scene jumps, "
        f"speed {min(speeds):.2f}-{max(speeds):.2f} (avg {sum(speeds)/len(speeds):.2f})")
    log(f"hook: teaser from {mmss(hook_at)} ({HOOK_SEC:.0f}s) + title card")
    hook = {"t0": 0.0, "t1": HOOK_SEC, "start": hook_at, "speed": 1.0}
    outro_t0 = HOOK_SEC + total
    end = outro_t0 + OUTRO_SEC

    from concurrent.futures import ThreadPoolExecutor
    jobs = [(hook, os.path.join(workdir, "clip_hook.mkv"), f"{af_base},volume=4dB")] + \
           [(p, os.path.join(workdir, f"clip_{i:04d}.mkv"), af_base) for i, p in enumerate(plan)]
    with ThreadPoolExecutor(max_workers=max(2, (os.cpu_count() or 4) // 2)) as ex:
        clips = list(ex.map(lambda j: make_clip(video, j[0], vf_base, j[2], has_audio, j[1]), jobs))
    clips.append(make_outro(video, min(plan[-1]["src_end"], src - 0.5), vf_base, has_audio,
                            outro_t0, workdir))
    lst = os.path.join(workdir, "clips.txt")
    with open(lst, "w") as f:
        f.writelines(f"file '{c}'\n" for c in clips)
    concat = os.path.join(workdir, "story.mkv")
    run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", lst, "-c", "copy", concat])

    # ---- subtitles (ASS: bigger font, outline, highlighted names, title card, outro text)
    ass = os.path.join(workdir, "final.ass")
    write_ass(ass, cues, W, H, band, HOOK_SEC, title, outro_t0, end, list(names), brand)

    # ---- final mix + encode
    inputs = ["-i", concat, "-i", narration]
    graph, idx = [], 2
    v = "[0:v]"
    if brand["logo"]:
        inputs += ["-loop", "1", "-i", brand["logo"]]
        li, idx = idx, idx + 1
        graph.append(f"[{li}:v]format=rgba,split=2[lg1][lg2]")
        graph.append(f"[lg1]scale={int(W*0.10)}:-1,colorchannelmixer=aa=0.75[lgc]")
        graph.append(f"[lg2]scale={int(W*0.20)}:-1[lgo]")
        if brand.get("corner_logo", True):
            graph.append(f"{v}[lgc]overlay=W-w-{int(W*0.015)}:{int(H*0.02)}:shortest=1:"
                         f"enable='between(t,{HOOK_SEC},{outro_t0})'[v1]")
        else:
            graph.append("[lgc]nullsink")
            graph.append(f"{v}null[v1]")
        graph.append(f"[v1][lgo]overlay=(W-w)/2:(H-h)/2-{int(H*0.12)}:shortest=1:"
                     f"enable='gte(t,{outro_t0})'[v2]")
        v = "[v2]"
    graph.append(f"{v}subtitles='{esc(ass)}'[v]")
    # The audio is mixed on its own below, so this list is kept separate from the video filters.
    agraph = []
    agraph.append(f"[1:a]aformat=sample_rates=48000:channel_layouts=stereo,"
                  f"adelay={int(HOOK_SEC*1000)}:all=1,apad=pad_dur={OUTRO_SEC + 1:.3f},"
                  f"atrim=0:{end:.3f}[nar]")
    if has_audio:
        agraph.append(f"[0:a]aformat=sample_rates=48000:channel_layouts=stereo,apad=whole_dur={end:.3f},"
                      f"atrim=0:{end:.3f}[bg0]")
    else:
        agraph.append(f"anullsrc=r=48000:cl=stereo,atrim=0:{end:.3f}[bg0]")
    if mfile:
        inputs += ["-stream_loop", "-1", "-i", mfile]
        mi = idx
        m_lufs = measure_lufs(mfile, "anull")
        m_target = -25.0 if (not use_bg or bg_lufs < -40 or silent_frac > 0.12) else -32.0
        m_gain = max(-30.0, min(10.0, m_target - m_lufs))
        log(f"music bed level: {m_target:.0f} LUFS ({'main background' if m_target > -30 else 'subtle, under the original score'})")
        agraph.append(f"[{mi}:a]volume={m_gain:.1f}dB,aformat=sample_rates=48000:channel_layouts=stereo,"
                      f"atrim=0:{end:.3f},afade=t=in:d=1.5,afade=t=out:st={end-3:.3f}:d=3[mu]")
        agraph.append("[bg0][mu]amix=inputs=2:duration=first:normalize=0[bg]")
    else:
        agraph.append("[bg0]anull[bg]")
    # No sidechain ducking: in ffmpeg 9.0.2 sidechaincompress emits a second run of frames at EOF,
    # all stamped at nearly the same instant, and the player stops there. The music already sits
    # ~9 dB under the voice, so the mix holds up without it.
    agraph.append("[bg][nar]amix=inputs=2:duration=longest:normalize=0,"
                  "loudnorm=I=-16:TP=-1.5:LRA=11,aresample=48000[a]")

    # Mix the audio on its own. Sharing one graph with the video filters made ffmpeg lose the last
    # ~3 s of samples and stretch the remaining timestamps to fill -t, so the sound drifted behind
    # the picture; a separate pass comes out the exact length every time.
    mix = os.path.join(workdir, "mix.wav")
    run(["ffmpeg", "-y", "-v", "error", *inputs, "-filter_complex", ";".join(agraph),
         "-map", "[a]", "-t", f"{end:.3f}", "-c:a", "pcm_s16le", mix])
    got = media_info(mix)["dur"]
    if abs(got - end) > 0.3:
        log(f"WARNING: the audio mix came out {got:.1f}s for a {end:.1f}s video")

    master = os.path.join(os.path.dirname(out), "recap_hd.mp4") if max_mb else out
    log(f"HD master {W}x{H}, CRF {HD_CRF}")
    vin = [x for x in inputs]
    run(["ffmpeg", "-y", *vin, "-i", mix, "-filter_complex", ";".join(graph),
         "-map", "[v]", "-map", f"{idx if not mfile else mi + 1}:a", "-t", f"{end:.3f}", "-r", str(FPS),
         "-c:v", "libx264", "-preset", "medium", "-crf", str(HD_CRF), "-c:a", "aac", "-b:a", "192k",
         "-pix_fmt", "yuv420p", "-movflags", "+faststart", master])
    log(f"done: {master} ({os.path.getsize(master)/1e6:.1f} MB, {end/60:.1f} min)")
    for line in sync_report(master):
        log(f"WARNING: {line}")
    if max_mb and os.path.getsize(master) <= max_mb * 1e6:
        # the master already fits: re-encoding it to a fixed bitrate only made a bigger, worse file
        shutil.copyfile(master, out)
        log(f"done: {out} ({os.path.getsize(out)/1e6:.1f} MB — the HD master already fits, sent as is)")
    elif max_mb:  # Telegram copy from the master (bots can send at most 50MB)
        audio_k = 96
        video_k = max(int(max_mb * 8 * 1000 * 0.93 / max(end, 1) - audio_k), 120)
        tw, th = (1280, 720) if video_k >= 1500 else (854, 480)
        log(f"Telegram copy: {max_mb:.0f}MB -> {tw}x{th}, video {video_k}k, audio {audio_k}k")
        run(["ffmpeg", "-y", "-i", master, "-vf", f"scale={tw}:{th}:flags=lanczos",
             "-c:v", "libx264", "-preset", "slow", "-b:v", f"{video_k}k",
             "-maxrate", f"{int(video_k*1.3)}k", "-bufsize", f"{video_k*2}k",
             "-c:a", "aac", "-b:a", f"{audio_k}k", "-pix_fmt", "yuv420p", "-movflags", "+faststart", out])
        mb = os.path.getsize(out) / 1e6
        log(f"done: {out} ({mb:.1f} MB)")
        if mb > max_mb:
            log(f"WARNING: {mb:.1f}MB is over the {max_mb:.0f}MB target")
    if thumb_out:
        t_thumb = best_frame(video, crop_vf, src * 0.08, max(src * 0.92 - 1, src * 0.08), n=18,
                             extra=[hook_at + 1.5])
        make_thumbnail(video, t_thumb, crop_vf, title, brand, thumb_out, workdir)

def _sharpness(vid, t, vf):
    """Edge energy of the frame at t (|frame - blurred frame| mean): higher = sharper, less motion blur."""
    r = subprocess.run(["ffmpeg", "-v", "info", "-ss", f"{t:.2f}", "-i", vid, "-frames:v", "1", "-vf",
                        f"{vf + ',' if vf else ''}scale=480:-2,split[a][b];[b]gblur=sigma=2[bb];[a][bb]blend=all_mode=difference,"
                        "signalstats,metadata=print:key=lavfi.signalstats.YAVG", "-f", "null", "-"],
                       capture_output=True, text=True)
    m = re.search(r"YAVG=([\d.]+)", r.stderr + r.stdout)
    return float(m[1]) if m else 0.0

def rethumb(outdir, at=0.0):
    """New thumbnail from a finished recap: the sharpest of 14 random frames of the story part, cropped so
    the burned-in subtitles, letterbox line and corner logo stay out, with the title.
    Writes thumbnail.jpg and prints its path."""
    vid = next((os.path.join(outdir, f) for f in ("recap_hd.mp4", "recap.mp4")
                if os.path.exists(os.path.join(outdir, f))), None)
    if not vid:
        die(f"no recap video in {outdir}")
    tp = os.path.join(outdir, "title.txt")
    title = open(tp, encoding="utf-8").read().strip() if os.path.exists(tp) else ""
    dur = media_info(vid)["dur"]
    vf = "crop=iw*0.88:trunc(ih*0.74/2)*2:iw*0.01:ih*0.03"
    hi = max(dur - HOOK_SEC - 1, 1.0)
    if at > 0:
        t = max(0.0, min(at, hi))
    else:
        t = best_frame(vid, vf, min(dur * 0.12, hi), min(dur * 0.85, hi), n=18)
    out = os.path.join(outdir, "thumbnail.jpg")
    wd = os.path.join(outdir, "work_rethumb")
    os.makedirs(wd, exist_ok=True)
    make_thumbnail(vid, t, vf, title, load_brand(), out, wd)
    shutil.rmtree(wd, ignore_errors=True)
    print(f"THUMBNAIL {out} at {t:.0f}s", flush=True)

def main():
    ap = argparse.ArgumentParser(description="Local Burmese recap video pipeline")
    ap.add_argument("source", nargs="?", default="", help="YouTube/RedNote URL or local video file")
    ap.add_argument("--lang", default="", help="transcribe language (zh, en, ...); default auto (zh for RedNote)")
    ap.add_argument("--lang-out", default="my", choices=sorted(LANGS),
                    help="language of the recap script, voice and subtitles (default my)")
    ap.add_argument("--female", action="store_true", help="female voice (Nilar)")
    ap.add_argument("--rate", default="+8%", help="speech rate for edge-tts, e.g. +10%%")
    ap.add_argument("--gap", type=float, default=0.2, help="pause between sentences (s)")
    ap.add_argument("--audio-only", action="store_true", help="narration mp3 + srt only (no video)")
    ap.add_argument("--out", default=os.path.join(HERE, "recap_out"), help="output dir")
    ap.add_argument("--keep", action="store_true", help="keep temp working files")
    ap.add_argument("--cover-top", type=float, default=None,
                    help="crop off top N%% (watermark). Default: measured from the video")
    ap.add_argument("--cover-bottom", type=float, default=None,
                    help="crop off bottom N%% (original subtitles). Default: measured from the video")
    ap.add_argument("--bg", choices=["auto", "cut", "orig", "none"], default="none",
                    help="background audio: auto/cut = original with centre speech removed; "
                         "orig = original as is; none = voice only")
    ap.add_argument("--max-mb", type=float, default=0,
                    help="target max output size in MB (48 for Telegram, renders 480p). Default: 720p, no limit")
    ap.add_argument("--music", default="auto",
                    help="music bed from music/: auto (whenever music/ has tracks; louder when the original background is weak), "
                         "always, none, or a path to an audio file")
    ap.add_argument("--tts", choices=["auto", "gemini", "edge"], default="auto",
                    help="voice engine: gemini (premium, needs .gemini_key or GEMINI_API_KEY), edge (free); "
                         "auto = gemini when a key exists, falls back to edge-tts")
    ap.add_argument("--script", default="",
                    help="reuse a script (recap_marked.txt from an earlier run) and skip transcribe/LLM")
    ap.add_argument("--gemini-voice", default="", choices=[""] + list(GEMINI_ALL_VOICES),
                    help="Gemini TTS voice (default Charon, or Kore with --female)")
    ap.add_argument("--style", choices=sorted(GEMINI_STYLES), default="A",
                    help="narrator style: A = dramatic recap narrator, B = warm storyteller")
    ap.add_argument("--quality", choices=["auto", "720", "1080"], default="auto",
                    help="HD master resolution (auto = 1080p when the source is tall enough)")
    ap.add_argument("--rethumb", default="", metavar="DIR",
                    help="make a new thumbnail.jpg (other frame) from a finished recap dir and exit")
    ap.add_argument("--at", type=float, default=0.0, help="with --rethumb: take the frame near this second")
    args = ap.parse_args()
    if args.rethumb:
        return rethumb(args.rethumb, args.at)
    if not args.source:
        ap.error("source is required")

    global LANG, LANG_CODE
    LANG_CODE, LANG = args.lang_out, LANGS[args.lang_out]
    log(f"recap language: {LANG['label']} ({LANG['name']})")

    is_rednote = bool(re.search(REDNOTE_RE, args.source))
    if not args.lang and is_rednote:
        args.lang = "zh"
    voice = LANG["edge"][1 if args.female else 0]
    global TTS_CHARS_PER_SEC
    engine = args.tts if args.tts != "auto" else ("gemini" if gemini_key() else "edge")
    if engine == "gemini" and not gemini_key():
        die("--tts gemini needs .gemini_key or GEMINI_API_KEY")
    TTS_CHARS_PER_SEC = measured_cps(LANG["cps"])
    if abs(TTS_CHARS_PER_SEC - LANG["cps"]) > 0.5:
        log(f"script budget uses the measured voice pace {TTS_CHARS_PER_SEC:.1f} chars/s "
            f"(table says {LANG['cps']:.1f})")

    os.makedirs(args.out, exist_ok=True)
    workdir = tempfile.mkdtemp(prefix="recap_", dir=args.out)
    save = lambda name, text: open(os.path.join(args.out, name), "w").write(text)
    try:
        print("\n\033[1m[1/6] source\033[0m", flush=True)
        video = get_video(args.source, workdir)
        src_dur = media_info(video)["vdur"]
        log(f"source length: {src_dur/60:.1f} min")
        if src_dur < 20 * 60:
            # A recap tracks its source, and watch time is views times minutes. A three-minute
            # clip cannot make a video that earns watch hours however good the recap is.
            log(f"WARNING: a {src_dur/60:.0f} min source makes a recap of about "
                f"{min(src_dur * 0.95, 720)/60:.0f} min — too short to build watch hours. "
                f"Feed it a full film (/ideas finds ones that are free to use).")
        if args.cover_top is None or args.cover_bottom is None:
            ct, cb = detect_bands(video, src_dur)
            args.cover_top = ct if args.cover_top is None else args.cover_top
            args.cover_bottom = cb if args.cover_bottom is None else args.cover_bottom
        src_dur = max(1.0, content_end(video, src_dur, crop_filter(args.cover_top, args.cover_bottom)) - 0.3)
        if args.script:
            marked = open(args.script).read()
            save("recap_marked.txt", marked)
            _sp = os.path.join(os.path.dirname(os.path.abspath(args.script)), "story_en.txt")
            if os.path.exists(_sp):
                shutil.copy(_sp, os.path.join(args.out, "story_en.txt"))
            print("\033[1m[2/6] audio\033[0m\n\033[1m[3/6] transcribe\033[0m", flush=True)
            print("\033[1m[4/6] recap\033[0m", flush=True)
            log(f"reusing script {args.script}")
        else:
            print("\033[1m[2/6] audio\033[0m", flush=True)
            audio = extract_audio(video, workdir)
            print("\033[1m[3/6] transcribe\033[0m", flush=True)
            transcript, segs = transcribe(audio, args.lang)
            save("transcript.txt", transcript)
            save("segments.json", json.dumps(segs, ensure_ascii=False))
            print("\033[1m[4/6] recap\033[0m", flush=True)
            story = (watch_story(video, args.lang, transcript, workdir)
                     if os.environ.get("RECAP_WATCH", "1") != "0" else None) or story_english(transcript, args.lang, workdir)
            story, src_dur = cut_credits(story, src_dur)
            save("story_en.txt", story)
            target_sec = min(src_dur * 0.95, 720) if src_dur else 480
            target_chars = int(target_sec * TTS_CHARS_PER_SEC / 100) * 100
            paras = story_paragraphs(story, src_dur)
            if paras:
                marked = burmese_by_paragraph(paras, story, workdir, scale=min(1.0, target_sec / src_dur),
                                              fine=timed_transcript(segs, every=4.0))
            else:
                log("story has too few time markers — writing the script in one piece")
                valid = sorted({int(m[1]) * 60 + int(m[2]) for m in MARK_RE.finditer(story)
                                if int(m[1]) * 60 + int(m[2]) <= src_dur})
                allowed = " ".join(f"[{mmss(t)}]" for t in valid)
                marked = burmese_script(story, int(target_chars * LLM_LENGTH_OVERSHOOT), workdir, allowed)
                marked = spoken_fix(revise_script(marked, target_chars, workdir, allowed=allowed))
            save("recap_marked.txt", marked)
        if args.script:
            sp = os.path.join(os.path.dirname(os.path.abspath(args.script)), "story_en.txt")
            story = open(sp).read() if os.path.exists(sp) else ""
            if story:
                story, src_dur = cut_credits(story, src_dur)
        paras = story_paragraphs(story, src_dur) if story else []
        valid = ([int(p[0]) for p in paras] or
                 sorted({int(m[1]) * 60 + int(m[2]) for m in MARK_RE.finditer(story)}) or None)
        rec, sents, anchors, para_end = parse_script(marked, src_dur, valid)
        save("recap.txt", rec)
        log(f"recap: {len(rec)} chars (~{len(rec)/TTS_CHARS_PER_SEC/60:.1f} min of speech)")
        title, names = title_and_names(rec, workdir)
        save("title.txt", title + "\n")
        # The channel greeting is spoken and subtitled, but kept out of recap.txt: that file is
        # what writes the YouTube description, and a greeting is not part of the story.
        intro = load_brand()["intro_text"]
        if intro and sents:
            opener = [x.strip() for x in re.split(LANG["sent_re"], intro.format(title=title)) if x.strip()]
            if opener:
                sents = opener + sents
                anchors = ([anchors[0]] * len(opener) + anchors) if anchors else anchors
                para_end = [False] * len(opener) + para_end
                log(f"intro: {len(opener)} greeting sentence(s) before the story")
        save("lang.txt", LANG_CODE + "\n")      # publish.py writes the description in the same language
        print("\033[1m[5/6] voiceover\033[0m", flush=True)
        nar_wav, nar_mp3, srt, total, spans, cues, used = voiceover(
            sents, para_end, voice, args.rate, args.gap, workdir, engine=engine, female=args.female,
            gvoice=args.gemini_voice, gstyle=args.style)
        save("voice.txt", f"{used}\n")
        shutil.copy(nar_mp3, os.path.join(args.out, "narration.mp3"))
        shutil.copy(srt, os.path.join(args.out, "recap.srt"))
        if args.audio_only:
            log("audio-only mode: skipping video render")
        else:
            print("\033[1m[6/6] render\033[0m", flush=True)
            render(video, nar_wav, total, spans, anchors, cues, os.path.join(args.out, "recap.mp4"),
                   title=title, names=names, cover_top=args.cover_top, cover_bottom=args.cover_bottom,
                   max_mb=args.max_mb, bg=args.bg, music=args.music,
                   thumb_out=os.path.join(args.out, "thumbnail.jpg"), workdir=workdir,
                   src_end=src_dur, quality=args.quality)
        print(f"\n\033[32mOUTPUT in {args.out}:\033[0m")
        for f in ("transcript.txt", "story_en.txt", "recap.txt", "title.txt", "narration.mp3", "recap.srt",
                  "recap.mp4", "recap_hd.mp4", "thumbnail.jpg"):
            p = os.path.join(args.out, f)
            if os.path.exists(p):
                print(f"  {f:16s} {os.path.getsize(p)/1e6:.2f} MB")
    finally:
        if not args.keep:
            shutil.rmtree(workdir, ignore_errors=True)

if __name__ == "__main__":
    main()
