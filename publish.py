#!/usr/bin/env python3
"""Publish a finished recap job to YouTube / TikTok, with an AI-written Burmese description.

usage:
  publish.py describe JOBDIR [--force]          writes JOBDIR/publish.json (title, description, hashtags, tiktok caption)
  publish.py auth youtube|tiktok                one-time browser login (needs .youtube_client.json / .tiktok_client.json)
  publish.py upload youtube|tiktok JOBDIR --privacy private|unlisted|public
  publish.py status                             which platforms are connected

Setup files (never committed anywhere, chmod 600):
  .youtube_client.json   OAuth client JSON of type "Desktop app" (Google Cloud console -> YouTube Data API v3)
  .tiktok_client.json    {"client_key": "...", "client_secret": "..."} from developers.tiktok.com (Content Posting API)
"""
import argparse, base64, hashlib, json, os, re, secrets, subprocess, sys, threading, time
import urllib.parse, webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
YT_CLIENT, YT_TOKEN = (os.path.join(HERE, f) for f in (".youtube_client.json", ".youtube_token.json"))
TT_CLIENT, TT_TOKEN = (os.path.join(HERE, f) for f in (".tiktok_client.json", ".tiktok_token.json"))
TT_PORT = 8765                                  # register http://localhost:8765/callback as the TikTok redirect URI
PLATFORMS = {"youtube": "YouTube", "tiktok": "TikTok"}
BASE_TAGS = ["#Recap", "#MovieRecap", "#မြန်မာဇာတ်လမ်းအကျဉ်း", "#ရုပ်ရှင်ဇာတ်လမ်း"]
CTA = "👍 Like · 🔔 Subscribe လုပ်ထားခဲ့ပါဦး — ဇာတ်လမ်းအသစ်တွေ ဆက်တိုက်လာမယ်။"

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

def assemble(info):
    tags = " ".join(list(dict.fromkeys(info.get("hashtags", []) + BASE_TAGS))[:8])
    parts = [info.get("hook", ""), info.get("summary", ""), CTA, tags, info.get("credit", "")]
    return "\n\n".join(p.strip() for p in parts if p and p.strip())

def music_credit(d):
    """CC-BY attribution for the music bed (the licence requires it in the description)."""
    t = _read(d, "music.txt").strip()
    if not t:
        return ""
    return "🎵 " + t + ("\nLicensed under Creative Commons: By Attribution 4.0\nhttp://creativecommons.org/licenses/by/4.0/"
                       if "MacLeod" in t else "")

def tiktok_caption(info):
    tags = " ".join((info.get("hashtags", []) + BASE_TAGS)[:5])
    return f"{info.get('hook', info.get('title', ''))}\n{tags}".strip()[:300]

def describe(d, force=False):
    """AI-written, spoiler-light Burmese description that makes people want to watch. Cached in publish.json."""
    path = os.path.join(d, "publish.json")
    if os.path.exists(path) and not force:
        return _json(path)
    sys.path.insert(0, HERE)
    import recap
    title = _read(d, "title.txt").splitlines()[0] if _read(d, "title.txt") else "Burmese recap"
    script, story = _read(d, "recap.txt", 6000), _read(d, "story_en.txt", 3500)
    prompt = (
        "You write the YouTube/TikTok description of a Burmese movie-recap video. Viewers have NOT seen the film.\n"
        f"Video title: {title}\n\nBurmese narration script:\n{script}\n\nEnglish story notes (for facts):\n{story}\n\n"
        "Write in everyday spoken Burmese, exciting, like a friend teasing a story. Use ONLY facts from the text above - never invent.\n"
        "Return JSON only:\n"
        '{"title": "catchy Burmese video title, max 70 characters, curiosity-gap, no clickbait lies",\n'
        ' "hook": "ONE gripping line (max 90 characters) shown first in search results - a shocking moment or a sharp question",\n'
        ' "summary": "4-6 short Burmese sentences: who the hero is, what he/she is up against, what is at stake, and the turn that makes '
        'you need to know what happens. DO NOT reveal the ending or who wins; stop on a cliffhanger question.",\n'
        ' "hashtags": ["5-6 hashtags starting with #, mix Burmese + English, relevant to this film\'s genre/setting"]}')
    out = recap.gemini_text(prompt, d, "describe", json_out=True, temperature=0.8)
    info = None
    try:
        info = json.loads(re.search(r"\{.*\}", out or "", re.S).group(0))
        info = {k: v for k, v in info.items() if v}
        if not (info.get("hook") and info.get("summary")):
            info = None
    except Exception:
        info = None
    if not info:                                     # no Gemini: first sentences of the script
        sents = [s.strip() for s in re.split(r"(?<=။)", script) if s.strip()]
        info = {"title": title, "hook": sents[0][:90] if sents else title, "summary": " ".join(sents[1:5]), "hashtags": []}
    info["title"] = str(info.get("title") or title)[:100]
    if isinstance(info.get("hashtags"), str):
        info["hashtags"] = info["hashtags"].split()
    info["hashtags"] = [("#" + h.lstrip("#")) for h in info.get("hashtags", []) if isinstance(h, str) and h.strip()][:6]
    info["credit"] = music_credit(d)
    info["description"] = assemble(info)
    info["tiktok_caption"] = tiktok_caption(info)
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
def _yt_client():
    j = _json(YT_CLIENT)
    c = (j or {}).get("installed") or (j or {}).get("web")
    if not c:
        fail(f"{os.path.basename(YT_CLIENT)} missing or not an OAuth client JSON (type 'Desktop app')")
    return c

def auth_youtube():
    import requests
    c = _yt_client()
    srv, got = _wait_redirect(0)
    redirect = f"http://127.0.0.1:{srv.server_address[1]}"
    url = c["auth_uri"] + "?" + urllib.parse.urlencode({
        "client_id": c["client_id"], "redirect_uri": redirect, "response_type": "code", "access_type": "offline",
        "prompt": "consent", "scope": "https://www.googleapis.com/auth/youtube.upload"})
    say("Open this URL and approve (browser should open by itself):\n" + url)
    webbrowser.open(url)
    code = _serve_until(srv, got).get("code") or fail(f"no code returned: {got}")
    r = requests.post(c["token_uri"], data={"code": code, "client_id": c["client_id"], "client_secret": c["client_secret"],
                                            "redirect_uri": redirect, "grant_type": "authorization_code"}, timeout=30)
    j = r.json()
    if "refresh_token" not in j:
        fail(f"Google did not return a refresh token: {j}")
    _save_token(YT_TOKEN, {"refresh_token": j["refresh_token"]})
    say("YouTube connected.")

def _yt_access():
    import requests
    c, t = _yt_client(), _json(YT_TOKEN)
    if not t:
        fail("YouTube not logged in - run: .venv/bin/python publish.py auth youtube")
    r = requests.post(c["token_uri"], data={"client_id": c["client_id"], "client_secret": c["client_secret"],
                                            "refresh_token": t["refresh_token"], "grant_type": "refresh_token"}, timeout=30)
    if r.status_code != 200:
        fail(f"YouTube token refresh failed: {r.text[:300]} (run publish.py auth youtube again)")
    return r.json()["access_token"]

def _clean(s, n):
    return re.sub(r"[<>]", "", s).strip()[:n]

def upload_youtube(d, privacy):
    import requests
    info, vid = load_info(d), video_file(d)
    if not vid:
        fail("no video file in job dir")
    tok = _yt_access()
    size = os.path.getsize(vid)
    tags = [h.lstrip("#") for h in info.get("hashtags", []) + BASE_TAGS]
    meta = {"snippet": {"title": _clean(info["title"], 100), "description": _clean(info["description"], 4900),
                        "tags": tags[:15], "categoryId": "24", "defaultLanguage": "my", "defaultAudioLanguage": "my"},
            "status": {"privacyStatus": privacy, "selfDeclaredMadeForKids": False, "embeddable": True}}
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

# ---------- main ----------
def record(d, platform, res):
    p = os.path.join(d, "published.json")
    log = _json(p) or {}
    log.setdefault(platform, []).append({**res, "at": time.strftime("%Y-%m-%d %H:%M")})
    json.dump(log, open(p, "w"), indent=1)

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["describe", "auth", "upload", "status"])
    ap.add_argument("a", nargs="?")
    ap.add_argument("b", nargs="?")
    ap.add_argument("--privacy", choices=["private", "unlisted", "public"], default="private")
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()
    if args.cmd == "status":
        for p in PLATFORMS:
            say(f"{p}: {configured(p)}")
    elif args.cmd == "describe":
        info = describe(args.a, args.force)
        say(info["title"] + "\n\n" + info["description"])
    elif args.cmd == "auth":
        {"youtube": auth_youtube, "tiktok": auth_tiktok}.get(args.a, lambda: fail("youtube or tiktok"))()
    else:
        if args.a not in PLATFORMS or not args.b or not os.path.isdir(args.b):
            fail("usage: publish.py upload youtube|tiktok JOBDIR --privacy ...")
        res = (upload_youtube if args.a == "youtube" else upload_tiktok)(args.b, args.privacy)
        record(args.b, args.a, res)
        say(f"URL {res['url']}")
        say(f"PRIVACY {res['privacy']}")

if __name__ == "__main__":
    main()
