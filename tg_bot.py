#!/usr/bin/env python3
"""
Local Telegram bot for recap.py — send a YouTube / RedNote link, get a Burmese recap VIDEO back.

Setup:
  export TELEGRAM_BOT_TOKEN="123456:ABC..."        # from @BotFather (or put it in ./.bot_token)
  export ALLOWED_CHAT_IDS="6236863160"              # comma-separated; who may use the bot
  ./.venv/bin/python tg_bot.py                      # refuses if the bot has a webhook (n8n)
  ./.venv/bin/python tg_bot.py --takeover           # removes the webhook and takes the bot over

Everything is managed from the chat with buttons:
  <link>    queue a recap job            /menu     settings (voice, style, music, quality, audio-only)
  /queue    waiting jobs + cancel        /quota    Gemini TTS keys: requests left today
  /cancel   stop the running job         /status   short summary        /help   usage
Each running job shows a progress bar with a cancel button; each finished video has buttons to
re-voice it, get another thumbnail or download the HD file.
"""
import os, sys, json, re, time, threading, queue, subprocess, signal, uuid, html
import urllib.request, urllib.parse, urllib.error
import requests
from concurrent.futures import ThreadPoolExecutor
import importlib.util, shutil
import publish

HERE = os.path.dirname(os.path.abspath(__file__))
PY = os.path.join(HERE, ".venv", "bin", "python")
RECAP = os.path.join(HERE, "recap.py")
JOBS_DIR = os.path.join(HERE, "recap_out", "jobs")
SETTINGS_FILE = os.path.join(HERE, ".bot_settings.json")

def _token():
    t = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    p = os.path.join(HERE, ".bot_token")
    if not t and os.path.exists(p):
        t = open(p).read().strip()
    if not t:
        sys.exit("Set TELEGRAM_BOT_TOKEN (or create .bot_token) first.")
    return t

TOKEN = _token()
# Local Bot API server (setup_local_api.sh) lifts the upload limit from 50 MB to 2000 MB
_BASE_FILE = os.path.join(HERE, ".bot_api_base")
API_BASE = (os.environ.get("TELEGRAM_API_BASE", "").strip() or
            (open(_BASE_FILE).read().strip() if os.path.exists(_BASE_FILE) else "") or
            "https://api.telegram.org").rstrip("/")
LOCAL = not API_BASE.startswith("https://api.telegram.org")
API = f"{API_BASE}/bot{TOKEN}"
MAX_MB = 1900 if LOCAL else 48   # cloud Bot API: 50 MB upload limit
# ALLOWED_CHAT_IDS are the admins: they may use the bot and hand access to others with /allow.
ADMINS = {int(x) for x in os.environ.get("ALLOWED_CHAT_IDS", "6236863160").split(",") if x.strip()}
USERS_FILE = os.path.join(HERE, ".bot_users.json")

ROLES = {"member": "👤 member — recap လုပ်၊ တင်၊ ဆက်တင်ပြောင်း — အကုန်ရ "
                   "(ဘယ်သူ့ကို သုံးခွင့်ပေးမလဲ ဆိုတာပဲ မရ)"}

def guests():
    """Chat ids an admin has let in: {id: {"name": str, "role": "member"}}."""
    try:
        raw = json.load(open(USERS_FILE))
    except Exception:
        return {}
    out = {}
    for k, v in raw.items():
        if isinstance(v, str):                 # the first version stored just a name
            v = {"name": v, "role": "member"}
        v.setdefault("name", str(k))
        if v.get("role") not in ROLES:         # "publisher" from when there were three roles
            v["role"] = "member"
        out[int(k)] = v
    return out

def save_guests(d):
    json.dump({str(k): v for k, v in d.items()}, open(USERS_FILE, "w"), ensure_ascii=False)
    os.chmod(USERS_FILE, 0o600)

def may_use(chat):
    return chat in ADMINS or chat in guests()

def role_of(chat):
    return "admin" if chat in ADMINS else (guests().get(chat) or {}).get("role")

def can_publish(chat):
    """Everyone let in may publish; what separates an admin is deciding who is let in."""
    return may_use(chat)

URL_RE = re.compile(r"https?://\S+")
# Match the host, not the text. "http://127.0.0.1:8080/admin?x=youtube.com" contains "youtube.com"
# and a substring test waves it through to yt-dlp, which will dutifully fetch whatever is behind
# it - the bot runs on a machine with things on localhost that nobody invited a guest to read.
SOURCE_HOSTS = ("youtube.com", "youtu.be", "xhslink.com", "xiaohongshu.com", "rednote.com",
                "xhs.cn", "archive.org")

def supported(url):
    try:
        h = (urllib.parse.urlparse(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    return any(h == d or h.endswith("." + d) for d in SOURCE_HOSTS)
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
DIRID_RE = re.compile(r"^\d{8}-\d{6}_-?\d+$")
STAGES = {"source": "video ဆွဲယူနေသည်", "audio": "audio ထုတ်နေသည်",
          "transcribe": "စကားကို စာသားပြောင်းနေသည်", "recap": "မြန်မာ recap ရေးနေသည်",
          "voiceover": "မြန်မာ အသံသွင်းနေသည်", "render": "video ပြန်ထုတ်နေသည်"}

VOICES = [("Charon", "♂"), ("Fenrir", "♂"), ("Orus", "♂"), ("Kore", "♀")]
STYLES = [("A", "🎭 A ပြင်းထန်"), ("B", "🎭 B နွေးထွေး")]
QUALITIES = [("auto", "Auto"), ("720", "720p"), ("1080", "1080p")]
DEFAULTS = {"voice": "Charon", "style": "A", "music": "auto", "bg": "none", "quality": "auto", "audio": False,
            "pub_priv": "unlisted", "lang": "my"}
OUT_LANGS = [("my", "🇲🇲 မြန်မာ"), ("km", "🇰🇭 ខ្មែរ"), ("en", "🇬🇧 English")]

HELP = ("🎬 Recap bot\n\n"
        "🔗 YouTube (သို့) RedNote link ကို ဒီ chat ထဲ paste လုပ်ပြီး ပို့ပါ။\n"
        "🌐 ဘာသာစကား (မြန်မာ / ខ្មែរ / English) နဲ့ ဆက်တင်ကို ရွေးခိုင်းပြီးမှ စပါမယ် — "
        "အသံ + စာတန်းပါ recap video ပြန်ပို့ပေးမယ်။\n\n"
        "/menu – ဆက်တင် (ဘာသာစကား၊ အသံ၊ ပြောပုံ၊ music၊ quality)\n"
        "/queue – စောင့်နေတဲ့ job တွေ + ဖျက်ရန်\n"
        "/cancel – လုပ်နေတဲ့ job ရပ်ရန်\n"
        "/quota – Gemini၊ Groq၊ FreeModel quota အခြေအနေ\n"
        "/publish – နောက်ဆုံး recap ကို YouTube/TikTok တင်ရန် (description အလိုအလျောက်)\n"
        "/aithumb – နောက်ဆုံး recap အတွက် AI thumbnail + title ရွေးရန်\n"
        "/ideas – copyright အန္တရာယ်နည်းတဲ့ ရုပ်ရှင် အကြံပြုရန် (/ideas horror)\n"
        "/trends – ဒီနိုင်ငံမှာ ဘာတွေ ကြည့်နေလဲ + တင်သင့်တဲ့ အချိန်\n"
        "/status – အခြေအနေ (queue, quota, ရပ်ရန် ခလုတ်တွေ ပါ)\n\n"
        "မီနူးမှာ မပါပေမယ့် ရိုက်ရင် ရတာတွေ:\n"
        "/queue /cancel /quota /bank /users /ytlogin /audio /deleteme")

def log(*a): print(time.strftime("%H:%M:%S"), *a, flush=True)

# ---------- Telegram API ----------
# One session, kept open. Every call used to open its own connection, and from here the TCP
# handshake plus TLS costs 0.5-2s before a single byte of the request is sent - which is most of
# the wait after pressing a button, since a press is two calls.
_SESSION = requests.Session()
_SESSION.headers["Connection"] = "keep-alive"
_POLL = requests.Session()          # the 50s long poll must not hold the session everything shares
_POLL.headers["Connection"] = "keep-alive"

POOL = ThreadPoolExecutor(max_workers=4)      # updates are handled off the polling loop

def api(method, retries=3, **params):
    """Call the Bot API. Never raises: network errors are retried, then returned as ok=False."""
    params = {k: (json.dumps(v) if isinstance(v, (dict, list)) else v)
              for k, v in params.items() if v is not None}
    sess = _POLL if method == "getUpdates" else _SESSION
    err = None
    for attempt in range(retries):
        try:
            r = sess.post(f"{API}/{method}", data=params, timeout=70)
            try:
                return r.json()
            except ValueError:
                return {"ok": False, "description": f"HTTP {r.status_code}"}
        except Exception as e:          # connection reset, timeout, DNS …
            err = e
            time.sleep(2 * (attempt + 1))
    log(f"{method} network error: {err}")
    return {"ok": False, "description": f"network: {err}"}

def send(chat, text, markup=None, **kw):
    r = api("sendMessage", chat_id=chat, text=text[:4096], disable_web_page_preview="true",
            reply_markup=markup, **kw)
    return r.get("result", {}).get("message_id")

def edit(chat, mid, text, markup=None):
    """Edit a message. Without `markup` the inline keyboard is removed."""
    if mid:
        api("editMessageText", chat_id=chat, message_id=mid, text=text[:4096],
            disable_web_page_preview="true", reply_markup=markup)

def send_file(method, field, chat, path, caption="", markup=None):
    cmd = ["curl", "-s", "--max-time", "3600", "-F", f"chat_id={chat}",
           "-F", f"{field}=@{path}", "--form-string", f"caption={caption[:1024]}"]
    if markup:
        cmd += ["--form-string", f"reply_markup={json.dumps(markup)}"]
    if method == "sendVideo":
        cmd += ["-F", "supports_streaming=true"]
    # The bot token lives in the URL, and anything in argv is readable from `ps` by any local
    # user, so hand curl the address on stdin instead.
    r = subprocess.run(cmd + ["-K", "-"], input=f'url = "{API}/{method}"\n',
                       capture_output=True, text=True)
    try:
        ok = json.loads(r.stdout).get("ok")
    except Exception:
        ok = False
    if not ok:
        log(f"{method} failed: {r.stdout[:300]}")
    return ok

def send_long(chat, text):
    for i in range(0, len(text), 4000):
        send(chat, text[i:i + 4000])

def kb(*rows):
    """Inline keyboard from rows of (text, callback_data) - or (text, "https://…") for a link."""
    return {"inline_keyboard": [[({"text": t, "url": d} if d.startswith("http") else
                                  {"text": t, "callback_data": d}) for t, d in row] for row in rows]}

# ---------- settings ----------
_settings_lock = threading.Lock()
def load_settings():
    try:
        return json.load(open(SETTINGS_FILE))
    except Exception:
        return {}
SETTINGS = load_settings()

def get_s(chat):
    s = SETTINGS.setdefault(str(chat), {})
    if "voice" not in s:                                  # migrate the old {female, audio} format
        s["voice"] = "Kore" if s.pop("female", False) else "Charon"
    s.pop("female", None)
    for k, v in DEFAULTS.items():
        s.setdefault(k, v)
    return s

def save_settings():
    with _settings_lock:
        json.dump(SETTINGS, open(SETTINGS_FILE, "w"))

# ---------- job queue ----------
JOBS = queue.Queue()
STATE = {"current": None, "pending": []}
STATE_LOCK = threading.RLock()
PROCS = {}                    # job id -> running recap.py Popen
QUEUE_FILE = os.path.join(HERE, ".bot_queue.json")

def save_queue():
    """Persist running + waiting jobs so a restart can resume them."""
    with STATE_LOCK:
        jobs = ([STATE["current"]] if STATE["current"] else []) + list(STATE["pending"])
    try:
        json.dump(jobs, open(QUEUE_FILE, "w"))
    except Exception as e:
        log(f"save_queue: {e}")

def enqueue(job):
    job.setdefault("id", uuid.uuid4().hex[:8])
    with STATE_LOCK:
        STATE["pending"].append(job)
    save_queue()
    JOBS.put(job)

def find_job(jid):
    with STATE_LOCK:
        cur = STATE["current"]
        if cur and cur.get("id") == jid:
            return cur, True
        for j in STATE["pending"]:
            if j.get("id") == jid:
                return j, False
    return None, False

def cancel_job(jid):
    """Stop a running job or drop a waiting one. Returns a status text."""
    job, running = find_job(jid)
    if not job:
        return "ℹ️ ဒီ job မရှိတော့ပါ (ပြီးသွားပြီ/ဖျက်ပြီးသား)"
    job["cancelled"] = True
    if running:
        p = PROCS.get(jid)
        if p and p.poll() is None:
            try:
                os.killpg(p.pid, signal.SIGTERM)        # recap.py + its ffmpeg children
            except Exception:
                p.terminate()
        return "🛑 လုပ်နေတဲ့ job ကို ရပ်နေပါပြီ…"
    with STATE_LOCK:
        if job in STATE["pending"]:
            STATE["pending"].remove(job)
    save_queue()
    edit(job["chat"], job.get("mid"), f"🛑 ဖျက်လိုက်ပြီး\n{job['url']}")
    return "🛑 queue ထဲက ဖျက်လိုက်ပြီ"

# ---------- progress ----------
def bar(k, n=6):
    return "▰" * k + "▱" * (n - k)

def mmss(sec):
    sec = int(sec)
    return f"{sec // 60}:{sec % 60:02d}"

def cancel_kb(job):
    return kb([("❌ ဖျက်မယ်", f"cancel:{job['id']}")])

def short(url, n=48):
    return url if len(url) <= n else url[:n - 1] + "…"

def opts_line(o):
    v = o.get("voice", "Charon")
    lang = dict(OUT_LANGS).get(o.get("lang", "my"), "🇲🇲 မြန်မာ")
    return (f"{lang} · 🎙 {v} · 🎭 {o.get('style', 'A')} · "
            f"🎵 {'ပိတ်' if o.get('music') == 'none' else 'ဖွင့်'} · "
            f"📺 {o.get('quality', 'auto')}" + (" · 🎧 audio-only" if o.get("audio") else ""))

def run_job(job):
    chat, url, mid, jid = job["chat"], job["url"], job.get("mid"), job["id"]
    o = job.setdefault("opts", dict(get_s(chat)))
    outdir = os.path.join(JOBS_DIR, f"{time.strftime('%Y%m%d-%H%M%S')}_{chat}")
    dirid = job["dirid"] = os.path.basename(outdir)
    os.makedirs(outdir, exist_ok=True)
    open(os.path.join(outdir, "source.txt"), "w").write(url + "\n")
    cmd = [PY, "-u", RECAP, url, "--out", outdir]
    if not LOCAL:                       # cloud API: 48 MB copy (+ HD master kept on disk)
        cmd += ["--max-mb", str(MAX_MB)]
    cmd += ["--gemini-voice", o["voice"], "--style", o["style"], "--quality", o["quality"],
            "--music", o["music"], "--bg", o.get("bg", "none"), "--lang-out", o.get("lang", "my")]
    if o["voice"] == "Kore":
        cmd.append("--female")          # edge-tts fallback voice follows the gender
    if o["audio"]:
        cmd.append("--audio-only")
    if job.get("redo"):                 # same script, new voice: skips transcribe + LLM
        cmd += ["--script", os.path.join(JOBS_DIR, job["redo"], "recap_marked.txt")]
    log(f"job start {jid} chat={chat} url={url} opts={o}")
    t0 = time.time()
    stage, warned, chatter, note = {"k": 0, "name": ""}, False, [], [""]

    def text():
        if stage["k"]:
            head = f"⏳ [{stage['k']}/6] {STAGES.get(stage['name'], stage['name'])}…"
            return (f"{head}\n{bar(stage['k'])} {stage['k'] * 100 // 6}% · ⏱ {mmss(time.time() - t0)}\n"
                    f"{opts_line(o)}\n{short(url)}" + (f"\n\n{note[0]}" if note[0] else ""))
        return (f"⏳ စတင်နေပြီ… ⏱ {mmss(time.time() - t0)}\n{opts_line(o)}\n{short(url)}"
                + (f"\n\n{note[0]}" if note[0] else ""))

    edit(chat, mid, text(), cancel_kb(job))
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                         start_new_session=True)       # own process group, so cancel can kill ffmpeg too
    PROCS[jid] = p
    done = threading.Event()
    hb_lock = threading.Lock()

    def beat():                                        # refresh the elapsed time every 15 s
        while not done.wait(15):
            with hb_lock:
                if not done.is_set():
                    edit(chat, mid, text(), cancel_kb(job))
    threading.Thread(target=beat, daemon=True).start()
    tail = []
    runlog = open(os.path.join(outdir, "run.log"), "w")
    try:
        for line in p.stdout:
            line = ANSI_RE.sub("", line.rstrip())
            runlog.write(line + "\n"); runlog.flush()
            tail = (tail + [line])[-15:]
            m = re.search(r"\[(\d)/6\] (\w+)", line)
            if m:
                stage["k"], stage["name"] = int(m.group(1)), m.group(2)
                edit(chat, mid, text(), cancel_kb(job))
            # A warning in run.log is a warning nobody sees. The short-source one in particular
            # arrives while there is still time to stop and pick a longer film.
            if "WARNING:" in line and not warned:
                warned = True
                note[0] = "⚠️ " + say_my(line.split("WARNING:", 1)[1].strip())[:400]
                edit(chat, mid, text(), cancel_kb(job))
        p.wait()
    finally:
        with hb_lock:
            done.set()
        runlog.close()
        PROCS.pop(jid, None)
    mins = (time.time() - t0) / 60
    if job.get("cancelled"):
        edit(chat, mid, f"🛑 ရပ်လိုက်ပြီး ({mins:.1f} မိနစ်)\n{url}")
        log(f"job cancelled {jid}")
        return
    if p.returncode != 0:
        err = next((l for l in reversed(tail) if "ERROR" in l), tail[-1] if tail else "unknown error")
        edit(chat, mid, f"❌ မအောင်မြင်ပါ ({mins:.1f} မိနစ်)\n{url}\n\n{err[:600]}",
             kb([("🔁 ပြန်စမ်း", f"retry:{jid}")]))
        job["failed"] = True
        RETRY[jid] = {k: job[k] for k in ("chat", "url", "opts", "redo") if k in job}
        log(f"job failed: {err}")
        return
    src = next((float(m.group(1)) for l in reversed(tail)
                for m in [re.search(r"source length: ([\d.]+) min", l)] if m), 0.0)
    record_timing(src, mins)
    edit(chat, mid, f"✅ ပြီးပါပြီ ({mins:.1f} မိနစ်) — ပို့နေသည်…\n{url}")
    deliver(chat, outdir, dirid, o, mins)
    # The video is the result; the queue notice, the progress bar and any warnings were only ever
    # there to say it was coming. Clear them once it has, and leave the chat holding the recap.
    for m in [mid] + chatter:
        if m:
            api("deleteMessage", chat_id=chat, message_id=m)

def log_lines(dirid):
    try:
        return open(os.path.join(job_dir(dirid) or "", "run.log"), encoding="utf-8").read().splitlines()
    except Exception:
        return []

def deliver(chat, outdir, dirid, o, mins):
    """Send a finished job: video + buttons, thumbnail, script, then the description and headline options."""
    video = os.path.join(outdir, "recap.mp4")
    tpath = os.path.join(outdir, "title.txt")
    title = open(tpath).read().strip() if os.path.exists(tpath) else ""
    caption = f"🎬 {title}" if title else "🎬 Burmese recap"
    # The render checks itself for the ways picture and sound have come apart before; if it found
    # something, say so here rather than leaving it in a log nobody opens.
    # Only lines that carry a WARNING, or splitting on it leaves nothing to take - which is every
    # ordinary job, because a sync check that passes still logs a "sync check:" line.
    off = [l.split("WARNING:", 1)[1].strip() for l in log_lines(dirid)
           if "WARNING:" in l and any(w in l for w in ("sync", "apart", "shorter than", "longer than",
                                                       "frames are", "no video or no audio"))]
    if off:
        caption += "\n⚠️ " + off[-1][:150]
    vpath = os.path.join(outdir, "voice.txt")
    if os.path.exists(vpath):
        caption += "\n🎙 " + (f"Gemini {o['voice']} (style {o['style']})" if open(vpath).read().strip() == "gemini"
                             else "edge-tts အသံ (Gemini မအောင်မြင်လို့ — run.log ကြည့်ပါ)")
    mpath = os.path.join(outdir, "music.txt")
    if os.path.exists(mpath):
        caption += "\n🎵 " + open(mpath).read().strip()
    buttons = kb([("🔁 အသံပြောင်း ပြန်ထုတ်", f"redo:{dirid}"), ("🖼 Thumbnail ပြောင်း", f"thumb:{dirid}")],
                 [("✂️ Short ဖြတ်", f"short:{dirid}"), ("📥 HD ဖိုင်", f"hd:{dirid}")],
                 [("✨ AI Thumbnail", f"aithumb:{dirid}")],
                 [("✏️ ဇာတ်ညွှန်းပြင်", f"fixs:{dirid}")]
                 + ([("📤 YouTube/TikTok တင်", f"pub:{dirid}")] if can_publish(chat) else []))
    if os.path.exists(video):
        if not send_file("sendVideo", "video", chat, video, caption, buttons):
            send(chat, "⚠️ Video ပို့မရပါ (size ကြီးလွန်းနိုင်) — mp3 ပို့ပေးမယ်။")
            send_file("sendAudio", "audio", chat, os.path.join(outdir, "narration.mp3"), "🔊 Burmese narration",
                      buttons)
    else:
        send_file("sendAudio", "audio", chat, os.path.join(outdir, "narration.mp3"), "🔊 Burmese narration",
                  kb([("🔁 အသံပြောင်း ပြန်ထုတ်", f"redo:{dirid}")]))
        send_file("sendDocument", "document", chat, os.path.join(outdir, "recap.srt"), "📝 subtitles")
    thumb = os.path.join(outdir, "thumbnail.jpg")
    if os.path.exists(thumb):
        send_file("sendPhoto", "photo", chat, thumb, "🖼 Thumbnail — " + (title or "recap"),
                  kb([("🖼 နောက်တစ်ပုံ", f"thumb:{dirid}"), ("✨ AI Thumbnail", f"aithumb:{dirid}")]))
    txt = os.path.join(outdir, "recap.txt")
    if os.path.exists(txt):
        send_long(chat, "📝 Recap script:\n\n" + open(txt).read())
    log(f"job done chat={chat} in {mins:.1f} min")
    if os.path.exists(txt):                       # description + headline options arrive on their own for every new movie
        threading.Thread(target=lambda: (do_describe(chat, dirid), do_aithumb_options(chat, dirid)), daemon=True).start()

RETRY = {}                    # failed job id -> job fields, for the retry button
TIMING_FILE = os.path.join(HERE, ".job_timing.json")

def record_timing(src_min, mins):
    """Keep the last runs so the next queue message can promise a real number."""
    if not src_min or mins <= 0:
        return
    try:
        rows = json.load(open(TIMING_FILE))
    except Exception:
        rows = []
    rows.append({"src": round(src_min, 2), "mins": round(mins, 2)})
    json.dump(rows[-20:], open(TIMING_FILE, "w"))

def eta_text(url):
    """How long this one will take, from the measured minutes-per-source-minute of recent jobs."""
    try:
        rows = json.load(open(TIMING_FILE))
        rates = sorted(r["mins"] / r["src"] for r in rows if r.get("src"))
    except Exception:
        rates = []
    if len(rates) < 3:
        return "Video အရှည်ပေါ်မူတည်ပြီး ၂–၂၀ မိနစ်ခန့် ကြာနိုင်ပါတယ်။"
    rate = rates[len(rates) // 2]
    return (f"ယခင် job {len(rates)} ခုအရ source ၁ မိနစ်ကို ~{rate:.1f} မိနစ် ကြာပါတယ် "
            f"(ဥပမာ ၅ မိနစ် video ≈ {rate * 5:.0f} မိနစ်)။")

def worker():
    while True:
        job = JOBS.get()
        try:
            with STATE_LOCK:
                if job.get("cancelled") or job not in STATE["pending"]:
                    continue                           # cancelled while waiting
                STATE["pending"].remove(job)
                STATE["current"] = job
            save_queue()
            try:
                run_job(job)
            except Exception as e:
                log(f"job crashed: {e}")
                edit(job["chat"], job.get("mid"), f"❌ Error: {e}")
            finally:
                with STATE_LOCK:
                    STATE["current"] = None
                save_queue()
        finally:
            JOBS.task_done()

PENDING_LANG = {}      # token -> (chat, url); the language buttons shown for a pasted link
PENDING_NAME = {}      # chat -> display name, learned when someone is turned away at the door

def ask_lang(chat, url):
    """A link was pasted: pick the language, then the voice and the rest, before the job starts."""
    tok = uuid.uuid4().hex[:8]
    PENDING_LANG[tok] = {"chat": chat, "url": url, "opts": dict(get_s(chat))}
    rows = [[(lab, f"lang:{tok}:{code}") for code, lab in OUT_LANGS]]
    send(chat, f"🌐 ဘယ်ဘာသာစကားနဲ့ recap လုပ်မလဲ?\n{url}", kb(*rows))

def users_screen():
    g = guests()
    icon = {"member": "👤"}
    lines = ["👥 သုံးခွင့်ရှိသူများ\n"]
    lines += [f"👑 {i} — admin" for i in sorted(ADMINS)]
    lines += [f"{icon.get(v.get('role'), '👤')} {v['name']} — {i}"
              + ("  📺 ကိုယ်ပိုင် channel" if has_own_channel(i) else "")
              for i, v in sorted(g.items(), key=lambda kv: str(kv[1]['name']))]
    if not g:
        lines.append("ဧည့်သည် မရှိသေးပါ")
    lines.append("\n" + "\n".join(ROLES.values()))
    lines.append("\nလူအသစ် ထည့်ဖို့: သူ့ကို bot ဆီ စာပို့ခိုင်းပါ — ✅ ခလုတ် ရောက်လာပါမယ်")
    rows = [[(f"🚫 {str(v['name'])[:16]} ကို ပိတ်", f"deny:{i}")]
            for i, v in sorted(g.items(), key=lambda kv: str(kv[1]["name"]))]
    rows.append([("🔄 Refresh", "users")])
    return "\n".join(lines), kb(*rows)

def bank_screen():
    """What narration examples the script writer can imitate, per language."""
    try:
        import json as _j
        rows = [_j.loads(l) for l in open(os.path.join(HERE, "style_bank", "bank.jsonl"), encoding="utf-8") if l.strip()]
    except Exception as e:
        return f"⚠️ style bank ဖတ်မရပါ: {e}"
    out = ["📚 Style bank — ဇာတ်ညွှန်းရေးတဲ့အခါ အတုယူတဲ့ လူ့အသံ နမူနာများ\n"]
    for code, lab in OUT_LANGS:
        rs = [r for r in rows if r.get("lang", "my") == code]
        chans = sorted({r["channel"] for r in rs})
        mark = "✅" if len(chans) >= 4 else "⚠️" if chans else "❌"
        out.append(f"{mark} {lab}: နမူနာ {len(rs)} ခု · channel {len(chans)} ခု")
        if chans:
            out.append("   " + ", ".join(chans))
    out.append("\nခြုံကြည့်ရင် ဇာတ်ညွှန်းတစ်ခုမှာ နမူနာ ၄ ခုပဲ သုံးပါတယ် (channel တစ်ခုကို တစ်ခုစီ)။\n"
               "channel ၄ ခု ပြည့်ပြီးရင် ထပ်ထည့်တာထက် မကြိုက်တဲ့ channel ဖြုတ်တာက ပိုထိရောက်ပါတယ်။")
    return "\n".join(out)

def bank_kb():
    return kb([("➕ Channel ထည့်", "bankadd")], [("🔄 Refresh", "bank")])

def quota_hint():
    """One line of warning when Gemini is nearly out: the job still runs, but on the weaker fallbacks."""
    try:
        r = _recap_mod()
        keys, used, cap = r.gemini_keys(), r.gemini_usage()["used"], r.GEMINI_DAILY
        left = lambda models: cap * len(keys) * len(models) - sum(
            used.get(r._kid(k), {}).get(m, 0) for k in keys for m in models)
        n = min(left(r.GEMINI_TTS_MODELS) // JOB_COST["tts"],
                left([r.GEMINI_TEXT_MODEL] + r.GEMINI_TEXT_FALLBACK) // JOB_COST["text"])
    except Exception:
        return ""
    if n >= 3:
        return ""
    return ("🔴 Gemini ကုန်ပြီ — အသံက edge-tts နဲ့ ထွက်မယ် (အရည်အသွေး ကျမယ်)\n\n" if n <= 0 else
            f"⚠️ Gemini quota နည်းနေပြီ (recap ~{n} ခုစာ) — /quota ကြည့်ပါ\n\n")

def setup_screen(tok):
    """Voice/style/music/quality for this one link, then start."""
    p = PENDING_LANG[tok]
    o, url = p["opts"], p["url"]
    def mark(cond, label):
        return ("✓ " if cond else "") + label
    langs = [(mark(o["lang"] == c, lab), f"jset:{tok}:lang:{c}") for c, lab in OUT_LANGS]
    voices = [(mark(o["voice"] == v, f"{v} {g}"), f"jset:{tok}:voice:{v}") for v, g in VOICES]
    styles = [(mark(o["style"] == k, lab), f"jset:{tok}:style:{k}") for k, lab in STYLES]
    music = [(mark(o["music"] != "none", "🎵 Music ဖွင့်"), f"jset:{tok}:music:auto"),
             (mark(o["music"] == "none", "🎵 ပိတ်"), f"jset:{tok}:music:none")]
    bgrow = [(mark(o.get("bg", "none") == "none", "🔇 မူရင်းအသံ ပိတ်"), f"jset:{tok}:bg:none"),
             (mark(o.get("bg", "none") != "none", "🔊 မူရင်းအသံ ဖွင့်"), f"jset:{tok}:bg:auto")]
    qual = [(mark(o["quality"] == k, lab), f"jset:{tok}:quality:{k}") for k, lab in QUALITIES]
    audio = [(f"🎧 Audio-only: {'ဖွင့်' if o['audio'] else 'ပိတ်'}", f"jset:{tok}:audio:toggle")]
    text = (f"⚙️ ဒီ link အတွက် ဆက်တင်\n{url}\n\n"
            f"🌐 {dict(OUT_LANGS)[o['lang']]}\n"
            f"🎙 အသံ: {o['voice']}\n"
            f"🎭 ပြောပုံ: {o['style']} ({'ပြင်းထန် recap narrator' if o['style'] == 'A' else 'နွေးထွေး ဇာတ်ပြောသူ'})\n"
            f"🎵 Music: {'ပိတ်' if o['music'] == 'none' else 'ဖွင့် (auto)'}\n"
            f"🔊 မူရင်းနောက်ခံအသံ: {'ပိတ်' if o.get('bg', 'none') == 'none' else 'ဖွင့်'}\n"
            f"📺 Quality: {o['quality']}\n🎧 Audio-only: {'ဖွင့်' if o['audio'] else 'ပိတ်'}\n\n"
            + quota_hint() +
            "ပြောင်းချင်တာ နှိပ်ပြီး ▶️ စတင်မယ် ကို နှိပ်ပါ။")
    return text, kb(langs, voices, styles, music, bgrow, qual, audio,
                    [("▶️ စတင်မယ်", f"jgo:{tok}"), ("❌ မလုပ်တော့", f"jno:{tok}")])

def add_job(chat, url, opts, redo=None, note=""):
    with STATE_LOCK:
        pos = len(STATE["pending"]) + (1 if STATE["current"] else 0)
    job = {"id": uuid.uuid4().hex[:8], "chat": chat, "url": url, "opts": dict(opts)}
    if redo:
        job["redo"] = redo
    job["mid"] = send(chat, f"🕒 queue ထဲ ထည့်ပြီး (ရှေ့မှာ {pos} ခု){note}\n{opts_line(opts)}\n{url}"
                            "\n\n" + eta_text(url), cancel_kb(job))
    enqueue(job)

# ---------- screens ----------
def menu_screen(chat):
    s = get_s(chat)
    def mark(cond, label):
        return ("✓ " if cond else "") + label
    voices = [(mark(s["voice"] == v, f"{v} {g}"), f"set:voice:{v}") for v, g in VOICES]
    styles = [(mark(s["style"] == k, lab), f"set:style:{k}") for k, lab in STYLES]
    music = [(mark(s["music"] != "none", "🎵 Music ဖွင့်"), "set:music:auto"),
             (mark(s["music"] == "none", "🎵 ပိတ်"), "set:music:none")]
    bgrow = [(mark(s["bg"] == "none", "🔇 မူရင်းအသံ ပိတ် (default)"), "set:bg:none"),
             (mark(s["bg"] != "none", "🔊 မူရင်း နောက်ခံအသံ ဖွင့်"), "set:bg:auto")]
    langs = [(mark(s.get("lang", "my") == c, lab), f"set:lang:{c}") for c, lab in OUT_LANGS]
    qual = [(mark(s["quality"] == k, lab), f"set:quality:{k}") for k, lab in QUALITIES]
    audio = [(f"🎧 Audio-only: {'ဖွင့်' if s['audio'] else 'ပိတ်'}", "set:audio:toggle")]
    text = ("🔗 YouTube / RedNote link ကို ဒီ chat ရဲ့ စာရိုက်တဲ့ box ထဲ paste လုပ်ပြီး ပို့လိုက်ရုံပါပဲ။\n\n"
            "⚙️ ဆက်တင်\n\n"
            f"🌐 ဘာသာစကား: {dict(OUT_LANGS)[s.get('lang', 'my')]}\n"
            f"🎙 အသံ: {s['voice']}\n🎭 ပြောပုံ: {s['style']} ({'ပြင်းထန် recap narrator' if s['style'] == 'A' else 'နွေးထွေး ဇာတ်ပြောသူ'})\n"
            f"🎵 Music: {'ပိတ်' if s['music'] == 'none' else 'ဖွင့် (auto)'}\n"
            f"🔊 မူရင်းနောက်ခံအသံ: {'ပိတ်' if s['bg'] == 'none' else 'ဖွင့်'}\n"
            f"📺 Quality: {s['quality']}\n🎧 Audio-only: {'ဖွင့်' if s['audio'] else 'ပိတ်'}\n\n"
            "နှိပ်ပြီး ပြောင်းပါ။ နောက် job တွေကစပြီး သက်ရောက်ပါမယ်။")
    extra = [("📚 Style bank", "bank"), ("🔑 YouTube channel", "ytlogin")]
    rows = [langs, voices, styles, music, bgrow, qual, audio, extra]
    if chat in ADMINS:
        rows.append([("👥 သုံးခွင့်ရှိသူများ", "users"), ("📊 Queue", "queue")])
    else:
        rows.append([("📊 Queue", "queue"), ("🔑 Quota", "quota")])
    return text, kb(*rows)

def status_screen(chat):
    """One place for everything about work in flight; the menu no longer lists these separately."""
    s, cur = get_s(chat), STATE["current"]
    rows = [[("📊 Queue", "queue"), ("🔑 Quota", "quota")], [("⚙️ ဆက်တင်", "menu")]]
    if cur:
        rows.insert(0, [("🛑 လုပ်နေတာ ရပ်", f"cancel:{cur['id']}")])
    return "\n".join([opts_line(s),
                       f"▶️ လုပ်နေတာ: {cur['url'] if cur else '—'}",
                       f"🕒 စောင့်နေတာ: {len(STATE['pending'])} ခု"]), kb(*rows)

def queue_screen():
    with STATE_LOCK:
        cur, pend = STATE["current"], list(STATE["pending"])
    if not cur and not pend:
        return "📭 Queue ထဲ အလုပ် မရှိပါ။", kb([("⚙️ ဆက်တင်", "menu"), ("🔑 Quota", "quota")])
    lines, rows = [], []
    if cur:
        lines.append(f"▶️ လုပ်နေဆဲ: {short(cur['url'])}")
        rows.append([(f"🛑 ရပ်မယ်: {short(cur['url'], 28)}", f"cancel:{cur['id']}")])
    for i, j in enumerate(pend, 1):
        lines.append(f"{i}. {short(j['url'])}")
        rows.append([(f"❌ {i}. {short(j['url'], 30)}", f"cancel:{j['id']}")])
    rows.append([("🔄 Refresh", "queue"), ("⚙️ ဆက်တင်", "menu")])
    return "📊 Queue\n\n" + "\n".join(lines), kb(*rows)

def _recap_mod():
    """Fresh import of recap.py (for the Gemini key/usage helpers; picks up edits without a bot restart)."""
    spec = importlib.util.spec_from_file_location("recap_helpers", RECAP)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m

# Gemini requests one recap spends, measured from run logs. Used to turn raw quota into "how many more".
JOB_COST = {"tts": 6, "text": 20, "embed": 1}

def quota_screen():
    """Every quota a recap spends, and what is actually left to spend it on."""
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    try:
        r = _recap_mod()
        keys = r.gemini_keys()
        used = r.gemini_usage()["used"]
        cap = r.GEMINI_DAILY
        import humanize as hm
    except Exception as e:
        return f"⚠️ quota ဖတ်မရပါ: {e}", kb([("⚙️ ဆက်တင်", "menu")])

    groups = [("tts", "🎙 အသံ", r.GEMINI_TTS_MODELS),
              ("text", "✍️ ဇာတ်ညွှန်း · title · thumbnail", [r.GEMINI_TEXT_MODEL] + r.GEMINI_TEXT_FALLBACK),
              ("embed", "🧠 Style bank", [hm.EMBED_MODEL])]
    bar = lambda left, total: "▰" * round(10 * left / max(total, 1)) + "▱" * (10 - round(10 * left / max(total, 1)))
    out, jobs_left = [], []
    for kind, head, models in groups:
        total = cap * len(keys) * len(models)
        spent = sum(min(used.get(r._kid(k), {}).get(m, 0), cap) for k in keys for m in models)
        left = total - spent
        dead = sum(1 for k in keys if all(used.get(r._kid(k), {}).get(m, 0) >= cap for m in models))
        mark = "🟢" if left > total * 0.5 else "🟡" if left > total * 0.2 else "🔴"
        out.append(f"{mark} {head}  {bar(left, total)}  {left}/{total}"
                   + (f"  ({dead}/{len(keys)} key ကုန်)" if dead else ""))
        # The totals hide which model is actually short: the first one is the good one, and when
        # it runs out the work carries on with weaker fallbacks without the number moving.
        for m in models:
            ms = sum(min(used.get(r._kid(k), {}).get(m, 0), cap) for k in keys)
            gone = sum(1 for k in keys if used.get(r._kid(k), {}).get(m, 0) >= cap)
            if ms:
                out.append(f"      └ {m}: ကျန် {cap * len(keys) - ms}"
                           + (f" · key {gone}/{len(keys)} ကုန်" if gone else ""))
        jobs_left.append(left // JOB_COST[kind])

    n = min(jobs_left)
    verdict = (f"✅ ဒီနေ့ recap ခန့်မှန်း {n} ခု ထပ်လုပ်နိုင်" if n >= 3 else
               f"⚠️ ဒီနေ့ recap {n} ခုသာ ထပ်လုပ်နိုင်" if n else
               "🔴 Gemini ကုန်ပြီ — အသံက edge-tts၊ စာက FreeModel နဲ့ ဆက်သွားပါမယ်")
    tight = [h for (kind, h, _), j in zip(groups, jobs_left) if j == n]

    pac = ZoneInfo("America/Los_Angeles")
    now = datetime.now(pac)
    nxt = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    mm = nxt.astimezone(ZoneInfo("Asia/Yangon"))
    secs = int((nxt - now).total_seconds())
    other = [f"🎧 Groq Whisper (စာသားပြောင်း): {'✅ key ရှိ' if r.GROQ_KEY else '❌ key မရှိ'}",
             f"🤖 FreeModel / Claude (ပြင်ဆင်မှု): {'✅ key ရှိ' if r.FM_KEY else '❌ key မရှိ'}",
             "   (ဒီနှစ်ခုက ကျန်ရှိမှု ပြန်မပြောလို့ ရေတွက်လို့ မရပါ)"]
    text = (f"🔑 Quota — Gemini key {len(keys)} ခု · model တစ်ခုစီ တစ်ရက် {cap} ကြိမ်\n"
            "⚠️ Google က key အလိုက် မဟုတ်ဘဲ project အလိုက် ရေတွက်ပါတယ် — "
            "key တွေ project တူရင် အောက်က ဂဏန်းက အမှန်ထက် များနေပါမယ်\n\n"
            + "\n".join(out)
            + f"\n\n{verdict}" + (f"\n   ကန့်သတ်နေတာ: {', '.join(tight)}" if n < 3 else "")
            + "\n\n" + "\n".join(other)
            + f"\n\n🔄 Reset: မြန်မာအချိန် {mm.strftime('%H:%M')} "
              f"(နောက် {secs // 3600} နာရီ {secs % 3600 // 60} မိနစ်)")
    return text, kb([("🔄 Refresh", "quota"), ("⚙️ ဆက်တင်", "menu")])

# recap.py logs in English, as the rest of the code does; the chat is Burmese. Translate the
# warnings that are written for the person rather than for whoever reads the log.
WARN_MY = [
    (r"a (\d+) min source makes a recap of about (\d+) min",
     "source က {0} မိနစ်ပဲ ရှိလို့ recap က {1} မိနစ်လောက်ပဲ ထွက်ပါမယ် — watch hours "
     "ဆည်းပူးဖို့ တိုလွန်းပါတယ်။ ရုပ်ရှင်အပြည့် သုံးပါ (/ideas မှာ copyright လွတ်တာတွေ ရှိပါတယ်)။"),
    (r"audio is ([\d.]+)s (shorter|longer) than the picture",
     "အသံက ရုပ်ထက် {0} စက္ကန့် {1}ပါတယ်"),
    (r"the streams start ([\d.]+)s apart", "အသံနဲ့ ရုပ် စတင်ချိန် {0} စက္ကန့် ကွာနေပါတယ်"),
    (r"frames are ([\d.]+)ms apart", "frame အကွာအဝေး {0}ms — မမှန်ပါ"),
    (r"the audio mix came out ([\d.]+)s for a ([\d.]+)s video",
     "အသံ {0}s / ရုပ် {1}s — အနည်းငယ် ကွာနေပါတယ်"),
]

def say_my(text):
    """A warning in the words the person reading it uses."""
    for pat, my in WARN_MY:
        m = re.search(pat, text)
        if m:
            g = [{"shorter": "တို", "longer": "ရှည်"}.get(x, x) for x in m.groups()]
            return my.format(*g)
    return text

def job_dir(dirid):
    """Validated path of a finished job's output dir, or None."""
    if not DIRID_RE.match(dirid or ""):
        return None
    d = os.path.join(JOBS_DIR, dirid)
    return d if os.path.isdir(d) else None

# ---------- callbacks (buttons) ----------
def do_thumb(chat, dirid):
    d = job_dir(dirid)
    if not d:
        send(chat, "⚠️ ဒီ job ရဲ့ ဖိုင်တွေ မတွေ့တော့ပါ")
        return
    mid = send(chat, "🖼 Thumbnail အသစ် ရွေးနေသည်…")
    try:
        r = subprocess.run([PY, RECAP, "--rethumb", d], capture_output=True, text=True, timeout=300)
    except subprocess.TimeoutExpired:
        edit(chat, mid, "❌ Thumbnail ရွေးရတာ အချိန်ကြာလွန်းလို့ ရပ်လိုက်ပြီ")
        return
    thumb = os.path.join(d, "thumbnail.jpg")
    if r.returncode == 0 and os.path.exists(thumb):
        edit(chat, mid, "🖼 အသစ်ရပါပြီ")
        send_file("sendPhoto", "photo", chat, thumb, "🖼 Thumbnail အသစ်", kb([("🖼 နောက်တစ်ပုံ", f"thumb:{dirid}"), ("✨ AI Thumbnail", f"aithumb:{dirid}")]))
    else:
        edit(chat, mid, "❌ Thumbnail မရပါ\n" + (r.stderr or r.stdout)[-300:])

AI_BUSY = threading.Lock()
PENDING_TITLE = {}            # chat -> dirid waiting for the admin's own typed headline
PENDING_SCRIPT = {}           # chat -> dirid waiting for the admin's corrected script (.txt or text)
PENDING_YTCODE = set()        # chats that were sent a Google consent link and owe us the code
YT_POLLS = {}                 # chat -> message id of the device-login screen being waited on
IDEAS = {}                    # chat -> the candidates its last /ideas offered

def do_trends(chat, lang):
    lang = lang if lang in dict(OUT_LANGS) else "my"
    mid = send(chat, "📊 ရေပန်းစားမှု စစ်နေပါတယ်…")
    try:
        r = subprocess.run([PY, os.path.join(HERE, "trends.py"), "--lang", lang],
                           capture_output=True, text=True, env=yt_env(chat), timeout=180)
        d = json.loads(r.stdout.strip().splitlines()[-1])
    except Exception as e:
        edit(chat, mid, f"❌ မရပါ: {e}")
        return
    L = [f"📊 {d['market']} ({d['geo']}) — {dict(OUT_LANGS)[lang]}", ""]
    if d["watching"]:
        L.append("📺 အခု အကြည့်အများဆုံး ရုပ်ရှင်/ဇာတ်လမ်း:")
        L += [f"   {w['views']:>10,}  {w['channel'][:18]} — {w['title'][:44]}" for w in d["watching"]]
    else:
        L.append("📺 ဒီနိုင်ငံအတွက် YouTube chart မရှိပါ")
    if d["searching"]:
        L += ["", "🔎 Google မှာ ရှာနေကြတာ:"]
        L += [f"   {s['term'][:30]}  ({s['traffic']})" for s in d["searching"][:5]]
    if d["measured"]:
        L += ["", f"⏰ chart ပေါ်ရောက်တဲ့ video {d['sampled']} ခု တင်တဲ့ နာရီ (ဒေသအချိန်):"]
        top = d["hours"][:6]
        mx = max((h["n"] for h in top), default=1)
        L += [f"   {h['hour']:02d}:00  {'█' * max(1, round(h['n'] * 12 / mx))}  {h['n']}" for h in top]
        if d["weekdays"]:
            L.append("   📅 " + ", ".join(f"{w['day']} {w['n']}" for w in d["weekdays"][:4]))
    else:
        L += ["", "⏰ တိုင်းလို့ရတဲ့ chart မရှိလို့ ညနေပိုင်းကိုပဲ အကြံပြုပါတယ်"]
    send_long(chat, "\n".join(L))
    api("deleteMessage", chat_id=chat, message_id=mid)

def do_ideas(chat, q):
    mid = send(chat, f"🔎 '{q}' အတွက် ရှာနေပါတယ်…")
    try:
        r = subprocess.run([PY, os.path.join(HERE, "scout.py"), "--q", q, "--n", "5"],
                           capture_output=True, text=True, env=yt_env(chat), timeout=240)
        rows = json.loads((r.stdout.strip().splitlines() or ["[]"])[-1])
    except Exception as e:
        edit(chat, mid, f"❌ ရှာမရပါ: {e}")
        return
    if not rows:
        edit(chat, mid, "ဘာမှ မတွေ့ပါ — တခြား စကားလုံးနဲ့ စမ်းကြည့်ပါ (ဥပမာ /ideas noir)")
        return
    IDEAS[chat] = rows
    on = ideas_subscribed(chat)
    edit(chat, mid, f"💡 '{q}' — {len(rows)} ခု\n\n"
                    "🟢 Public domain — လုံခြုံတယ်\n"
                    "🟡 တင်သူက CC မှတ်ထားတာ — channel က တကယ့် studio ဟုတ်မဟုတ် ကြည့်ပါ\n\n"
                    + (f"🔔 နေ့စဉ် {ideas_cfg()['hour']}:00 မှာ အလိုလို ပို့ပေးနေပါတယ်" if on
                       else "🔕 နေ့စဉ် အလိုလို မပို့ပါ"),
         kb([("🔕 နေ့စဉ် ပိတ်" if on else "🔔 နေ့စဉ် ဖွင့်", "idsub")]))
    for i, c in enumerate(rows):
        h, m = divmod(c["secs"] // 60, 60)
        length = f"{h}h{m:02d}m" if c["secs"] else "?"
        api("sendPhoto", chat_id=chat, photo=c["thumb"],
            caption=f"{c['risk']} {c['title'][:90]}\n"
                    f"📺 {c['channel']}  ·  {c['year']}  ·  {length}  ·  👁 {c['views']:,}\n"
                    f"ℹ️ {c['why']}"[:1024],
            reply_markup=kb([("🎬 နမူနာ ၃၀s", f"iprev:{i}"), ("▶️ ဒီဟာနဲ့ recap", f"iuse:{i}")],
                            [("🔗 ဖွင့်ကြည့်", c["url"])]))

def do_preview(chat, c):
    """Thirty seconds from the middle, so they can see the picture before spending a job on it."""
    mid = send(chat, f"🎬 နမူနာ ထုတ်နေပါတယ်… ({c['title'][:40]})")
    start = max(60, (c["secs"] // 2) if c["secs"] else 300)
    out = os.path.join(HERE, "recap_out", f"prev_{abs(hash(c['url'])) % 10**8}.mp4")
    try:
        r = subprocess.run([os.path.join(HERE, ".venv", "bin", "yt-dlp"), "--no-warnings", "--no-playlist",
                            "--js-runtimes", "node",
                            "-f", "bv*[height<=480][ext=mp4]+ba[ext=m4a]/b[height<=480]/b",
                            "--download-sections", f"*{start}-{start + 30}", "--force-keyframes-at-cuts",
                            "--merge-output-format", "mp4", "-o", out, c["url"]],
                           capture_output=True, text=True, timeout=300)
        if r.returncode != 0 or not os.path.exists(out):
            edit(chat, mid, "❌ နမူနာ မရပါ: " + (r.stderr or "")[-250:])
            return
        # archive.org hands back mpeg4-in-avi under an .mp4 name, which Telegram will not play
        fixed = out.replace(".mp4", "_t.mp4")
        if subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", out, "-c:v", "libx264", "-preset",
                           "veryfast", "-crf", "26", "-c:a", "aac", "-movflags", "+faststart",
                           "-vf", r"scale=-2:min(480\,ih)", fixed], capture_output=True).returncode == 0:
            os.replace(fixed, out)
        api("deleteMessage", chat_id=chat, message_id=mid)
        send_file("sendVideo", "video", chat, out, f"🎬 {c['title'][:150]}",
                  kb([("▶️ ဒီဟာနဲ့ recap လုပ်", f"iuse:{IDEAS.get(chat, []).index(c)}")]
                     if c in IDEAS.get(chat, []) else [("🔗 ဖွင့်ကြည့်", c["url"])]))
    except subprocess.TimeoutExpired:
        edit(chat, mid, "❌ နမူနာ ထုတ်ရတာ ကြာလွန်းလို့ ရပ်လိုက်ပါတယ်")
    finally:
        for f in (out, out.replace(".mp4", "_t.mp4")):
            if os.path.exists(f):
                os.remove(f)
PENDING_BANK = set()          # chats adding a style-bank channel, waiting for "lang | name | url"

def yt_token(chat, own=False):
    """Which refresh token this person publishes with.

    The admin signs the channel account in and that token is what everyone falls back to. A
    member who signs in gets a file of their own, and from then on their uploads land on their
    channel instead.
    """
    mine = os.path.join(HERE, f".youtube_token.{chat}.json")
    shared = os.path.join(HERE, ".youtube_token.json")
    if own:
        return shared if chat in ADMINS else mine
    return mine if os.path.exists(mine) else shared

def yt_env(chat):
    return {**os.environ, "RECAP_YT_TOKEN": yt_token(chat)}

def has_own_channel(chat):
    return os.path.exists(os.path.join(HERE, f".youtube_token.{chat}.json"))

def yt_channel_name(chat):
    r = subprocess.run([PY, os.path.join(HERE, "publish.py"), "whoami"], capture_output=True, text=True,
                       env=yt_env(chat), timeout=60)
    return r.stdout.strip().splitlines()[-1] if r.returncode == 0 and r.stdout.strip() else ""

def stop_ytpoll(chat):
    """Stop waiting on an earlier login, so an abandoned one cannot connect a channel later."""
    old = YT_POLLS.pop(chat, None)
    if old:
        try:
            old[1].terminate()
        except Exception:
            pass

def do_ytdevice(chat):
    """Google's device flow: they tap a link, approve, and the bot notices - nothing to copy back."""
    stop_ytpoll(chat)
    env = {**os.environ, "RECAP_YT_TOKEN": yt_token(chat, own=True)}
    # A member is asked only for upload rights: the consent screen then offers to hand over
    # video uploads instead of the whole account, which is what people balk at.
    scope = "full" if chat in ADMINS else "upload"
    r = subprocess.run([PY, os.path.join(HERE, "publish.py"), "device", "start", "--scope", scope],
                       capture_output=True, text=True, env=env)
    if r.returncode != 0:
        send(chat, "❌ " + (r.stderr or r.stdout)[-300:])
        return
    j = json.loads(r.stdout.strip().splitlines()[-1])
    link = j.get("verification_url_complete") or j.get("verification_url")
    code, mins = j.get("user_code", ""), max(1, j.get("expires_in", 1800) // 60)
    head = ("🔗 <b>Channel အဓိက ကို bot နဲ့ ချိတ်ဆက်ခြင်း</b>" if chat in ADMINS else
            "🔗 <b>သင့် YouTube channel ကို bot နဲ့ ချိတ်ဆက်ခြင်း</b>")
    # Google's own wording cannot be changed - it is deliberately unspoofable - so set the
    # expectation here instead, where the words are ours, before they ever see that screen.
    mid = send(chat, f"{head}\n"
                     "ချိတ်ပြီးရင် သင့် recap တွေကို bot က သင့် channel ပေါ် တိုက်ရိုက် တင်ပေးပါမယ်။\n\n"
                     "1️⃣ အောက်က ခလုတ်နဲ့ စာမျက်နှာ ဖွင့်ပါ\n"
                     "2️⃣ ဒီ code ကို ထည့်ပါ — <b>နှိပ်လိုက်ရင် copy ဖြစ်သွားမယ်</b>\n\n"
                     f"<code>{html.escape(code)}</code>\n\n"
                     "3️⃣ သင့် channel ရဲ့ account ကို ရွေးပြီး ခွင့်ပြုပါ\n\n"
                     "━━━━━━━━━━━━━━\n"
                     "📱 <b>Google ရဲ့ စာမျက်နှာမှာ ဘာမြင်ရမလဲ</b>\n"
                     + (f"“… wants access to your Google Account”\n"
                        f"“▸ Manage your YouTube videos”\n\n"
                        "ဒါက Google ရေးထားတဲ့ စာသားပါ — ပြင်လို့ မရပါဘူး။ အဓိပ္ပါယ်က "
                        "<b>bot ကို video တင်ခွင့် ပေးတာ</b>ပါ။ သင့် password, email, "
                        "တခြား Google ဝန်ဆောင်မှုတွေ ဘာမှ မပါပါဘူး။\n"
                        if chat not in ADMINS else
                        "“… wants access to your Google Account”\n\n")
                     + "❗ “Google hasn’t verified this app” ပြရင် <b>Advanced → Go to…</b> နှိပ်ပါ။\n"
                     + f"⏳ Code သက်တမ်း {mins} မိနစ်။ ပြီးတာနဲ့ ဒီစာ အလိုလို ပြောင်းသွားပါမယ်။",
               kb([("🌐 စာမျက်နှာ ဖွင့်", link)], [("✖️ မလုပ်တော့ဘူး", "ytcancel")]),
               parse_mode="HTML")
    proc = subprocess.Popen([PY, os.path.join(HERE, "publish.py"), "device", "poll", j["device_code"],
                             "--expires", str(j.get("expires_in", 1800))],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
    YT_POLLS[chat] = (mid, proc)
    try:
        so, se = proc.communicate(timeout=j.get("expires_in", 1800) + 60)
        out, rc = (se or so), proc.returncode
    except subprocess.TimeoutExpired:
        proc.kill()
        out, rc = "စောင့်ချိန် ကုန်သွားပါပြီ", 1
    if YT_POLLS.pop(chat, None) is None:
        return                       # cancelled, or a second /ytlogin took over - it owns the screen
    if rc == 0:
        name = yt_channel_name(chat)
        edit(chat, mid, "✅ YouTube ချိတ်ဆက်ပြီးပါပြီ" + (f"\n📺 {name}" if name else "")
             + ("" if chat in ADMINS else "\n\nသင့် recap တွေ အခုကစပြီး ဒီ channel ပေါ် တက်ပါမယ်။"))
    else:
        edit(chat, mid, "❌ မရပါ: " + out[-300:], kb([("🔁 ပြန်စမ်း", "ytlogin")]))

def do_ytcode(chat, pasted):
    r = subprocess.run([PY, os.path.join(HERE, "publish.py"), "authcode", "youtube", pasted],
                       capture_output=True, text=True,
                       env={**os.environ, "RECAP_YT_TOKEN": yt_token(chat, own=True)})
    if r.returncode == 0:
        send(chat, "✅ YouTube ချိတ်ဆက်ပြီးပါပြီ — အခု 🌐 Public ပြောင်းတာပါ လုပ်လို့ရပါပြီ"
                   + ("" if chat in ADMINS else "\n\n📺 သင့် recap တွေ အခုကစပြီး သင့်ကိုယ်ပိုင် channel ပေါ် တက်ပါမယ်။"))
    else:
        PENDING_YTCODE.add(chat)
        send(chat, "❌ မရပါ: " + (r.stderr or r.stdout)[-300:]
             + "\n\nလိပ်စာတစ်ခုလုံးကို ထပ်ပို့ကြည့်ပါ (code က တစ်ခါသုံးမို့ /ytlogin ကနေ link အသစ် ယူရနိုင်ပါတယ်)")

def do_bankadd(chat, line):
    """`lang | channel name | url [url ...]` -> build_bank.py, which fetches the channel's own captions."""
    parts = [x.strip() for x in line.split("|")]
    urls = [u for u in (parts[2].split() if len(parts) > 2 else []) if supported(u)]
    if len(parts) < 3 or parts[0] not in dict(OUT_LANGS) or not urls:
        send(chat, "❓ ပုံစံက:  km | Romdoul Movies | https://youtu.be/xxxx\n"
                   "(ဘာသာစကား " + " / ".join(c for c, _ in OUT_LANGS) + ")", bank_kb())
        return
    send(chat, f"📚 {parts[1]} ({parts[0]}) ကနေ နမူနာ {len(urls)} ခု ယူနေပါတယ်…")
    r = subprocess.run([PY, os.path.join(HERE, "build_bank.py"), "--lang", parts[0],
                        "--channel", parts[1], *urls], capture_output=True, text=True)
    send(chat, ("✅ " if r.returncode == 0 else "⚠️ ") + (r.stdout or r.stderr)[-700:])
    send(chat, bank_screen(), bank_kb())

def do_fixscript(chat, dirid, new_text):
    d = job_dir(dirid)
    txt, marked_p = os.path.join(d, "recap.txt"), os.path.join(d, "recap_marked.txt")
    try:
        import humanize
        before = open(txt, encoding="utf-8").read()
        n = humanize.record_edits(before, new_text)
        marked = open(marked_p, encoding="utf-8").read() if os.path.exists(marked_p) else ""
        res = humanize.apply_to_marked(marked, new_text) if marked else None
    except Exception as e:
        log(f"fixscript failed: {e}")
        send(chat, f"⚠️ ဇာတ်ညွှန်း စစ်လို့မရပါ: {e}")
        return
    msg = f"🧠 ပြင်ထားတဲ့ စာကြောင်း {n} ခု သင်ယူပြီး — နောက် script တွေမှာ ဒီစကားပြောပုံကို အတုယူမယ်။"
    if res:
        shutil.copy(marked_p, marked_p + ".bak")
        open(marked_p, "w", encoding="utf-8").write(res)
        open(txt, "w", encoding="utf-8").write(new_text.strip() + "\n")
        send(chat, msg + "\n✅ ပြင်ထားတဲ့ ဇာတ်ညွှန်းနဲ့ အသံ ပြန်ထုတ်လို့ရပါပြီ။", kb([("🔁 အသံထုတ်မယ်", f"redo:{dirid}")]))
    else:
        send(chat, msg + "\nℹ️ စာကြောင်းအရေအတွက် မူရင်းနဲ့ မတူလို့ (ထည့်/ဖျက်ထားလို့) video ထဲ ပြန်မထည့်ပေးနိုင်ပါ — "
                         "စာကြောင်း အရေအတွက် မပြောင်းဘဲ ပြင်ရင် ပြန်ထုတ်ပေးနိုင်မယ်။")
AI_PY = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ai_thumb.py")

def read_options(d):
    try:
        o = json.load(open(os.path.join(d, "thumb_options.json"), encoding="utf-8"))
        return [x for x in o if isinstance(x, str) and x.strip()]
    except Exception:
        return []

def show_options(chat, dirid, d):
    o = read_options(d)
    if not o:
        send(chat, "⚠️ Title ရွေးချယ်စရာ မရပါ — ပြန်ကြိုးစားပါ", kb([("🆕 Title အသစ်များ", f"aithumbn:{dirid}")]))
        return
    lines = ["🔥 Thumbnail Title ရွေးပါ (Claude + Gemini ဆွေးနွေးပြီး အမှတ်အများဆုံးအစဉ်)\n"]
    for i, t in enumerate(o):
        lines.append(f"{i + 1}️⃣  " + "\n      ".join(x.strip() for x in t.split("|")) + "\n")
    nums = [(f"{i + 1}", f"aithumbp:{dirid}:{i}") for i in range(len(o))]
    send(chat, "\n".join(lines), kb(nums, [("🆕 Title အသစ်များ", f"aithumbn:{dirid}"),
                                           ("✏️ ကိုယ်တိုင်ရိုက်", f"aithumbc:{dirid}")]))

def do_aithumb_options(chat, dirid, regen=False):
    """Step 1: the two models debate and the admin gets 3-5 headline options to choose from."""
    d = job_dir(dirid)
    if not d:
        send(chat, "⚠️ ဒီ job ရဲ့ ဖိုင်တွေ မတွေ့တော့ပါ")
        return
    if read_options(d) and not regen:
        show_options(chat, dirid, d)
        return
    if not AI_BUSY.acquire(blocking=False):
        send(chat, "⏳ AI Thumbnail တစ်ခု လုပ်နေဆဲ — ပြီးမှ ထပ်နှိပ်ပါ")
        return
    try:
        mid = send(chat, "💬 Claude + Gemini က Title တွေ ဆွေးနွေးနေသည် (၂-၃ မိနစ်)…")
        try:
            r = subprocess.run([PY, AI_PY, d, "--options", "--retitle"], capture_output=True, text=True, timeout=900)
        except subprocess.TimeoutExpired:
            edit(chat, mid, "❌ Title ဆွေးနွေးမှု အချိန်ကြာလွန်းလို့ ရပ်လိုက်ပြီ")
            return
        if r.returncode != 0:
            edit(chat, mid, "❌ Title မရပါ\n" + (r.stderr or r.stdout)[-300:])
            return
        edit(chat, mid, "✅ Title ရွေးချယ်စရာ ရပါပြီ")
    finally:
        AI_BUSY.release()
    show_options(chat, dirid, d)

def do_aithumb(chat, dirid, title=None):
    """Step 2: poster with the admin's chosen headline (title=None -> the saved one)."""
    d = job_dir(dirid)
    if not d:
        send(chat, "⚠️ ဒီ job ရဲ့ ဖိုင်တွေ မတွေ့တော့ပါ")
        return
    if not AI_BUSY.acquire(blocking=False):
        send(chat, "⏳ AI Thumbnail တစ်ခု လုပ်နေဆဲ — ပြီးမှ ထပ်နှိပ်ပါ")
        return
    try:
        mid = send(chat, "✨ AI Thumbnail ပုံဖွဲ့နေသည်… ဇာတ်ကောင်ရွေး၊ မျက်နှာ ပြန်ပြင် (၁ မိနစ်လောက်)…")
        cmd = [PY, AI_PY, d] + (["--title", title] if title else [])
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
        except subprocess.TimeoutExpired:
            edit(chat, mid, "❌ AI Thumbnail အချိန်ကြာလွန်းလို့ ရပ်လိုက်ပြီ")
            return
        out = os.path.join(d, "thumbnail_ai.jpg")
        if r.returncode == 0 and os.path.exists(out):
            tp = os.path.join(d, "thumb_title.txt")
            t = open(tp, encoding="utf-8").read().replace("|", "·").strip() if os.path.exists(tp) else ""
            edit(chat, mid, "✨ ရပါပြီ")
            send_file("sendPhoto", "photo", chat, out, "✨ AI Thumbnail" + (f"\n🔥 {t}" if t else ""),
                      kb([("🔄 Title ပြန်ရွေး", f"aithumb:{dirid}"), ("🆕 Title အသစ်များ", f"aithumbn:{dirid}")]))
        else:
            edit(chat, mid, "❌ AI Thumbnail မရပါ\n" + (r.stderr or r.stdout)[-300:])
    finally:
        AI_BUSY.release()

def do_hd(chat, dirid):
    d = job_dir(dirid)
    hd = next((os.path.join(d, f) for f in ("recap_hd.mp4", "recap.mp4")
               if d and os.path.exists(os.path.join(d, f))), None)
    if not hd:
        send(chat, "⚠️ HD ဖိုင် မတွေ့ပါ")
        return
    mb = os.path.getsize(hd) / 1e6
    if mb > MAX_MB:
        send(chat, f"📥 HD ဖိုင် {mb:.0f} MB — Telegram cloud limit ({MAX_MB} MB) ထက်ကြီးလို့ ပို့မရပါ။\n"
                   f"ဖိုင်က ဒီမှာ ရှိတယ်:\n{hd}\n\n(Local Bot API server ဖွင့်ရင် 2GB အထိ ပို့နိုင်တယ်: ./setup_local_api.sh)")
        return
    mid = send(chat, f"📥 HD ဖိုင် ({mb:.0f} MB) ပို့နေသည်…")
    ok = send_file("sendDocument", "document", chat, hd, "📥 HD master")
    edit(chat, mid, "📥 HD ဖိုင် ပို့ပြီး" if ok else "❌ HD ဖိုင် ပို့မရပါ")

# ---------- publish (YouTube / TikTok) ----------
PENDING_DESC = {}             # chat -> dirid waiting for the admin's own description text
PUB_BUSY = threading.Lock()
PRIVS = [("private", "🔒 Private"), ("unlisted", "🔗 Unlisted"), ("public", "🌐 Public")]
SETUP_TEXT = {
    "youtube": ("▶️ YouTube ချိတ်ဖို့ တစ်ခါပဲ လုပ်ရမယ်:\n"
                "1) console.cloud.google.com မှာ project အသစ်ဆောက် → \"YouTube Data API v3\" ကို Enable\n"
                "2) OAuth consent screen (External) ဖြည့် → Test users ထဲ ကိုယ့် Gmail ထည့်\n"
                "3) Credentials → Create OAuth client ID → Application type: Desktop app → JSON download\n"
                "4) ဖိုင်ကို {here}/.youtube_client.json နာမည်နဲ့ သိမ်း\n"
                "5) terminal မှာ: cd {here} && .venv/bin/python publish.py auth youtube\n"
                "   (browser ပွင့်လာမယ် → ခွင့်ပြု)\n\n"
                "⚠️ Google audit မအောင်သေးတဲ့ project က video တွေကို private အဖြစ်ပဲ တင်ခွင့်ပေးတတ်တယ်။ "
                "Public လုပ်ချင်ရင် YouTube Studio ကနေ ပြောင်းပါ (သို့) API audit တောင်းပါ။"),
    "tiktok": ("🎵 TikTok ချိတ်ဖို့ တစ်ခါပဲ လုပ်ရမယ်:\n"
               "1) developers.tiktok.com မှာ app ဆောက် → Products: Login Kit + Content Posting API (Direct Post) ထည့်\n"
               "2) Redirect URI = http://localhost:8765/callback  (ဒီအတိုင်းအတိအကျ)\n"
               "3) Client key / Client secret ကို {here}/.tiktok_client.json ထဲ ဒီပုံစံနဲ့ သိမ်း:\n"
               "   {{\"client_key\": \"...\", \"client_secret\": \"...\"}}\n"
               "4) terminal မှာ: cd {here} && .venv/bin/python publish.py auth tiktok\n\n"
               "⚠️ TikTok audit မအောင်သေးတဲ့ app က private (SELF_ONLY) ပဲ တင်ခွင့်ရတယ်။ Public အတွက် app audit လိုတယ်။ "
               "Sandbox အတွင်းမှာ ကိုယ့် TikTok account ကို target user အဖြစ် ထည့်ထားရမယ်။")}

DESCRIBING = {}                 # dirid -> the chat already waiting on it
_DESC_LOCK = threading.Lock()

def do_describe(chat, dirid, force=False, announce=True):
    """Write publish.json (AI description) and show it with the publish button."""
    d = job_dir(dirid)
    if not d:
        return
    # Writing a description is a Gemini call over the whole script and takes minutes. Pressing
    # /publish again while it runs used to start a second identical one, silently.
    with _DESC_LOCK:
        if dirid in DESCRIBING:
            send(chat, "⏳ Description ရေးနေတုန်းပါ — ပြီးတာနဲ့ ပြပါမယ်")
            return
        DESCRIBING[dirid] = chat
    mid = send(chat, "📝 Description ရေးနေပါတယ်… (၁–၃ မိနစ်)")
    try:
        r = subprocess.run([PY, os.path.join(HERE, "publish.py"), "describe", d] + (["--force"] if force else []),
                           capture_output=True, text=True, timeout=600)
    except subprocess.TimeoutExpired:
        edit(chat, mid, "❌ Description ရေးတာ အချိန်ကြာလွန်းလို့ ရပ်လိုက်ပြီ")
        return
    finally:
        with _DESC_LOCK:
            DESCRIBING.pop(dirid, None)
    if r.returncode != 0 or not os.path.exists(os.path.join(d, "publish.json")):
        edit(chat, mid, "❌ Description မရပါ\n" + (r.stderr or r.stdout)[-300:])
        return
    api("deleteMessage", chat_id=chat, message_id=mid)
    if announce:
        text, markup = pub_screen(chat, dirid)
        send(chat, text, markup)

def risk_text(d):
    # risk_check may shell out to yt-dlp for the licence: never let that take the screen down
    try:
        lv, why = publish.risk_check(d)
    except Exception as e:
        return f"⚪ Copyright အန္တရာယ် မစစ်နိုင်ပါ ({e})"
    head = {"high": "🔴 Copyright အန္တရာယ် မြင့်", "medium": "🟡 Copyright အန္တရာယ် အလယ်အလတ်", "low": "🟢 Copyright အန္တရာယ် နည်း"}[lv]
    tip = "\n👉 ပထမဆုံးတင်ရင် Unlisted အရင်ပဲ (Public ရွေးထားလည်း Unlisted ဖြစ်မယ်)။ Studio မှာ claim စစ်ပြီးမှ Public ပြောင်းပါ။"
    return head + " (ခန့်မှန်းချက်သာ — Content ID ကို ကြိုစမ်းလို့ မရပါ)\n" + "\n".join("• " + w for w in why) + tip

def do_copyright_check(chat, dirid):
    d = job_dir(dirid)
    mid = send(chat, "🔍 YouTube ကို မေးနေသည်…")
    r = subprocess.run([PY, os.path.join(HERE, "publish.py"), "check", d], capture_output=True, text=True,
                       env=yt_env(chat))
    if r.returncode != 0:
        edit(chat, mid, "❌ " + (r.stderr.strip().splitlines() or ["စစ်မရပါ"])[-1][:500])
        return
    out = {}
    for l in r.stdout.splitlines():
        k, _, v = l.partition(" ")
        out.setdefault(k, []).append(v)
    icon = {"ok": "✅", "bad": "🚫", "gone": "🚫"}.get(out.get("VERDICT", [""])[0], "ℹ️")
    edit(chat, mid, f"{icon} {out.get('URL', [''])[0]}\n" + "\n".join("• " + n for n in out.get("NOTE", [])))

def do_make_public(chat, dirid):
    mid = send(chat, "🌐 Public ပြောင်းနေသည်…")
    r = subprocess.run([PY, os.path.join(HERE, "publish.py"), "public", job_dir(dirid)], capture_output=True, text=True,
                       env=yt_env(chat))
    if r.returncode != 0:
        edit(chat, mid, "❌ " + (r.stderr.strip().splitlines() or ["မပြောင်းရပါ"])[-1][:500])
    else:
        edit(chat, mid, "✅ Public ဖြစ်သွားပါပြီ\n" + r.stdout.strip().splitlines()[0][4:])

# ---------- job retention ----------
KEEP_DAYS = 7          # a finished job's files are deleted this many days after it ran
KEEP_LAST = 1          # ...but the newest job is always kept, however old it is

def job_age_days(dirid):
    """Days since the job ran, from its own 20261213-054611_<chat> name (mtime if unparsable)."""
    try:
        return (time.time() - time.mktime(time.strptime(dirid[:15], "%Y%m%d-%H%M%S"))) / 86400
    except ValueError:
        return (time.time() - os.path.getmtime(os.path.join(JOBS_DIR, dirid))) / 86400

def prune_jobs(keep_days=KEEP_DAYS, keep_last=KEEP_LAST, dry=False):
    """Delete job folders older than keep_days, always keeping the newest keep_last.
    Returns (removed dirids, bytes freed). A job still in the queue is never touched."""
    try:
        dirs = sorted(x for x in os.listdir(JOBS_DIR) if os.path.isdir(os.path.join(JOBS_DIR, x)))
    except FileNotFoundError:
        return [], 0
    with STATE_LOCK:
        queued = list(STATE["pending"]) + ([STATE["current"]] if STATE["current"] else [])
    # a redo reads its script out of the job it redoes, so that folder has to survive too
    busy = {j["redo"] for j in queued if j.get("redo")} | {j.get("dirid") for j in queued}
    gone, freed = [], 0
    for d in dirs[:-keep_last] if keep_last else dirs:
        if d in busy or job_age_days(d) < keep_days:
            continue
        path = os.path.join(JOBS_DIR, d)
        size = sum(os.path.getsize(os.path.join(r, f)) for r, _, fs in os.walk(path) for f in fs
                   if os.path.exists(os.path.join(r, f)))
        if not dry:
            shutil.rmtree(path, ignore_errors=True)
        gone.append(d); freed += size
    if gone:
        log(f"{'would remove' if dry else 'removed'} {len(gone)} job folder(s) older than {keep_days}d, "
            f"{freed / 1e9:.2f} GB: {', '.join(gone)}")
    return gone, freed

IDEAS_FILE = os.path.join(HERE, ".bot_ideas.json")
# A different corner of the catalogue each day: the same query every morning would suggest the
# same five films every morning, and the "already used" list only grows when one is taken up.
IDEA_TOPICS = ["thriller full movie", "horror full movie", "crime drama full movie",
               "mystery full movie", "survival full movie", "war full movie",
               "sci-fi full movie", "noir full movie", "action full movie"]

def ideas_cfg():
    try:
        d = json.load(open(IDEAS_FILE))
    except Exception:
        d = {}
    d.setdefault("hour", 9)
    d.setdefault("subs", sorted(ADMINS))
    return d

def save_ideas_cfg(d):
    json.dump(d, open(IDEAS_FILE, "w"))
    os.chmod(IDEAS_FILE, 0o600)

def ideas_subscribed(chat):
    return chat in ideas_cfg()["subs"]

def ideas_loop():
    """Send the morning suggestions once a day, to whoever asked for them."""
    while True:
        time.sleep(60)
        try:
            c = ideas_cfg()
            now = time.localtime()
            today = time.strftime("%Y-%m-%d", now)
            if now.tm_hour != c["hour"] or c.get("last") == today or not c["subs"]:
                continue
            c["last"] = today
            save_ideas_cfg(c)
            topic = IDEA_TOPICS[time.localtime().tm_yday % len(IDEA_TOPICS)]
            for chat in list(c["subs"]):
                do_ideas(chat, topic)
        except Exception as e:
            log(f"daily ideas failed: {e}")

def prune_loop():
    while True:
        time.sleep(24 * 3600)
        try:
            prune_jobs()
        except Exception as e:
            log(f"job cleanup failed: {e}")

def latest_dirid(chat):
    """Newest finished job of this chat that has a video, or None."""
    ds = sorted(x for x in os.listdir(JOBS_DIR)
                if x.endswith(f"_{chat}") and DIRID_RE.match(x)
                and publish.video_file(os.path.join(JOBS_DIR, x)))
    return ds[-1] if ds else None

PUB_MSG = {}        # chat -> message id of the publish screen that still has live buttons

def pub_target(chat, dirid):
    """Publish buttons always act on the newest finished recap, whatever screen they were pressed on."""
    return latest_dirid(chat) or dirid

def retire_pub_screen(chat, keep=None):
    """Strip the buttons off the previous publish screen so only the current one is clickable."""
    mid = PUB_MSG.get(chat)
    if mid and mid != keep:
        api("editMessageReplyMarkup", chat_id=chat, message_id=mid)
    if keep:
        PUB_MSG[chat] = keep
    else:
        PUB_MSG.pop(chat, None)

def job_stamp(dirid):
    """'13/12 05:46' from a job id, so a screen says which recap it acts on."""
    try:
        return f"{dirid[6:8]}/{dirid[4:6]} {dirid[9:11]}:{dirid[11:13]}"
    except Exception:
        return dirid

BEST_CACHE = {}        # lang -> (when it was read, hours, measured, sampled, utc offset)

def best_slots(lang):
    """Local hours the region's winning film videos get posted in. Cached for the day."""
    hit = BEST_CACHE.get(lang)
    if hit and time.time() - hit[0] < 12 * 3600:
        return hit[1:]
    try:
        r = subprocess.run([PY, os.path.join(HERE, "trends.py"), "--lang", lang, "--best"],
                           capture_output=True, text=True, env=yt_env(sorted(ADMINS)[0] if ADMINS else 0),
                           timeout=120)
        j = json.loads(r.stdout.strip().splitlines()[-1])
        got = (j["hours"], j["measured"], j["sampled"], j["utc"])
    except Exception as e:
        # A wrong offset here would schedule the video hours off, so take it from the table
        log(f"best slots failed: {e}")
        import trends
        got = (trends.DEFAULT_HOURS, False, 0, (trends.MARKETS.get(lang) or trends.MARKETS["en"])["utc"])
    BEST_CACHE[lang] = (time.time(), *got)
    return got

def next_slot(hour, utc):
    """The next time it is `hour` o'clock for the audience, as (epoch, local datetime).

    Epoch, not RFC3339: callback data is split on colons and a timestamp is full of them.
    """
    import datetime
    tz = datetime.timezone(datetime.timedelta(hours=utc))
    now = datetime.datetime.now(tz)
    t = now.replace(hour=int(hour), minute=0, second=0, microsecond=0)
    if t <= now + datetime.timedelta(minutes=20):      # YouTube wants it comfortably ahead
        t += datetime.timedelta(days=1)
    return int(t.timestamp()), t

def iso_utc(epoch):
    import datetime
    return datetime.datetime.fromtimestamp(int(epoch), datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

def sched_screen(chat, dirid):
    lang = publish._read(job_dir(dirid), "lang.txt").strip() or "my"
    hours, measured, n, utc = best_slots(lang)
    head = (f"⏰ ဘယ်အချိန် တင်မလဲ — {dict(OUT_LANGS).get(lang, lang)} ပရိသတ် အချိန် (UTC{utc:+g})\n\n"
            + (f"📊 {n} ခုကို တိုင်းထားတာ: ဒီနိုင်ငံရဲ့ ရုပ်ရှင် chart ပေါ် ရောက်တဲ့ video တွေက "
               f"ဒီနာရီတွေမှာ အများဆုံး တင်ကြတယ်။\n" if measured else
               "⚠️ ဒီနိုင်ငံအတွက် YouTube chart မရှိလို့ ညနေပိုင်း ပုံမှန်အချိန်ကိုပဲ အကြံပြုထားပါတယ်။\n")
            + "\n(YouTube က ပရိသတ် online ရှိတဲ့ အချိန်ကို API ကနေ မပေးပါ — ဒါက တင်တဲ့အချိန် တိုင်းတာပါ။)")
    rows = []
    for h in hours[:4]:
        _, t = next_slot(h, utc)
        rows.append([(f"🕐 {h:02d}:00 — {t.strftime('%a %d %b')} ({dict(OUT_LANGS).get(lang, lang)} အချိန်)",
                      f"pubat:{dirid}:{h}")])
    rows.append([("↩️ ချက်ချင်း တင်မယ်", f"pub:{dirid}")])
    return head, kb(*rows)

def pub_screen(chat, dirid):
    s, d = get_s(chat), job_dir(dirid)
    info = publish._json(os.path.join(d, "publish.json")) or {}
    done = publish._json(os.path.join(d, "published.json")) or {}
    def state(p):
        c = publish.configured(p)
        txt = {"ready": "✅ ချိတ်ပြီး", "login": "🔑 login လိုနေ", "setup": "⚠️ မချိတ်ရသေး"}[c]
        if p == "youtube" and c == "ready":
            # Testing-mode tokens die at seven days; say so on the sixth rather than on failure
            age = publish.token_age_days()
            if age is not None and age > 6:
                txt += f" ⚠️ {age:.0f} ရက်ရှိပြီ — သက်တမ်းကုန်ခါနီး၊ /ytlogin ပြန်နှိပ်ပါ"
        return txt
    old = latest_dirid(chat) not in (None, dirid)
    jlang = publish._read(d, "lang.txt").strip() or "my"
    lines = [f"📤 တင်မယ့် video: {info.get('title', '')}",
             f"🌐 {dict(OUT_LANGS).get(jlang, jlang)}"
             + ("" if jlang == s.get("lang") else f"  ⚠️ ဆက်တင်က {dict(OUT_LANGS).get(s.get('lang'), '')}"),
             f"🕒 job {job_stamp(dirid)}" + ("  ⚠️ ဒါက အဟောင်း — အသစ်က " + job_stamp(latest_dirid(chat)) if old else "  (နောက်ဆုံး)"),
             "",
             "📝 Description:", info.get("description", "(မရှိသေး)")[:2600], "",
             f"▶️ YouTube: {state('youtube')}" + (" · တင်ပြီး " + done["youtube"][-1]["url"] if done.get("youtube") else ""),
             f"🎵 TikTok: {state('tiktok')}" + (" · တင်ပြီး " + done["tiktok"][-1]["url"] if done.get("tiktok") else ""),
             "", risk_text(d), "", "တင်မယ့် platform ရဲ့ ခလုတ်ကို နှိပ်ပါ။"]
    def up(icon, name, plat):
        warn = "" if publish.configured(plat) == "ready" else " ⚠️"
        return (f"{icon} {name} တင်{warn}", f"pub1:{dirid}:{plat}")
    privs = [(("✓ " if s["pub_priv"] == k else "") + lab, f"pubp:{dirid}:{k}") for k, lab in PRIVS]
    setup = [(f"⚙️ {n} ချိတ်ဆက်ပုံ", f"pubsetup:{p}") for n, p in (("YouTube", "youtube"), ("TikTok", "tiktok"))
             if publish.configured(p) != "ready"]
    rows = [privs,
            [("✏️ Description ပြင်", f"pubd:{dirid}"), ("🆕 Description အသစ်", f"pubn:{dirid}")],
            [up("▶️", "YouTube", "youtube")], [up("🎵", "TikTok", "tiktok")],
            [("🚀 နှစ်ခုလုံး တင်", f"pubgo:{dirid}")]]
    sched = (s.get("pub_at") or {})
    if sched.get("dirid") == dirid:
        lines.insert(2, f"⏰ ချိန်းထားတာ: {sched['iso']} (UTC) — YouTube ကို တင်လိုက်ရင် သက်ရောက်မယ်")
        rows.append([("⏰ အချိန် ပြောင်း", f"pubsched:{dirid}"), ("✖️ ချိန်းတာ ဖျက်", f"pubnoat:{dirid}")])
        rows.append([("📤 ကိုယ်တိုင် တင်မယ်", f"selfpub:{dirid}")])
    else:
        rows.append([("⏰ အချိန်ချိန်း တင်", f"pubsched:{dirid}"),
                 ("📤 ကိုယ်တိုင် တင်မယ်", f"selfpub:{dirid}")])
    rows.append([("✂️ Short ဖြတ်", f"short:{dirid}")])
    if done.get("youtube"):
        rows.append([("🔍 Copyright စစ် (YouTube)", f"pubchk:{dirid}"), ("🌐 Public ပြောင်း", f"pubpub:{dirid}")])
    if setup:
        rows.insert(1, setup)
    return "\n".join(lines), kb(*rows)

def do_short(chat, dirid):
    """A vertical cut of the hook. Shorts are what bring subscribers; the long one holds them."""
    d = job_dir(dirid)
    if not d:
        send(chat, "ℹ️ ဒီ job မရှိတော့ပါ")
        return
    mid = send(chat, "✂️ Short ဖြတ်နေပါတယ်… (၁ မိနစ်ခန့်)")
    r = subprocess.run([PY, os.path.join(HERE, "shorts.py"), d, "--secs", "50"],
                       capture_output=True, text=True, timeout=900)
    out = next((l[6:] for l in r.stdout.splitlines() if l.startswith("SHORT ")), "")
    if r.returncode != 0 or not out or not os.path.exists(out):
        edit(chat, mid, "❌ Short မရပါ: " + (r.stderr or r.stdout)[-300:])
        return
    api("deleteMessage", chat_id=chat, message_id=mid)
    title = publish._read(d, "title.txt").splitlines()[0] if publish._read(d, "title.txt") else ""
    send_file("sendVideo", "video", chat, out,
              f"✂️ Short — {title[:120]}\n\n"
              "YouTube app → ➕ → Upload → ခေါင်းစဉ်မှာ #Shorts ထည့်ပါ\n"
              "စာသားထဲ full recap ရဲ့ link ထည့်ထားရင် ကြည့်သူ ကူးလာပါမယ်")

def forget_me(chat):
    """Delete everything this bot holds about one person. The privacy policy promises it."""
    gone = []
    tok = os.path.join(HERE, f".youtube_token.{chat}.json")
    if os.path.exists(tok):
        os.remove(tok)
        gone.append("YouTube ချိတ်ဆက်မှု")
    jobs = [d for d in os.listdir(JOBS_DIR) if d.endswith(f"_{chat}") and DIRID_RE.match(d)]
    for d in jobs:
        shutil.rmtree(os.path.join(JOBS_DIR, d), ignore_errors=True)
    if jobs:
        gone.append(f"recap {len(jobs)} ခု")
    if SETTINGS.pop(str(chat), None):
        save_settings()
        gone.append("ဆက်တင်")
    g = guests()
    if g.pop(chat, None):
        save_guests(g)
        push_commands()
        gone.append("သုံးခွင့်")
    return gone

def do_selfpub(chat, dirid):
    """Hand over everything needed to upload by hand, with no Google sign-in anywhere.

    Some people will not put their YouTube password into a consent screen they have never seen,
    and they are not wrong to hesitate. They already trust the YouTube app on their phone, so give
    them the file and the text and let them use it.
    """
    d = job_dir(dirid)
    if not d:
        send(chat, "ℹ️ ဒီ job မရှိတော့ပါ")
        return
    info = publish._json(os.path.join(d, "publish.json")) or publish.describe(d)
    vid = os.path.join(d, "recap_hd.mp4")
    vid = vid if os.path.exists(vid) else publish.video_file(d)
    send(chat, "📤 <b>ကိုယ်တိုင် တင်နည်း</b> — Google ကို ဘာမှ ချိတ်စရာ မလိုပါ\n\n"
               "၁။ အောက်က video နဲ့ thumbnail ကို ဖုန်းထဲ သိမ်းပါ\n"
               "၂။ YouTube app → ➕ → <b>Upload a video</b>\n"
               "၃။ ခေါင်းစဉ်/စာသားကို အောက်ကဟာ နှိပ်ပြီး ကူးထည့်ပါ\n"
               "၄။ Thumbnail ကို ရွေးပြီး တင်လိုက်ပါ", parse_mode="HTML")
    if vid and os.path.exists(vid):
        # as a document, so Telegram does not re-encode it on the way out
        send_file("sendDocument", "document", chat, vid, "🎬 video (မူရင်း အရည်အသွေး)")
    th = publish.thumb_file(d)
    if th:
        send_file("sendDocument", "document", chat, th, "🖼 thumbnail (YouTube မှာ ရွေးထည့်ရန်)")
    send(chat, "📌 <b>ခေါင်းစဉ်</b> — နှိပ်ရင် copy ဖြစ်မယ်\n\n"
               f"<code>{html.escape(info.get('title', ''))}</code>", parse_mode="HTML")
    desc = info.get("description", "")
    for i in range(0, len(desc), 3500):
        send(chat, ("📝 <b>စာသား</b> — နှိပ်ရင် copy ဖြစ်မယ်\n\n" if i == 0 else "")
             + f"<code>{html.escape(desc[i:i + 3500])}</code>", parse_mode="HTML")

def do_publish(chat, dirid, picked):
    d, s = job_dir(dirid), get_s(chat)
    plats = [p for p in picked if publish.configured(p) == "ready"]
    for p in picked:
        if p not in plats:
            send(chat, f"⚠️ {publish.PLATFORMS[p]} ကို မချိတ်ရသေးပါ။\n\n" + SETUP_TEXT[p].format(here=HERE))
    if not d or not picked:
        send(chat, "ℹ️ တင်မယ့် platform မရွေးရသေးပါ")
        return
    if not plats:
        return
    if not PUB_BUSY.acquire(blocking=False):
        send(chat, "⏳ တင်နေတဲ့ video တစ်ခု ရှိနေဆဲ — ပြီးမှ ထပ်နှိပ်ပါ")
        return
    try:
        for plat in plats:
            name = publish.PLATFORMS[plat]
            mid = send(chat, f"📤 {name} ကို တင်နေသည်… 0%")
            sched = s.get("pub_at") or {}
            at = sched.get("iso", "") if plat == "youtube" and sched.get("dirid") == dirid else ""
            if at:
                s.pop("pub_at", None)
                save_settings()
            p = subprocess.Popen([PY, "-u", os.path.join(HERE, "publish.py"), "upload", plat, d,
                                  "--privacy", s["pub_priv"]] + (["--publish-at", at] if at else []),
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                 env=yt_env(chat))
            err, last, notes, url, priv = [], -10, [], "", ""
            threading.Thread(target=lambda: err.extend(p.stderr), daemon=True).start()
            for line in p.stdout:
                line = line.strip()
                if line.startswith("PROGRESS "):
                    v = int(line.split()[1])
                    if v - last >= 10:
                        last = v
                        edit(chat, mid, f"📤 {name} ကို တင်နေသည်… {v}%")
                elif line.startswith("URL "):
                    url = line[4:]
                elif line.startswith("PRIVACY "):
                    priv = line[8:]
                elif line.startswith("NOTE "):
                    notes.append(line[5:])
            p.wait()
            if p.returncode == 0 and url:
                edit(chat, mid, f"✅ {name} တင်ပြီးပါပြီ ({priv})\n{url}" + ("".join(f"\n⚠️ {n}" for n in notes)) +
                     ("\n\n⏳ YouTube က copyright စစ်တာ မိနစ်အနည်းငယ်ကြာတယ် — ခဏနေရင် /publish မှာ '🔍 Copyright စစ်' နှိပ်ပါ။ Studio ထဲမှာလည်း ကြည့်ပါ။" if plat == "youtube" else ""))
            else:
                msg = next((l for l in reversed(err) if l.strip()), "unknown error").strip()
                gone = "EXPIRED" in msg
                edit(chat, mid, f"❌ {name} တင်မရပါ\n{msg.replace('ERROR: EXPIRED ', '').replace('ERROR: ', '')[:500]}",
                     kb([("🔑 YouTube ပြန်ချိတ်", "ytlogin")] if gone
                        else [("🔁 ပြန်စမ်း", f"pubgo:{dirid}")]))
    finally:
        PUB_BUSY.release()

def on_callback(cq):
    msg = cq.get("message") or {}
    chat = msg.get("chat", {}).get("id")
    mid = msg.get("message_id")
    threading.Thread(target=api, args=("answerCallbackQuery",),
                     kwargs={"callback_query_id": cq["id"]}, daemon=True).start()
    who = msg.get("from") or {}
    name = " ".join(x for x in (who.get("first_name"), who.get("last_name")) if x) \
        or who.get("username") or str(chat)
    g = guests()
    if chat in g and g[chat].get("name") != name:   # the list showed bare ids until they wrote
        g[chat]["name"] = name
        save_guests(g)
    if not may_use(chat):
        return
    parts = (cq.get("data") or "").split(":")
    act = parts[0]
    if act.startswith("pub") and not can_publish(chat):
        send(chat, "⛔ YouTube/TikTok တင်ခွင့် မရှိပါ — channel ပိုင်ရှင်ကို တောင်းပါ")
        return
    s = get_s(chat)
    if act == "set" and len(parts) == 3:
        key, val = parts[1], parts[2]
        if key == "audio":
            s["audio"] = not s["audio"]
        elif key == "lang" and val in dict(OUT_LANGS):
            s["lang"] = val
        elif key == "voice" and val in dict(VOICES):
            s["voice"] = val
        elif key == "style" and val in dict(STYLES):
            s["style"] = val
        elif key == "music" and val in ("auto", "none"):
            s["music"] = val
        elif key == "bg" and val in ("auto", "none"):
            s["bg"] = val
        elif key == "quality" and val in dict(QUALITIES):
            s["quality"] = val
        save_settings()
        text, markup = menu_screen(chat)
        edit(chat, mid, text, markup)
    elif act == "menu":
        text, markup = menu_screen(chat)
        edit(chat, mid, text, markup)
    elif act == "queue":
        text, markup = queue_screen()
        edit(chat, mid, text, markup)
    elif act == "quota":
        text, markup = quota_screen()
        edit(chat, mid, text, markup)
    elif act == "ytlogin":
        if not can_publish(chat):
            return
        if publish.have_device_flow():
            threading.Thread(target=do_ytdevice, args=(chat,), daemon=True).start()
        else:
            send(chat, "/ytlogin ကို ပြန်ရိုက်ပေးပါ")
        return
    elif act == "idsub":
        c = ideas_cfg()
        if chat in c["subs"]:
            c["subs"].remove(chat)
            txt = "🔕 နေ့စဉ် ပို့တာ ပိတ်လိုက်ပါပြီ"
        else:
            c["subs"] = sorted(set(c["subs"]) | {chat})
            txt = f"🔔 နေ့စဉ် {c['hour']}:00 မှာ ရုပ်ရှင် အကြံပြုချက် ပို့ပေးပါမယ်"
        save_ideas_cfg(c)
        edit(chat, mid, txt, kb([("🔕 ပိတ်" if chat in c["subs"] else "🔔 ဖွင့်", "idsub")]))
        return
    elif act in ("iprev", "iuse") and len(parts) == 2 and parts[1].isdigit():
        rows = IDEAS.get(chat) or []
        i = int(parts[1])
        if i >= len(rows):
            send(chat, "ℹ️ ဒီစာရင်းက အဟောင်းဖြစ်သွားပါပြီ — /ideas ပြန်ရိုက်ပါ")
            return
        c = rows[i]
        if act == "iprev":
            threading.Thread(target=do_preview, args=(chat, c), daemon=True).start()
        else:
            subprocess.run([PY, os.path.join(HERE, "scout.py"), "--seen", c["url"]], capture_output=True)
            ask_lang(chat, c["url"])
        return
    elif act == "ytcancel":
        stop_ytpoll(chat)
        edit(chat, mid, "✖️ YouTube ချိတ်တာ ရပ်လိုက်ပါပြီ", kb([("🔁 ပြန်စမ်း", "ytlogin")]))
        return
    elif act == "bank":
        edit(chat, mid, bank_screen(), bank_kb())
    elif act == "bankadd":
        PENDING_BANK.add(chat)
        send(chat, "📚 Channel တစ်ခု ထည့်မယ် — ဒီပုံစံအတိုင်း ပို့ပါ:\n\n"
                   "km | Romdoul Movies | https://youtu.be/xxxx https://youtu.be/yyyy\n\n"
                   "ဘာသာစကား: " + " / ".join(c for c, _ in OUT_LANGS)
                   + "\nlink တစ်ခုထက်ပိုရင် space ခြားပါ။ channel ရဲ့ ကိုယ်ပိုင် caption ကနေ ယူပါမယ်။")
    elif act == "cancel" and len(parts) == 2:
        note = cancel_job(parts[1])
        if find_job(parts[1])[0] is None and msg.get("text", "").startswith("📊"):
            text, markup = queue_screen()
            edit(chat, mid, text, markup)
        else:
            send(chat, note)
    elif act == "retry" and len(parts) == 2:
        j = RETRY.pop(parts[1], None)
        if j:
            edit(chat, mid, "🔁 ပြန်လုပ်ဖို့ queue ထဲ ထည့်ပြီး")
            add_job(j["chat"], j["url"], j.get("opts", s), j.get("redo"))
        else:
            send(chat, "ℹ️ ပြန်စမ်းလို့ မရတော့ပါ — link ကို ပြန်ပို့ပေးပါ")
    elif act == "redo" and len(parts) == 2:
        d = job_dir(parts[1])
        if not d or not os.path.exists(os.path.join(d, "recap_marked.txt")):
            send(chat, "⚠️ ဒီ job ရဲ့ script မတွေ့ပါ")
            return
        rows = [[(f"{v} {g}", f"redo2:{parts[1]}:{v}") for v, g in VOICES]]
        send(chat, f"🔁 ဇာတ်ညွှန်းအတူတူနဲ့ အသံပြောင်းပြီး ပြန်ထုတ်မယ်။\nပြောပုံ: {s['style']} — ဘယ်အသံနဲ့လဲ?",
             kb(*rows, [("🎭 ပြောပုံ " + ("B ကို ပြောင်း" if s["style"] == "A" else "A ကို ပြောင်း"),
                         f"redostyle:{parts[1]}")]))
    elif act == "redostyle" and len(parts) == 2:
        s["style"] = "B" if s["style"] == "A" else "A"
        save_settings()
        rows = [[(f"{v} {g}", f"redo2:{parts[1]}:{v}") for v, g in VOICES]]
        edit(chat, mid, f"🔁 ဇာတ်ညွှန်းအတူတူနဲ့ အသံပြောင်းပြီး ပြန်ထုတ်မယ်။\nပြောပုံ: {s['style']} — ဘယ်အသံနဲ့လဲ?",
             kb(*rows, [("🎭 ပြောပုံ " + ("B ကို ပြောင်း" if s["style"] == "A" else "A ကို ပြောင်း"),
                         f"redostyle:{parts[1]}")]))
    elif act == "lang" and len(parts) == 3 and parts[2] in dict(OUT_LANGS):
        tok = parts[1]
        if tok not in PENDING_LANG:
            edit(chat, mid, "⚠️ ဒီ link က ဟောင်းသွားပါပြီ — ပြန်ပို့ပါ")
            return
        PENDING_LANG[tok]["opts"]["lang"] = parts[2]
        t, k = setup_screen(tok)
        edit(chat, mid, t, k)
    elif act == "jset" and len(parts) == 4 and parts[1] in PENDING_LANG:
        tok, key, val = parts[1], parts[2], parts[3]
        o = PENDING_LANG[tok]["opts"]
        if key == "audio":
            o["audio"] = not o["audio"]
        elif key == "lang" and val in dict(OUT_LANGS):
            o["lang"] = val
        elif key == "voice" and val in dict(VOICES):
            o["voice"] = val
        elif key == "style" and val in dict(STYLES):
            o["style"] = val
        elif key == "music" and val in ("auto", "none"):
            o["music"] = val
        elif key == "bg" and val in ("auto", "none"):
            o["bg"] = val
        elif key == "quality" and val in dict(QUALITIES):
            o["quality"] = val
        t, k = setup_screen(tok)
        edit(chat, mid, t, k)
    elif act == "jgo" and len(parts) == 2 and parts[1] in PENDING_LANG:
        p = PENDING_LANG.pop(parts[1])
        s.update({k: p["opts"][k] for k in ("lang", "voice", "style", "music", "bg", "quality", "audio")})
        save_settings()                      # these become the defaults for the next link
        api("deleteMessage", chat_id=chat, message_id=mid)   # the progress message says all this
        add_job(chat, p["url"], p["opts"])
    elif act == "jno" and len(parts) == 2:
        PENDING_LANG.pop(parts[1], None)
        edit(chat, mid, "❌ မလုပ်တော့ပါ")
    elif act == "redo2" and len(parts) == 3 and parts[2] in dict(VOICES):
        d = job_dir(parts[1])
        src = os.path.join(d, "source.txt") if d else ""
        if not d or not os.path.exists(src):
            send(chat, "⚠️ မူရင်း link မသိရလို့ (ဒီ job က source.txt မရှိ) — link ကို ပြန်ပို့ပြီး /menu မှာ အသံရွေးပါ")
            return
        opts = dict(s)
        opts["voice"] = parts[2]
        edit(chat, mid, f"🔁 {parts[2]} နဲ့ ပြန်ထုတ်မယ်…")
        add_job(chat, open(src).read().strip(), opts, redo=parts[1], note=" · ဇာတ်ညွှန်းအဟောင်းသုံး")
    elif act == "thumb" and len(parts) == 2:
        threading.Thread(target=do_thumb, args=(chat, parts[1]), daemon=True).start()
    elif act == "aithumb" and len(parts) == 2:
        threading.Thread(target=do_aithumb_options, args=(chat, parts[1]), daemon=True).start()
    elif act in ("aithumbn", "aithumbt") and len(parts) == 2:
        threading.Thread(target=do_aithumb_options, args=(chat, parts[1], True), daemon=True).start()
    elif act == "aithumbp" and len(parts) == 3 and parts[2].isdigit():
        d = job_dir(parts[1])
        o = read_options(d) if d else []
        if int(parts[2]) < len(o):
            threading.Thread(target=do_aithumb, args=(chat, parts[1], o[int(parts[2])]), daemon=True).start()
        else:
            send(chat, "⚠️ ဒီရွေးချယ်စရာ မတွေ့တော့ပါ")
    elif act == "aithumbc" and len(parts) == 2 and job_dir(parts[1]):
        PENDING_TITLE[chat] = parts[1]
        send(chat, "✏️ Title ကို ရိုက်ပို့ပါ — လိုင်း ၂-၃ ကြောင်းကို | နဲ့ ခြားပါ (နောက်ဆုံးလိုင်းက ရွှေရောင်)\nဥပမာ: ရာဇသံချပြီ | သင်ပေးမလား သေမလား\n(မလုပ်တော့ရင် /cancel)")
    elif act == "fixs" and len(parts) == 2 and job_dir(parts[1]) and os.path.exists(os.path.join(job_dir(parts[1]), "recap.txt")):
        PENDING_SCRIPT[chat] = parts[1]
        send_file("sendDocument", "document", chat, os.path.join(job_dir(parts[1]), "recap.txt"), "📝 လက်ရှိ ဇာတ်ညွှန်း")
        send(chat, "✏️ ဒီဖိုင်ကို ကိုယ်ပြင်ချင်သလို ပြင်ပြီး .txt ဖိုင်အဖြစ် (သို့) စာအဖြစ် ပြန်ပို့ပါ။\n"
                   "• စာကြောင်း အရေအတွက် မပြောင်းရင် video အသံပါ ပြန်ထုတ်လို့ရမယ်\n• ပြင်တဲ့ စကားပြောပုံကို နောက်ဇာတ်ညွှန်းတွေအတွက် သင်ယူမယ်\n(မလုပ်တော့ရင် /cancel)")
    elif act == "pub" and len(parts) == 2 and job_dir(parts[1]):
        def _open():
            dirid = pub_target(chat, parts[1])
            if not os.path.exists(os.path.join(job_dir(dirid), "publish.json")):
                m = send(chat, "📝 Description ရေးနေသည်…")
                do_describe(chat, dirid, announce=False)
                edit(chat, m, "📝 Description ရပါပြီ")
            t, k = pub_screen(chat, dirid)
            retire_pub_screen(chat, keep=send(chat, t, k))
        threading.Thread(target=_open, daemon=True).start()
    elif act == "short" and len(parts) == 2 and job_dir(parts[1]):
        threading.Thread(target=do_short, args=(chat, parts[1]), daemon=True).start()
    elif act == "forgetme":
        gone = forget_me(chat)
        edit(chat, mid, "🗑 ဖျက်ပြီးပါပြီ — " + ("၊ ".join(gone) if gone else "ဖျက်စရာ မရှိပါ")
             + "\n\nGoogle ဘက်ကလည်း ဖြုတ်ချင်ရင် myaccount.google.com/permissions")
    elif act == "selfpub" and len(parts) == 2 and job_dir(parts[1]):
        threading.Thread(target=do_selfpub, args=(chat, parts[1]), daemon=True).start()
    elif act == "pubsched" and len(parts) == 2 and job_dir(parts[1]):
        t, k = sched_screen(chat, parts[1])
        edit(chat, mid, t, k)
    elif act == "pubat" and len(parts) == 3 and job_dir(parts[1]) and parts[2].isdigit():
        dirid, hour = parts[1], int(parts[2]) % 24
        lang = publish._read(job_dir(dirid), "lang.txt").strip() or "my"
        ep, local = next_slot(hour, best_slots(lang)[3])       # the NEXT one, worked out now
        # a schedule belongs to the job it was picked for, or publishing another job later
        # would quietly inherit it
        s["pub_at"] = {"dirid": dirid, "iso": iso_utc(ep)}
        save_settings()
        first = not (publish._json(os.path.join(job_dir(dirid), "published.json")) or {}).get("youtube")
        edit(chat, mid, f"⏰ {local.strftime('%a %d %b %H:%M')} (ပရိသတ်အချိန်) မှာ public ဖြစ်အောင် "
                        f"ချိန်းထားပါပြီ။\nအခု YouTube ကို တင်လိုက်ပါ — အချိန်ရောက်မှ အလိုလို ပေါ်လာပါမယ်။"
                        + ("\n\n⚠️ ဒီ video ကို ပထမဆုံး တင်တာမို့ public ဖြစ်မယ့်အချိန် မတိုင်ခင် "
                           "🔍 Copyright စစ် နှိပ်ပြီး စစ်ပါ။" if first else ""),
             kb([("▶️ YouTube ကို တင်", f"pub1:{dirid}:youtube")],
                [("✖️ ချိန်းတာ ဖျက်", f"pubnoat:{dirid}")]))
    elif act == "pubnoat" and len(parts) == 2 and job_dir(parts[1]):
        s.pop("pub_at", None)
        save_settings()
        t, k = pub_screen(chat, parts[1])
        edit(chat, mid, t, k)
    elif act == "pubp" and len(parts) == 3 and job_dir(parts[1]) and parts[2] in dict(PRIVS):
        s["pub_priv"] = parts[2]
        save_settings()
        def _redraw():
            t, k = pub_screen(chat, pub_target(chat, parts[1]))
            edit(chat, mid, t, k)
        threading.Thread(target=_redraw, daemon=True).start()
    elif act == "pubsetup" and len(parts) == 2 and parts[1] in publish.PLATFORMS:
        send(chat, SETUP_TEXT[parts[1]].format(here=HERE))
    elif act == "pubd" and len(parts) == 2 and job_dir(parts[1]):
        PENDING_DESC[chat] = pub_target(chat, parts[1])
        info = publish._json(os.path.join(job_dir(PENDING_DESC[chat]), "publish.json")) or {}
        send(chat, "✏️ Description အသစ်ကို စာအဖြစ် ရိုက်ပို့ပါ (လက်ရှိကို copy ကူးပြင်လို့ရတယ်):\n\n" + info.get("description", "") +
             "\n\n(မလုပ်တော့ရင် /cancel)")
    elif act == "pubn" and len(parts) == 2 and job_dir(parts[1]):
        def _regen():
            dirid = pub_target(chat, parts[1])
            m = send(chat, "🆕 Description အသစ် ရေးနေသည်…")
            do_describe(chat, dirid, force=True, announce=False)
            edit(chat, m, "🆕 Description အသစ် ရပါပြီ")
            t, k = pub_screen(chat, dirid)
            retire_pub_screen(chat, keep=send(chat, t, k))
        threading.Thread(target=_regen, daemon=True).start()
    elif act == "pubpub" and len(parts) == 2 and job_dir(parts[1]):
        send(chat, "🌐 Public ပြောင်းမှာ သေချာလား?\nYouTube Studio > Content > video > Restrictions မှာ copyright claim မရှိတာ ကိုယ်တိုင် အရင်စစ်ပြီးပြီလား။ "
                   "Public ဖြစ်ရင် လူတိုင်း မြင်ရမယ်၊ claim ကျရင် video တစ်ခုလုံး ပိတ်ခံရနိုင်တယ်။",
             kb([("✅ ပြန်စစ်ပြီးပြီ၊ Public ပြောင်း", f"pubpubgo:{parts[1]}"), ("❌ မပြောင်းသေးဘူး", "cancelmsg")]))
    elif act == "pubpubgo" and len(parts) == 2 and job_dir(parts[1]):
        threading.Thread(target=do_make_public, args=(chat, parts[1]), daemon=True).start()
    elif act == "pubchk" and len(parts) == 2 and job_dir(parts[1]):
        threading.Thread(target=do_copyright_check, args=(chat, parts[1]), daemon=True).start()
    elif act == "pub1" and len(parts) == 3 and job_dir(parts[1]) and parts[2] in publish.PLATFORMS:
        tgt = pub_target(chat, parts[1])
        if tgt != parts[1]:
            send(chat, f"ℹ️ ခလုတ်အဟောင်းကို နှိပ်မိလို့ နောက်ဆုံး recap ({job_stamp(tgt)}) ကို တင်ပါမယ်")
        threading.Thread(target=do_publish, args=(chat, tgt, [parts[2]]), daemon=True).start()
    elif act == "pubgo" and len(parts) == 2 and job_dir(parts[1]):
        tgt = pub_target(chat, parts[1])
        if tgt != parts[1]:
            send(chat, f"ℹ️ ခလုတ်အဟောင်းကို နှိပ်မိလို့ နောက်ဆုံး recap ({job_stamp(tgt)}) ကို တင်ပါမယ်")
        threading.Thread(target=do_publish, args=(chat, tgt, ["youtube", "tiktok"]), daemon=True).start()
    elif act in ("allow", "deny") and len(parts) == 2 and parts[1].lstrip("-").isdigit():
        if chat not in ADMINS:
            return
        who, g = int(parts[1]), guests()
        if act == "allow":
            g[who] = {"name": PENDING_NAME.get(who, str(who)), "role": "member"}
            save_guests(g)
            push_commands()
            edit(chat, mid, f"✅ {g[who]['name']} ({who}) ကို သုံးခွင့် ပေးလိုက်ပြီ (member)")
            send(who, "✅ bot ကို သုံးခွင့် ရပါပြီ။ YouTube (သို့) RedNote link ပို့လိုက်ပါ။\n\n" + HELP)
        else:
            g.pop(who, None)
            save_guests(g)
            push_commands()
            edit(chat, mid, f"🚫 {who} ကို ပိတ်လိုက်ပြီ")
        t, k = users_screen()
        edit(chat, mid, t, k)
    elif act == "users":
        if chat in ADMINS:
            t, k = users_screen()
            edit(chat, mid, t, k)
    elif act == "cancelmsg":
        edit(chat, mid, "❌ မလုပ်တော့ပါ")
    elif act == "hd" and len(parts) == 2:
        threading.Thread(target=do_hd, args=(chat, parts[1]), daemon=True).start()

# ---------- message handling ----------
def handle(msg):
    if not msg:
        return
    chat = msg["chat"]["id"]
    text = (msg.get("text") or msg.get("caption") or "").strip()
    if not may_use(chat):
        who = msg.get("from") or {}
        name = " ".join(x for x in (who.get("first_name"), who.get("last_name")) if x) \
            or who.get("username") or str(chat)
        log(f"blocked chat {chat} ({name}): {text[:60]!r}")
        send(chat, f"⛔ ဒီ bot ကို သုံးခွင့်မရှိပါ။ (chat id: {chat})")
        PENDING_NAME[chat] = name
        for a_id in sorted(ADMINS):      # tell the owner, with a button to let them in
            send(a_id, f"🔔 bot ကို သုံးဖို့ တောင်းဆိုမှု\n\n👤 {name}"
                       + (f"\n🔗 @{who['username']}" if who.get("username") else "")
                       + f"\n🆔 {chat}",
                 kb([("✅ ခွင့်ပြု", f"allow:{chat}"), ("❌ လျစ်လျူရှု", "cancelmsg")]))
        return
    cmd = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""
    s = get_s(chat)
    doc = msg.get("document")
    if cmd:                                   # a command means they moved on; stop waiting for a paste
        PENDING_YTCODE.discard(chat)
        PENDING_BANK.discard(chat)
    elif chat in PENDING_YTCODE and text and ("code=" in text or text.strip().startswith("4/")):
        PENDING_YTCODE.discard(chat)
        threading.Thread(target=do_ytcode, args=(chat, text.strip()), daemon=True).start()
        return
    elif chat in PENDING_BANK and text and "|" in text:
        PENDING_BANK.discard(chat)
        threading.Thread(target=do_bankadd, args=(chat, text.strip()), daemon=True).start()
        return
    if chat in PENDING_SCRIPT and not cmd and (doc or (text and not URL_RE.search(text))):
        dirid = PENDING_SCRIPT.pop(chat)
        new = text
        if doc:
            fi = api("getFile", file_id=doc["file_id"]).get("result", {})
            try:
                if LOCAL and os.path.exists(fi.get("file_path", "")):
                    new = open(fi["file_path"], encoding="utf-8").read()
                else:
                    new = urllib.request.urlopen(f"{API_BASE}/file/bot{TOKEN}/{fi['file_path']}", timeout=60).read().decode("utf-8")
            except Exception as e:
                send(chat, f"⚠️ ဖိုင်ဖတ်မရပါ: {e}")
                return
        threading.Thread(target=do_fixscript, args=(chat, dirid, new), daemon=True).start()
        return
    if chat in PENDING_DESC and not cmd and text:
        dirid = PENDING_DESC.pop(chat)
        d = job_dir(dirid)
        info = publish._json(os.path.join(d, "publish.json")) or {} if d else {}
        if d:
            info["description"] = text
            json.dump(info, open(os.path.join(d, "publish.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)
            t, k = pub_screen(chat, dirid)
            send(chat, "✅ Description ပြောင်းပြီး\n\n" + t, k)
        return
    if cmd in ("/start", "/help"):
        send(chat, HELP, kb([("⚙️ ဆက်တင်", "menu"), ("📊 Queue", "queue"), ("🔑 Quota", "quota")]))
    elif cmd in ("/menu", "/settings"):
        t, m = menu_screen(chat)
        send(chat, t, m)
    elif cmd == "/aithumb":
        ds = sorted(x for x in os.listdir(JOBS_DIR) if x.endswith(f"_{chat}") and DIRID_RE.match(x)
                    and (os.path.exists(os.path.join(JOBS_DIR, x, "recap_hd.mp4"))
                         or os.path.exists(os.path.join(JOBS_DIR, x, "recap.mp4"))))
        if ds:
            threading.Thread(target=do_aithumb_options, args=(chat, ds[-1]), daemon=True).start()
        else:
            send(chat, "ℹ️ AI Thumbnail လုပ်ဖို့ ပြီးသွားတဲ့ job မရှိသေးပါ")
    elif cmd == "/publish" and not can_publish(chat):
        send(chat, "⛔ YouTube/TikTok တင်ခွင့် မရှိပါ — channel ပိုင်ရှင်ကို တောင်းပါ")
    elif cmd == "/publish":
        ds = sorted(x for x in os.listdir(JOBS_DIR) if x.endswith(f"_{chat}") and DIRID_RE.match(x) and publish.video_file(os.path.join(JOBS_DIR, x)))
        if ds:
            def _pub():
                do_describe(chat, ds[-1], announce=False)
                retire_pub_screen(chat, keep=send(chat, *pub_screen(chat, ds[-1])))
            threading.Thread(target=_pub, daemon=True).start()
        else:
            send(chat, "ℹ️ တင်ဖို့ ပြီးသွားတဲ့ job မရှိသေးပါ")
    elif cmd == "/queue":
        t, m = queue_screen()
        send(chat, t, m)
    elif cmd == "/quota":
        t, m = quota_screen()
        send(chat, t, m)
    elif cmd == "/cancel":
        cur = STATE["current"]
        if PENDING_TITLE.pop(chat, None):
            send(chat, "✏️ Title ရိုက်တာ ပယ်ဖျက်ပြီး")
            return
        if PENDING_SCRIPT.pop(chat, None):
            send(chat, "✏️ ဇာတ်ညွှန်းပြင်တာ ပယ်ဖျက်ပြီး")
            return
        if PENDING_DESC.pop(chat, None):
            send(chat, "✏️ Description ပြင်တာ ပယ်ဖျက်ပြီး")
            return
        send(chat, cancel_job(cur["id"]) if cur else "ℹ️ လုပ်နေတဲ့ job မရှိပါ")
    elif cmd == "/audio":
        s["audio"] = not s["audio"]; save_settings()
        send(chat, "🔊 audio-only: " + ("ON (mp3 + srt)" if s["audio"] else "OFF (video)"))
    elif cmd in ("/users", "/allow", "/deny"):
        if chat not in ADMINS:
            send(chat, "⛔ ဒီ command က admin အတွက်ပါ")
            return
        arg = text.split()[1] if len(text.split()) > 1 else ""
        if cmd in ("/allow", "/deny") and not arg.lstrip("-").isdigit():
            send(chat, "👥 လူတစ်ယောက်ကို သုံးခွင့် ပေးနည်း\n\n"
                       "၁။ သူ့ကို @recaptl_bot ဆီ စာတစ်ကြောင်း ပို့ခိုင်းပါ\n"
                       "၂။ သင့်ဆီကို သူ့နာမည်နဲ့ ✅ ခလုတ် ရောက်လာပါမယ်\n"
                       "၃။ ခလုတ် နှိပ်လိုက်ရုံပါပဲ\n\n"
                       "chat id သိပြီးသားဆိုရင် တိုက်ရိုက်လည်း ရပါတယ်:\n"
                       f"{cmd} 123456789", kb([("👥 စာရင်း ကြည့်", "users")]))
            return
        g = guests()
        if cmd == "/allow":
            g.setdefault(int(arg), {"name": arg, "role": "member"})
            save_guests(g)
            ok = send(int(arg), "✅ bot ကို သုံးခွင့် ရပါပြီ။\n\n" + HELP)
            send(chat, f"✅ {arg} ကို သုံးခွင့် ပေးလိုက်ပြီ"
                 + ("" if ok else "\n⚠️ သူ့ဆီ စာမပို့နိုင်ပါ — bot ကို သူ အရင် /start နှိပ်ဖို့ လိုပါတယ်"))
        elif cmd == "/deny":
            g.pop(int(arg), None)
            save_guests(g)
            send(chat, f"🚫 {arg} ကို ပိတ်လိုက်ပြီ")
        t, k = users_screen()
        send(chat, t, k)
    elif cmd == "/trends":
        lang = (text.split()[1] if len(text.split()) > 1 else get_s(chat)["lang"])
        threading.Thread(target=do_trends, args=(chat, lang), daemon=True).start()
    elif cmd == "/ideas":
        q = text.split(" ", 1)[1].strip() if " " in text else "full movie"
        threading.Thread(target=do_ideas, args=(chat, q), daemon=True).start()
    elif cmd == "/deleteme":
        send(chat, "🗑 <b>သင့်အချက်အလက် အားလုံး ဖျက်မှာလား?</b>\n\n"
                   "ဖျက်မယ့်အရာများ: YouTube ချိတ်ဆက်မှု · သိမ်းထားတဲ့ recap များ · ဆက်တင် · သုံးခွင့်\n\n"
                   "YouTube ပေါ် တင်ပြီးသား video တွေကတော့ သင့်ဟာ — မထိပါဘူး။\n"
                   "ပြန်သုံးချင်ရင် admin ဆီ ပြန်တောင်းရပါမယ်။",
             kb([("🗑 ဖျက်မယ်", "forgetme")], [("✖️ မဖျက်တော့ဘူး", "cancelmsg")]), parse_mode="HTML")
    elif cmd == "/bank":
        send(chat, bank_screen(), bank_kb())
    elif cmd == "/ytlogin":
        if not may_use(chat):
            return
        if publish.have_device_flow():
            threading.Thread(target=do_ytdevice, args=(chat,), daemon=True).start()
            return
        r = subprocess.run([PY, os.path.join(HERE, "publish.py"), "authurl", "youtube"],
                           capture_output=True, text=True)
        if r.returncode != 0:
            send(chat, "❌ " + (r.stderr or r.stdout)[-300:])
            return
        PENDING_YTCODE.add(chat)
        send(chat, ("🔑 YouTube ပြန်ချိတ်ရန် (channel အဓိက)\n\n" if chat in ADMINS else
                    "🔑 သင့်ကိုယ်ပိုင် YouTube channel ချိတ်ရန်\n"
                    "ချိတ်ပြီးရင် သင့် recap တွေ သင့် channel ပေါ်ပဲ တက်ပါမယ်။\n\n")
                   + "၁။ အောက်က link ကို ဖွင့်ပြီး သင့် channel account နဲ့ ခွင့်ပြုပါ\n"
                   "၂။ ပြီးရင် browser က \"site can't be reached\" ပြပါမယ် — **မှန်ပါတယ်**\n"
                   "၃။ address bar ထဲက လိပ်စာတစ်ခုလုံး (127.0.0.1 နဲ့စတာ) ကို copy ပြီး ဒီကို ပို့ပါ\n\n"
                   + r.stdout.strip())
    elif cmd == "/status":
        t, k = status_screen(chat)
        send(chat, t, k)
    elif chat in PENDING_TITLE and text and not text.startswith("/") and not URL_RE.search(text):
        dirid = PENDING_TITLE.pop(chat)
        title = " | ".join(x.strip() for x in text.replace("\n", "|").split("|") if x.strip())
        threading.Thread(target=do_aithumb, args=(chat, dirid, title), daemon=True).start()
    else:
        urls = list(dict.fromkeys(u.rstrip(").,;]") for u in URL_RE.findall(text) if supported(u)))
        if urls:
            for u in urls:
                ask_lang(chat, u)
        elif cmd:
            send(chat, f"❓ {cmd} ဆိုတဲ့ command မရှိပါ။\n\n" + HELP)
        else:
            send(chat, "❌ YouTube (သို့) RedNote link တစ်ခု ပို့ပေးပါ။\n\n" + HELP)

# Telegram clips a command description after one line: keep every one short
# Telegram's command list is flat and has no sections, so the only way to keep it readable is to
# keep it short. Everything taken out still works when typed, and each one also sits on a button
# of the screen it belongs to. What a person sees depends on what they are allowed to do.
LABELS = {"ideas": "ရုပ်ရှင် ရှာ (copyright လွတ်)", "trends": "ဘာတွေ ရေပန်းစားနေလဲ",
          "publish": "YouTube/TikTok တင်", "aithumb": "AI Thumbnail ထုတ်",
          "status": "အခြေအနေ · queue · quota", "menu": "ဆက်တင်", "help": "အကူအညီ"}
MENUS = {"admin":  ["ideas", "trends", "publish", "aithumb", "status", "menu", "help"],
         "member": ["ideas", "trends", "publish", "aithumb", "status", "menu", "help"]}
COMMANDS = [(c, LABELS[c]) for c in MENUS["member"]]

def push_commands():
    """Give every known chat the menu for its role, and anyone else the member one."""
    def payload(role):
        return [{"command": c, "description": LABELS[c]} for c in MENUS.get(role, MENUS["member"])]
    api("setMyCommands", commands=payload("member"))
    for chat in list(ADMINS) + list(guests()):
        api("setMyCommands", commands=payload(role_of(chat) or "member"),
            scope={"type": "chat", "chat_id": chat})

def main():
    me = api("getMe")
    if not me.get("ok"):
        sys.exit(f"Bad token: {me}")
    log(f"bot: @{me['result']['username']}  admins: {sorted(ADMINS)}  guests: {sorted(guests())}  "
        f"api: {'LOCAL ' + API_BASE + ' (HD, 2GB uploads)' if LOCAL else 'cloud (48MB uploads)'}")
    hook = api("getWebhookInfo").get("result", {}).get("url")
    if hook:
        if "--takeover" in sys.argv:
            api("deleteWebhook")
            log(f"removed webhook {hook[:60]}… (n8n workflow on this bot will stop receiving)")
        else:
            sys.exit(f"This bot has a webhook set ({hook[:60]}…), probably the n8n workflow.\n"
                     "Deactivate that workflow, or rerun with --takeover.")
    push_commands()
    os.makedirs(JOBS_DIR, exist_ok=True)
    prune_jobs()
    threading.Thread(target=prune_loop, daemon=True).start()
    threading.Thread(target=ideas_loop, daemon=True).start()
    try:
        leftover = json.load(open(QUEUE_FILE))
    except Exception:
        leftover = []
    for job in leftover:                 # jobs cut off by a crash/restart: run them again
        log(f"resuming job chat={job['chat']} url={job['url']}")
        job.pop("cancelled", None)
        job.setdefault("id", uuid.uuid4().hex[:8])
        note = f"🔁 bot ပြန်စလို့ ပြန်လုပ်ပေးနေပါတယ်…\n{job['url']}"
        if job.get("mid"):
            edit(job["chat"], job["mid"], note, cancel_kb(job))
        else:
            job["mid"] = send(job["chat"], note, cancel_kb(job))
        enqueue(job)
    threading.Thread(target=worker, daemon=True).start()
    offset = None
    log("polling…")
    while True:
        r = api("getUpdates", timeout=50, offset=offset, allowed_updates=["message", "callback_query"])
        if not r.get("ok"):
            desc = r.get("description", "")
            log(f"getUpdates error: {desc}")
            if "webhook" in desc.lower() and "--takeover" in sys.argv:
                api("deleteWebhook")      # something (e.g. n8n restart) re-set the webhook
                log("webhook was re-set elsewhere; removed it again")
            time.sleep(5)
            continue
        for u in r["result"]:
            offset = u["update_id"] + 1
            # Handlers used to run in this loop, so a press that took five seconds delayed every
            # other press behind it. Hand each update to a worker and go back to polling.
            def work(upd=u):
                try:
                    if upd.get("callback_query"):
                        on_callback(upd["callback_query"])
                    else:
                        handle(upd.get("message"))
                except Exception as e:
                    log(f"handle error: {e}")
            POOL.submit(work)

if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("stopped")
