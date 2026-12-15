#!/usr/bin/env python3
"""Publish a finished recap job to YouTube / TikTok, with an AI-written Burmese description.

usage:
  publish.py describe JOBDIR [--force]          writes JOBDIR/publish.json (title, description, hashtags, tiktok caption)
  publish.py auth youtube|tiktok                one-time browser login (needs .youtube_client.json / .tiktok_client.json)
  publish.py upload youtube|tiktok JOBDIR --privacy private|unlisted|public
  publish.py status                             which platforms are connected
  publish.py risk JOBDIR                        pre-upload copyright risk estimate (heuristic, not a Content ID test)
  publish.py public JOBDIR                      make the last YouTube upload public (only if check finds no problem)
  publish.py check JOBDIR                       ask YouTube about the last uploaded video (rejected / blocked?)

Setup files (never committed anywhere, chmod 600):
  .youtube_client.json   OAuth client JSON of type "Desktop app" (Google Cloud console -> YouTube Data API v3)
  .tiktok_client.json    {"client_key": "...", "client_secret": "..."} from developers.tiktok.com (Content Posting API)
"""
import argparse, hashlib, json, os, re, secrets, subprocess, sys, time
import urllib.parse, webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
YT_CLIENT = os.path.join(HERE, ".youtube_client.json")
# An OAuth client of type "TVs and Limited Input devices", if one has been set up. Google only
# lets that type use the device flow, which is what spares a phone the copy-back of a long URL.
YT_TV_CLIENT = os.path.join(HERE, ".youtube_tv_client.json")
# One channel per Telegram user: the bot points RECAP_YT_TOKEN at that person's own refresh token,
# and whoever has not connected a channel of their own falls back to the shared one.
YT_TOKEN = os.environ.get("RECAP_YT_TOKEN") or os.path.join(HERE, ".youtube_token.json")
TT_CLIENT, TT_TOKEN = (os.path.join(HERE, f) for f in (".tiktok_client.json", ".tiktok_token.json"))
TT_PORT = 8765                                  # register http://localhost:8765/callback as the TikTok redirect URI
PLATFORMS = {"youtube": "YouTube", "tiktok": "TikTok"}
LANG_EXTRAS = {
    "my": {"tags": ["#မြန်မာဇာတ်လမ်းအကျဉ်း", "#ရုပ်ရှင်ဇာတ်လမ်း"],
           "cta": "👍 Like · 🔔 Subscribe လုပ်ထားခဲ့ပါဦး — ဇာတ်လမ်းအသစ်တွေ ဆက်တိုက်လာမယ်။"},
    "km": {"tags": ["#សង្ខេបរឿង", "#រឿងភាគ"],
           "cta": "👍 Like · 🔔 Subscribe ទុក — រឿងថ្មីៗនឹងមកបន្ត។"},
    "en": {"tags": ["#MovieSummary", "#FilmExplained"],
           "cta": "👍 Like · 🔔 Subscribe for more recaps."},
}

def job_lang(d):
    """Language code the recap was made in (recap.py writes lang.txt); older jobs are Burmese."""
    code = _read(d, "lang.txt").strip()
    return code if code in LANG_EXTRAS else "my"

def say(msg): print(msg, flush=True)
def fail(msg): print(f"ERROR: {msg}", file=sys.stderr, flush=True); sys.exit(1)

def _json(path):
    try:
        return json.load(open(path, encoding="utf-8"))
    except Exception:
        return None

def configured(platform):
    """'ready' (logged in), 'login' (client file there, browser login missing) or 'setup' (nothing yet)."""
    client, token = (YT_CLIENT, YT_TOKEN) if platform == "youtube" else (TT_CLIENT, TT_TOKEN)
    if not os.path.exists(client):
        return "setup"
    return "ready" if os.path.exists(token) else "login"

def _save_token(path, data):
    with open(path, "w") as f:
        json.dump(data, f)
    os.chmod(path, 0o600)

# ---------- description ----------
def video_file(d):
    return next((os.path.join(d, f) for f in ("recap_hd.mp4", "recap.mp4") if os.path.exists(os.path.join(d, f))), None)

def thumb_file(d):
    return next((os.path.join(d, f) for f in ("thumbnail_ai.jpg", "thumbnail.jpg") if os.path.exists(os.path.join(d, f))), None)

def _read(d, name, n=None):
    try:
        t = open(os.path.join(d, name), encoding="utf-8").read().strip()
        return t[:n] if n else t
    except Exception:
        return ""

SCRIPTS = {"my": r"[\u1000-\u109F]", "km": r"[\u1780-\u17FF]", "en": r"[A-Za-z]"}

def in_lang(text, code):
    """True when a tag is written in the video's own script.

    Gemini slips English in whatever the prompt says, and a Khmer recap tagged #SurvivalMovie is
    advertising itself to people who will not understand a word of it. English videos keep theirs,
    since Latin letters are their script.
    """
    if code == "en":
        return not re.search(r"[^\x00-\x7F]", text)
    return bool(re.search(SCRIPTS[code], text)) and not re.search(r"[A-Za-z]", text)

def base_tags(code):
    """Tags in the video's own language only. English ones reach people who cannot watch it."""
    return LANG_EXTRAS[code]["tags"]

def assemble(info, code="my"):
    tags = " ".join(list(dict.fromkeys(info.get("hashtags", []) + base_tags(code)))[:8])
    parts = [info.get("hook", ""), info.get("summary", ""), LANG_EXTRAS[code]["cta"], tags, info.get("credit", "")]
    return "\n\n".join(p.strip() for p in parts if p and p.strip())

def music_credit(d):
    """CC-BY attribution for the music bed (the licence requires it in the description)."""
    t = _read(d, "music.txt").strip()
    if not t:
        return ""
    return "🎵 " + t + ("\nLicensed under Creative Commons: By Attribution 4.0\nhttp://creativecommons.org/licenses/by/4.0/"
                       if "MacLeod" in t else "")

def tiktok_caption(info, code="my"):
    tags = " ".join((info.get("hashtags", []) + base_tags(code))[:5])
    return f"{info.get('hook', info.get('title', ''))}\n{tags}".strip()[:300]

def describe(d, force=False):
    """AI-written, spoiler-light Burmese description that makes people want to watch. Cached in publish.json."""
    path = os.path.join(d, "publish.json")
    if os.path.exists(path) and not force:
        return _json(path)
    sys.path.insert(0, HERE)
    import recap
    code = job_lang(d)
    lang = {"my": "Burmese", "km": "Khmer", "en": "English"}[code]
    title = _read(d, "title.txt").splitlines()[0] if _read(d, "title.txt") else f"{lang} recap"
    script, story = _read(d, "recap.txt", 6000), _read(d, "story_en.txt", 3500)
    prompt = (
        f"You write the YouTube/TikTok description of a {lang} movie-recap video. Viewers have NOT seen the film.\n"
        f"Video title: {title}\n\n{lang} narration script:\n{script}\n\nEnglish story notes (for facts):\n{story}\n\n"
        f"Write in everyday spoken {lang}, exciting, like a friend teasing a story. Use ONLY facts from the text above - never invent.\n"
        "Return JSON only:\n"
        '{"title": "catchy ' + lang + ' video title, max 70 characters, curiosity-gap, no clickbait lies",\n'
        ' "hook": "ONE gripping line (max 90 characters) shown first in search results - a shocking moment or a sharp question",\n'
        ' "summary": "4-6 short ' + lang + ' sentences: who the hero is, what he/she is up against, what is at stake, and the turn that makes '
        'you need to know what happens. DO NOT reveal the ending or who wins; stop on a cliffhanger question.",\n'
        ' "hashtags": ["5-6 hashtags starting with #, ALL of them in ' + lang + ' - no English words at '
        'all - relevant to this film\'s genre/setting"]}')
    # A description is nice to have, not required: there is a perfectly serviceable one in the
    # first sentences of the script, and waiting ten minutes for a better one helps nobody.
    out = recap.gemini_text(prompt, d, "describe", json_out=True, temperature=0.8, deadline=90)
    info = None
    try:
        info = json.loads(re.search(r"\{.*\}", out or "", re.S).group(0))
        info = {k: v for k, v in info.items() if v}
        if not (info.get("hook") and info.get("summary")):
            info = None
    except Exception:
        info = None
    if not info:                                     # no Gemini: first sentences of the script
        sep = {"my": r"(?<=။)", "km": r"(?<=។)\s*", "en": r"(?<=[.!?])\s+"}[code]
        sents = [s.strip() for s in re.split(sep, script) if s.strip()]
        info = {"title": title, "hook": sents[0][:90] if sents else title, "summary": " ".join(sents[1:5]), "hashtags": []}
    info["title"] = str(info.get("title") or title)[:100]
    if isinstance(info.get("hashtags"), str):
        info["hashtags"] = info["hashtags"].split()
    info["hashtags"] = [("#" + h.lstrip("#")) for h in info.get("hashtags", [])
                        if isinstance(h, str) and h.strip() and in_lang(h, code)][:6]
    info["credit"] = "\n\n".join(x for x in (source_credit(d), music_credit(d)) if x)
    info["description"] = assemble(info, code)
    info["tiktok_caption"] = tiktok_caption(info, code)
    json.dump(info, open(path, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    return info

def load_info(d):
    info = _json(os.path.join(d, "publish.json"))
    return info if info else describe(d)

# ---------- OAuth loopback ----------
def _wait_redirect(port, timeout=300):
    got = {}
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            got.update({k: v[0] for k, v in q.items()})
            self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8"); self.end_headers()
            self.wfile.write("<h3>✅ ချိတ်ဆက်ပြီးပါပြီ — ဒီ tab ကို ပိတ်လို့ရပါပြီ</h3>".encode())
        def log_message(self, *a): pass
    srv = HTTPServer(("127.0.0.1", port), H)
    srv.timeout = 5
    return srv, got

def _serve_until(srv, got, timeout=300):
    end = time.time() + timeout
    while not got and time.time() < end:
        srv.handle_request()
    srv.server_close()
    if not got:
        fail("browser login timed out")
    return got

# ---------- YouTube ----------
def _yt_client(kind="desktop"):
    path = YT_TV_CLIENT if kind == "tv" else YT_CLIENT
    j = _json(path)
    c = (j or {}).get("installed") or (j or {}).get("web") or (j if (j or {}).get("client_id") else None)
    if not c:
        fail(f"{os.path.basename(path)} missing or not an OAuth client JSON")
    c.setdefault("token_uri", "https://oauth2.googleapis.com/token")
    return c

def _token_client():
    """The client a stored refresh token belongs to: a token is only valid for the one that got it."""
    return _yt_client((_json(YT_TOKEN) or {}).get("client", "desktop"))

def have_device_flow():
    return os.path.exists(YT_TV_CLIENT)

# Two scopes, because the consent screen reads very differently. "youtube" says Google is handing
# over the account; "youtube.upload" says it is handing over video uploads. Uploading, setting a
# thumbnail and scheduling with publishAt all work on the narrow one - only flipping an already
# uploaded video to public needs the wide one, and that is the owner's job anyway.
YT_SCOPES = {"full": "https://www.googleapis.com/auth/youtube",
             "upload": "https://www.googleapis.com/auth/youtube.upload"}
YT_SCOPE = YT_SCOPES["full"]
PASTE_PORT = 8731      # nothing listens on it: the phone's browser fails and leaves ?code= in the bar

def _yt_url(redirect):
    c = _yt_client()
    return c["auth_uri"] + "?" + urllib.parse.urlencode({
        "client_id": c["client_id"], "redirect_uri": redirect, "response_type": "code",
        "access_type": "offline", "prompt": "consent", "scope": YT_SCOPE})

def _yt_exchange(code, redirect):
    import requests
    c = _yt_client()
    r = requests.post(c["token_uri"], data={"code": code, "client_id": c["client_id"],
                                            "client_secret": c["client_secret"],
                                            "redirect_uri": redirect, "grant_type": "authorization_code"}, timeout=30)
    j = r.json()
    if "refresh_token" not in j:
        fail(f"Google did not return a refresh token: {str(j)[:300]}")
    _save_token(YT_TOKEN, {"refresh_token": j["refresh_token"], "client": "desktop"})

def auth_youtube():
    srv, got = _wait_redirect(0)
    redirect = f"http://127.0.0.1:{srv.server_address[1]}"
    url = _yt_url(redirect)
    say("Open this URL and approve (browser should open by itself):\n" + url)
    webbrowser.open(url)
    code = _serve_until(srv, got).get("code") or fail(f"no code returned: {got}")
    _yt_exchange(code, redirect)
    say("YouTube connected.")

def auth_url_youtube():
    """The consent URL for signing in from a phone, where no browser on this machine can help.

    Google dropped the out-of-band flow, so the redirect still has to be a loopback address. The
    phone cannot reach it and shows a connection error, but the code it was given is sitting in
    the address bar, and pasting that whole URL back is enough.
    """
    say(_yt_url(f"http://127.0.0.1:{PASTE_PORT}"))

def auth_paste_youtube(pasted):
    code = urllib.parse.parse_qs(urllib.parse.urlparse(pasted.strip()).query).get("code", [""])[0]
    code = code or pasted.strip()
    if not code or " " in code:
        fail("that does not look like a code: paste the whole 127.0.0.1 address, or just the code")
    _yt_exchange(code, f"http://127.0.0.1:{PASTE_PORT}")
    say("YouTube connected.")

def device_start(scope="full"):
    """Ask Google for a short code the person types on any device, and print it as JSON."""
    import requests
    c = _yt_client("tv")
    r = requests.post("https://oauth2.googleapis.com/device/code",
                      data={"client_id": c["client_id"],
                            "scope": YT_SCOPES.get(scope, YT_SCOPE)}, timeout=30)
    if r.status_code != 200:
        fail(f"device code refused: {r.text[:300]}")
    say(json.dumps(r.json()))

def device_poll(device_code, interval=5, expires=1800):
    """Wait for the person to approve, then store the refresh token. Blocks until they do."""
    import requests
    c = _yt_client("tv")
    end = time.time() + expires
    while time.time() < end:
        time.sleep(interval)
        r = requests.post(c["token_uri"], timeout=30, data={
            "client_id": c["client_id"], "client_secret": c["client_secret"], "device_code": device_code,
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code"})
        j = r.json()
        if r.status_code == 200 and "refresh_token" in j:
            _save_token(YT_TOKEN, {"refresh_token": j["refresh_token"], "client": "tv"})
            say("YouTube connected.")
            return
        err = j.get("error")
        if err == "authorization_pending":
            continue
        if err == "slow_down":
            interval += 5
            continue
        if err == "access_denied":
            # Either they pressed cancel, or - far more often - the consent screen is still in
            # Testing, where only addresses on the test-user list are allowed through.
            fail("access_denied — Google Cloud Console → OAuth consent screen → Audience → "
                 "Test users ထဲ သူ့ Gmail ကို ထည့်ပေးပါ (consent screen က Testing အဆင့်မှာ "
                 "ရှိနေသရွေ့ စာရင်းထဲက လူပဲ ဝင်လို့ရပါတယ်)")
        if err == "expired_token":
            fail("code သက်တမ်း ကုန်သွားပါပြီ — /ytlogin ပြန်နှိပ်ပါ")
        fail(f"device login failed: {str(j)[:300]}")
    fail("device login timed out - nobody approved it")

def _yt_access():
    import requests
    c, t = _token_client(), _json(YT_TOKEN)
    if not t:
        fail("EXPIRED YouTube ကို မချိတ်ရသေးပါ — /ytlogin နှိပ်ပါ")
    r = requests.post(c["token_uri"], data={"client_id": c["client_id"], "client_secret": c["client_secret"],
                                            "refresh_token": t["refresh_token"], "grant_type": "refresh_token"}, timeout=30)
    if r.status_code != 200:
        # While the consent screen is in Testing, Google expires every refresh token after seven
        # days; it comes back as invalid_grant and there is nothing to do but sign in again.
        if "invalid_grant" in r.text:
            fail("EXPIRED YouTube ချိတ်ဆက်မှု သက်တမ်းကုန်သွားပါပြီ (Testing အဆင့်မှာ ၇ ရက်) — "
                 "/ytlogin ပြန်နှိပ်ပြီး ချိတ်ပါ")
        fail(f"YouTube token refresh failed: {r.text[:300]}")
    return r.json()["access_token"]

def token_age_days():
    """How long ago the stored token was written, or None when there is none."""
    try:
        return (time.time() - os.path.getmtime(YT_TOKEN)) / 86400
    except OSError:
        return None

def whoami():
    """The channel the stored token posts to, so a confirmation can name it."""
    import requests
    r = requests.get("https://www.googleapis.com/youtube/v3/channels",
                     headers={"Authorization": f"Bearer {_yt_access()}"},
                     params={"part": "snippet", "mine": "true"}, timeout=30)
    items = (r.json() or {}).get("items") or []
    if not items:
        fail(f"no channel on this account: {r.text[:200]}")
    say(items[0]["snippet"]["title"])

def _clean(s, n):
    return re.sub(r"[<>]", "", s).strip()[:n]

def upload_youtube(d, privacy, publish_at=""):
    import requests
    info, vid = load_info(d), video_file(d)
    if not vid:
        fail("no video file in job dir")
    first_note = ""
    if publish_at:
        # YouTube only honours publishAt on a video that is private until then
        privacy, first_note = "private", f"{publish_at} မှာ အလိုလို public ဖြစ်ပါမယ်"
    elif privacy == "public" and not (_json(os.path.join(d, "published.json")) or {}).get("youtube"):
        privacy, first_note = "unlisted", "ပထမဆုံးတင်ရင် Unlisted အရင်ပဲ — copyright စစ်ပြီးမှ Public ပြောင်းပါ"
    tok = _yt_access()
    size = os.path.getsize(vid)
    code = job_lang(d)
    tags = [h.lstrip("#") for h in info.get("hashtags", []) + base_tags(code)]
    meta = {"snippet": {"title": _clean(info["title"], 100), "description": _clean(info["description"], 4900),
                        "tags": tags[:15], "categoryId": "24", "defaultLanguage": code, "defaultAudioLanguage": code},
            "status": {"privacyStatus": privacy, "selfDeclaredMadeForKids": False, "embeddable": True,
                       **({"publishAt": publish_at} if publish_at else {})}}
    h = {"Authorization": f"Bearer {tok}", "X-Upload-Content-Type": "video/mp4", "X-Upload-Content-Length": str(size)}
    r = requests.post("https://www.googleapis.com/upload/youtube/v3/videos",
                      params={"uploadType": "resumable", "part": "snippet,status"}, headers=h, json=meta, timeout=60)
    if r.status_code != 200:
        fail(f"YouTube refused the upload: {r.text[:400]}")
    loc, chunk, pos, res = r.headers["Location"], 16 << 20, 0, None
    with open(vid, "rb") as f:
        while pos < size:
            f.seek(pos)
            data = f.read(chunk)
            end = pos + len(data) - 1
            for attempt in range(6):
                try:
                    r = requests.put(loc, data=data, timeout=300, headers={
                        "Content-Length": str(len(data)), "Content-Type": "video/mp4", "Content-Range": f"bytes {pos}-{end}/{size}"})
                    if r.status_code in (200, 201, 308):
                        break
                    err = f"HTTP {r.status_code} {r.text[:200]}"
                except requests.RequestException as e:
                    err = str(e)
                time.sleep(3 * (attempt + 1))
            else:
                fail(f"YouTube upload failed at {pos / size:.0%}: {err}")
            if r.status_code == 308:
                got = r.headers.get("Range", "")
                pos = int(got.split("-")[1]) + 1 if "-" in got else pos + len(data)
            else:
                pos, res = size, r.json()
            say(f"PROGRESS {min(pos, size) * 100 // size}")
    if not res:
        fail("YouTube gave no video id")
    vid_id, real = res["id"], res.get("status", {}).get("privacyStatus", privacy)
    th = thumb_file(d)
    if th:
        try:
            if os.path.getsize(th) > 1_900_000:
                small = os.path.join(d, "thumb_yt.jpg")
                subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", th, "-vf", "scale=1280:720", "-q:v", "4", small], check=True)
                th = small
            r = requests.post("https://www.googleapis.com/upload/youtube/v3/thumbnails/set", params={"videoId": vid_id},
                              headers={"Authorization": f"Bearer {tok}", "Content-Type": "image/jpeg"},
                              data=open(th, "rb").read(), timeout=60)
            if r.status_code != 200:
                say(f"NOTE thumbnail not set ({r.json().get('error', {}).get('message', r.status_code)} - channel needs phone verification)")
        except Exception as e:
            say(f"NOTE thumbnail not set ({e})")
    if first_note:
        say(f"NOTE {first_note}")
    if real != privacy:
        say(f"NOTE YouTube made it {real} (a Google project that has not passed the API audit can only post private videos)")
    return {"url": f"https://youtu.be/{vid_id}", "privacy": real}

# ---------- TikTok ----------
def _tt_client():
    c = _json(TT_CLIENT)
    if not c or not c.get("client_key") or not c.get("client_secret"):
        fail(f"{os.path.basename(TT_CLIENT)} needs client_key and client_secret")
    return c

def _tt_token_call(data):
    import requests
    r = requests.post("https://open.tiktokapis.com/v2/oauth/token/", data=data, timeout=30,
                      headers={"Content-Type": "application/x-www-form-urlencoded"})
    j = r.json()
    if "access_token" not in j:
        fail(f"TikTok token error: {j}")
    j["saved_at"] = time.time()
    _save_token(TT_TOKEN, j)
    return j

def auth_tiktok():
    c = _tt_client()
    redirect = f"http://localhost:{TT_PORT}/callback"
    verifier = secrets.token_urlsafe(48)
    challenge = hashlib.sha256(verifier.encode()).hexdigest()           # TikTok wants the hex digest, not base64url
    srv, got = _wait_redirect(TT_PORT)
    url = "https://www.tiktok.com/v2/auth/authorize/?" + urllib.parse.urlencode({
        "client_key": c["client_key"], "scope": "user.info.basic,video.publish,video.upload", "response_type": "code",
        "redirect_uri": redirect, "state": "recap", "code_challenge": challenge, "code_challenge_method": "S256"})
    say("Open this URL and approve (browser should open by itself):\n" + url)
    webbrowser.open(url)
    code = _serve_until(srv, got).get("code") or fail(f"no code returned: {got}")
    _tt_token_call({"client_key": c["client_key"], "client_secret": c["client_secret"], "code": urllib.parse.unquote(code),
                    "grant_type": "authorization_code", "redirect_uri": redirect, "code_verifier": verifier})
    say("TikTok connected.")

def _tt_access():
    t = _json(TT_TOKEN)
    if not t:
        fail("TikTok not logged in - run: .venv/bin/python publish.py auth tiktok")
    if time.time() > t.get("saved_at", 0) + t.get("expires_in", 0) - 600:        # access token lives 24 h
        c = _tt_client()
        t = _tt_token_call({"client_key": c["client_key"], "client_secret": c["client_secret"],
                            "grant_type": "refresh_token", "refresh_token": t["refresh_token"]})
    return t["access_token"]

def upload_tiktok(d, privacy):
    import requests
    info, vid = load_info(d), video_file(d)
    if not vid:
        fail("no video file in job dir")
    h = {"Authorization": f"Bearer {_tt_access()}", "Content-Type": "application/json; charset=UTF-8"}
    ci = requests.post("https://open.tiktokapis.com/v2/post/publish/creator_info/query/", headers=h, timeout=30).json()
    if ci.get("error", {}).get("code") not in (None, "ok"):
        fail(f"TikTok creator info: {ci['error']}")
    opts = ci.get("data", {}).get("privacy_level_options", ["SELF_ONLY"])
    want = {"private": "SELF_ONLY", "unlisted": "MUTUAL_FOLLOW_FRIENDS", "public": "PUBLIC_TO_EVERYONE"}[privacy]
    level = want if want in opts else "SELF_ONLY"
    mx = ci.get("data", {}).get("max_video_post_duration_sec")
    dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", vid],
                               capture_output=True, text=True).stdout or 0)
    if mx and dur > mx:
        fail(f"video is {dur:.0f}s but this TikTok account allows at most {mx}s")
    size = os.path.getsize(vid)
    chunk = size if size <= (64 << 20) else 32 << 20
    total = max(size // chunk, 1)
    body = {"post_info": {"title": info["tiktok_caption"][:2200], "privacy_level": level, "disable_duet": False,
                          "disable_comment": False, "disable_stitch": False, "video_cover_timestamp_ms": 1000},
            "source_info": {"source": "FILE_UPLOAD", "video_size": size, "chunk_size": chunk, "total_chunk_count": total}}
    r = requests.post("https://open.tiktokapis.com/v2/post/publish/video/init/", headers=h, json=body, timeout=60).json()
    if r.get("error", {}).get("code") not in (None, "ok"):
        fail(f"TikTok refused: {r['error'].get('code')} - {r['error'].get('message')}")
    pid, up = r["data"]["publish_id"], r["data"]["upload_url"]
    with open(vid, "rb") as f:
        for i in range(total):
            a = i * chunk
            data = f.read(chunk if i < total - 1 else size - a)
            b = a + len(data) - 1
            for attempt in range(5):
                try:
                    u = requests.put(up, data=data, timeout=600, headers={
                        "Content-Type": "video/mp4", "Content-Length": str(len(data)), "Content-Range": f"bytes {a}-{b}/{size}"})
                    if u.status_code in (200, 201, 206):
                        break
                    err = f"HTTP {u.status_code} {u.text[:200]}"
                except requests.RequestException as e:
                    err = str(e)
                time.sleep(3 * (attempt + 1))
            else:
                fail(f"TikTok upload failed at chunk {i + 1}/{total}: {err}")
            say(f"PROGRESS {(i + 1) * 100 // total}")
    for _ in range(40):                                                   # wait for TikTok to finish processing
        time.sleep(6)
        s = requests.post("https://open.tiktokapis.com/v2/post/publish/status/fetch/", headers=h,
                          json={"publish_id": pid}, timeout=30).json().get("data", {})
        st = s.get("status")
        if st == "PUBLISH_COMPLETE":
            ids = s.get("publicaly_available_post_id") or s.get("publicly_available_post_id") or []
            if level != want:
                say(f"NOTE TikTok made it {level} (apps that have not passed TikTok's audit can only post private videos)")
            return {"url": "https://www.tiktok.com/" if not ids else f"https://www.tiktok.com/video/{ids[0]}",
                    "privacy": {"SELF_ONLY": "private", "MUTUAL_FOLLOW_FRIENDS": "friends", "PUBLIC_TO_EVERYONE": "public"}.get(level, level)}
        if st == "FAILED":
            fail(f"TikTok processing failed: {s.get('fail_reason')}")
    fail("TikTok is still processing - check the TikTok app in a few minutes")

# ---------- copyright risk ----------
COMMERCIAL = ("iqiyi", "youku", "v.qq", "mgtv", "bilibili", "netflix", "disney", "hbo", "primevideo", "viki", "wetv", "tencent",
              "xhslink", "xiaohongshu", "douyin", "tiktok", "kuaishou", "youtube", "youtu.be", "facebook", "fb.watch")

def source_license(d):
    """Licence the source page declares (yt-dlp reads it for YouTube / archive.org). Cached in JOBDIR/license.json."""
    cache = os.path.join(d, "license.json")
    if _json(cache) is not None:
        return _json(cache)
    url, info = _read(d, "source.txt").split("\n")[0].strip(), {}
    if url.startswith("http") and not re.search(r"xhslink|xiaohongshu|rednote|xhs\.cn", url):
        try:
            r = subprocess.run([os.path.join(HERE, ".venv", "bin", "yt-dlp"), "--no-warnings", "--skip-download", "--no-playlist",
                                "--print", "%(license)s\t%(title)s\t%(uploader)s", url], capture_output=True, text=True, timeout=60)
            lic, title, up = (((r.stdout.strip().splitlines() or [""])[0].split("\t") + ["", ""])[:3]) if r.returncode == 0 else ("NA", "", "")
            info = {"license": "" if lic in ("NA", "None") else lic, "title": title, "uploader": up if up != "NA" else "", "url": url}
        except Exception:
            return {}
    json.dump(info, open(cache, "w", encoding="utf-8"), ensure_ascii=False)
    return info

def risk_check(d):
    """Estimate only: nobody can pre-test YouTube Content ID. Returns (level, [reasons]) with level high|medium|low."""
    src, log = _read(d, "source.txt").lower(), _read(d, "run.log")
    lic = (source_license(d).get("license") or "").lower()
    # "background: original audio fully muted ..." also starts with "background: original", so match the mute first
    orig_audio = "fully muted" not in log and "background: original" in log
    if "creativecommons.org/licenses/" in lic or "creative commons" in lic:
        if "-nd" in lic:
            return "high", ["source license က CC-ND (ပြင်ဆင်/ဖြတ်ဆက်တာ ခွင့်မပြု) — recap လုပ်လို့ မရဘူး"]
        why = [f"source က Creative Commons license နဲ့ ({lic.split('/licenses/')[-1].strip('/') or 'CC'}) — reuse ခွင့်ပြုထားတယ်"]
        if "-nc" in lic:
            return "medium", why + ["CC-NC ဖြစ်လို့ ငွေရှာ (monetize) မလုပ်ရဘူး"]
        return "low", why + ["credit (source နာမည်/link) ကို description ထဲ ထည့်ရမယ် — အလိုအလျောက် ထည့်ပေးမယ်",
                             "ဒါပေမယ့် video ထဲမှာ တခြားသူရဲ့ သီချင်း/ရုပ်ရှင်အပိုင်း ပါနေရင် claim ကျနိုင်သေးတယ်"]
    if "publicdomain" in lic or "/zero/" in lic:
        return "low", ["source က Public Domain"]
    score, why = 0, []
    if any(k in src for k in COMMERCIAL):
        score += 2
        why.append("source ကို ကုမ္ပဏီ/platform ကနေ ယူထားတယ် (owner က Content ID ထည့်ထားနိုင်ခြေ များ)")
    elif src.startswith("http"):
        score += 1
        why.append("source ရဲ့ license မသိရဘူး (Standard license ဆိုရင် ပြန်သုံးခွင့် မရှိ)")
    else:
        why.append("ကိုယ်ပိုင် ဖိုင်: footage ကို ကိုယ်တိုင် ပိုင်ခွင့်/ခွင့်ပြုချက် ရှိမှ တင်ပါ")
    score += 1
    why.append("video ပုံရိပ်အားလုံးက မူရင်း footage ကနေ ဖြတ်ထားတာ — Content ID က ပုံကိုပါ ဖမ်းတယ်")
    if orig_audio:
        score += 1
        why.append("မူရင်း music/SFX ကို နောက်ခံအဖြစ် သုံးထားတယ် — Content ID က အသံကိုပါ ဖမ်းတယ် (ဆက်တင်မှာ မူရင်းအသံ ပိတ်ပါ)")
    elif "background" in log:
        why.append("မူရင်း နောက်ခံအသံ မသုံးဘူး (ကောင်းတယ်)")
    return ("high" if score >= 3 else "medium" if score == 2 else "low"), why

def source_credit(d):
    """Attribution line for a CC-BY source (the licence requires it)."""
    i = source_license(d)
    lic = (i.get("license") or "").lower()
    if not ("creativecommons.org/licenses/by" in lic or "creative commons attribution" in lic) or "-nd" in lic:
        return ""
    return f'🎬 Source: "{i.get("title", "")}"' + (f" by {i['uploader']}" if i.get("uploader") else "") + \
           f"\n{i.get('url', '')}\nLicensed under Creative Commons: {i['license']}"

def check_youtube(d):
    """Ask the API what YouTube thinks of the newest uploaded video. A claim itself is only visible in YouTube Studio."""
    import requests
    ups = (_json(os.path.join(d, "published.json")) or {}).get("youtube") or []
    if not ups:
        fail("ဒီ video ကို YouTube မှာ မတင်ရသေးပါ")
    vid = ups[-1]["url"].rsplit("/", 1)[-1]
    r = requests.get("https://www.googleapis.com/youtube/v3/videos", headers={"Authorization": f"Bearer {_yt_access()}"},
                     params={"part": "status,contentDetails,processingDetails", "id": vid}, timeout=30)
    if r.status_code == 403:
        fail("YouTube ကို မေးခွင့် မရသေးပါ — `.venv/bin/python publish.py auth youtube` ကို တစ်ခါပြန် run (read permission ထပ်ထည့်ရမယ်)")
    items = r.json().get("items") or []
    if not items:
        return {"url": ups[-1]["url"], "verdict": "gone", "notes": ["video ကို YouTube က ဖျက်/ဖယ်ထားတယ် (သို့) မတွေ့တော့ဘူး"]}
    it = items[0]
    st, cd, pr = it.get("status", {}), it.get("contentDetails", {}), it.get("processingDetails", {})
    notes, bad = [], False
    if st.get("uploadStatus") == "rejected":
        bad = True
        notes.append(f"YouTube က ပယ်ချထားတယ်: {st.get('rejectionReason', '?')}")
    rr = cd.get("regionRestriction")
    if rr and (rr.get("blocked") or rr.get("allowed") is not None):
        bad = True
        notes.append(f"နိုင်ငံအလိုက် ပိတ်ထားတယ်: {rr}")
    if pr.get("processingStatus") not in (None, "succeeded"):
        notes.append(f"YouTube က မပြီးသေးဘူး ({pr.get('processingStatus')}) — ခဏနေမှ ပြန်စစ်ပါ")
    if not bad and not notes:
        notes.append("API အရ ပြဿနာ မတွေ့ဘူး — ဒါပေမယ့် Content ID claim ကို API က မပြဘူး။ YouTube Studio > Content > video > Restrictions မှာ အတည်ပြုပါ (claim က processing ပြီး မိနစ်/နာရီအနည်းငယ်ကြာမှ ပေါ်တတ်တယ်)")
    return {"url": ups[-1]["url"], "verdict": "bad" if bad else "ok", "notes": notes}

def make_public(d):
    """Switch the last uploaded YouTube video to public, only if the API check shows no problem."""
    import requests
    res = check_youtube(d)
    if res["verdict"] != "ok":
        fail("Public မပြောင်းပါ: " + "; ".join(res["notes"]))
    vid = res["url"].rsplit("/", 1)[-1]
    r = requests.put("https://www.googleapis.com/youtube/v3/videos", params={"part": "status"},
                     headers={"Authorization": f"Bearer {_yt_access()}"},
                     json={"id": vid, "status": {"privacyStatus": "public", "selfDeclaredMadeForKids": False, "embeddable": True}}, timeout=30)
    if r.status_code == 403:
        fail("ခွင့်ပြုချက် မလုံလောက်သေးပါ — `.venv/bin/python publish.py auth youtube` ကို တစ်ခါပြန် run ပါ")
    if r.status_code != 200:
        fail(f"YouTube refused: {r.text[:300]}")
    return {"url": res["url"], "privacy": "public"}

# ---------- main ----------
def record(d, platform, res):
    p = os.path.join(d, "published.json")
    log = _json(p) or {}
    log.setdefault(platform, []).append({**res, "at": time.strftime("%Y-%m-%d %H:%M")})
    json.dump(log, open(p, "w"), indent=1)

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["describe", "auth", "authurl", "authcode", "device",
                                    "upload", "status", "risk", "check", "public", "whoami"])
    ap.add_argument("a", nargs="?")
    ap.add_argument("b", nargs="?")
    ap.add_argument("--privacy", choices=["private", "unlisted", "public"], default="private")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--expires", type=int, default=1800, help="device poll: seconds the code stays valid")
    ap.add_argument("--scope", choices=["full", "upload"], default="full",
                    help="device start: how much the consent screen asks for")
    ap.add_argument("--publish-at", default="", help="upload: RFC3339 UTC time to go public, e.g. 2026-12-16T12:00:00Z")
    args = ap.parse_args()
    if args.cmd == "status":
        for p in PLATFORMS:
            say(f"{p}: {configured(p)}")
    elif args.cmd == "risk":
        lv, why = risk_check(args.a)
        say(f"LEVEL {lv}")
        for w in why:
            say(f"WHY {w}")
    elif args.cmd == "public":
        res = make_public(args.a)
        record(args.a, "youtube", res)
        say(f"URL {res['url']}")
    elif args.cmd == "check":
        res = check_youtube(args.a)
        say(f"URL {res['url']}")
        say(f"VERDICT {res['verdict']}")
        for n in res["notes"]:
            say(f"NOTE {n}")
    elif args.cmd == "describe":
        info = describe(args.a, args.force)
        say(info["title"] + "\n\n" + info["description"])
    elif args.cmd == "auth":
        {"youtube": auth_youtube, "tiktok": auth_tiktok}.get(args.a, lambda: fail("youtube or tiktok"))()
    elif args.cmd == "authurl":
        auth_url_youtube() if args.a == "youtube" else fail("authurl youtube")
    elif args.cmd == "whoami":
        whoami()
    elif args.cmd == "device":
        device_start(args.scope) if args.a == "start" else device_poll(
            args.b or fail("device poll <code>"), expires=args.expires)
    elif args.cmd == "authcode":
        auth_paste_youtube(args.b or "") if args.a == "youtube" else fail("authcode youtube <code>")
    else:
        if args.a not in PLATFORMS or not args.b or not os.path.isdir(args.b):
            fail("usage: publish.py upload youtube|tiktok JOBDIR --privacy ...")
        res = (upload_youtube(args.b, args.privacy, args.publish_at) if args.a == "youtube"
               else upload_tiktok(args.b, args.privacy))
        record(args.b, args.a, res)
        say(f"URL {res['url']}")
        say(f"PRIVACY {res['privacy']}")

if __name__ == "__main__":
    main()
