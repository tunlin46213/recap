#!/usr/bin/env python3
"""Find films that are safe to recap, newest-looking first.

    scout.py --q "thriller" --n 5            both sources
    scout.py --where youtube --q horror      Creative Commons on YouTube
    scout.py --where archive --q noir        public domain on archive.org
    scout.py --seen URL                      remember a source as used, so it stops being suggested

Nothing here can tell you a film is safe. archive.org's public-domain collections are curated and
the licence travels with the item, so those are as close to certain as this gets. A YouTube video
marked Creative Commons was marked that way by whoever uploaded it, and a pirated upload can carry
the mark just as easily as a studio's own - the channel is the thing to look at, which is why it is
printed next to every result.
"""
import argparse, json, os, re, sys, urllib.parse, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
SEEN = os.path.join(HERE, ".scout_seen.json")
# A recap is at most 12 minutes and tracks its source, so a 20-minute film yields a 19-minute
# recap and a 3-minute one yields nothing worth watching. Watch hours are views times minutes.
MIN_SECS = 40 * 60
ARCHIVE_SEARCH = "https://archive.org/advancedsearch.php"
# archive.org collections whose whole point is that the films in them are out of copyright
PD_COLLECTIONS = "feature_films OR film_noir OR silent_films OR classic_tv OR SciFi_Horror"


def seen():
    try:
        return set(json.load(open(SEEN)))
    except Exception:
        return set()


def mark_seen(url):
    s = seen()
    s.add(url.strip())
    json.dump(sorted(s), open(SEEN, "w"))


def _iso_secs(d):
    m = re.fullmatch(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", d or "")
    if not m:
        return 0
    dd, h, mi, s = (int(x or 0) for x in m.groups())
    return dd * 86400 + h * 3600 + mi * 60 + s


def youtube_cc(q, n, after="2015-01-01T00:00:00Z"):
    """Long videos marked Creative Commons, most-viewed first. Needs the stored YouTube token."""
    import publish, requests
    tok = publish._yt_access()
    h = {"Authorization": f"Bearer {tok}"}
    r = requests.get("https://www.googleapis.com/youtube/v3/search", headers=h, timeout=30,
                     params={"part": "snippet", "type": "video", "videoLicense": "creativeCommon",
                             "videoDuration": "long", "order": "viewCount", "maxResults": min(n * 4, 50),
                             "q": q, "publishedAfter": after})
    items = (r.json() or {}).get("items") or []
    if not items:
        return []
    ids = ",".join(i["id"]["videoId"] for i in items)
    r2 = requests.get("https://www.googleapis.com/youtube/v3/videos", headers=h, timeout=30,
                      params={"part": "snippet,contentDetails,statistics", "id": ids})
    out = []
    for v in (r2.json() or {}).get("items") or []:
        s, st = v["snippet"], v.get("statistics", {})
        secs = _iso_secs(v["contentDetails"]["duration"])
        if secs < MIN_SECS:                     # a recap needs a film, not a trailer
            continue
        out.append({"url": f"https://www.youtube.com/watch?v={v['id']}", "title": s["title"],
                    "channel": s["channelTitle"], "secs": secs, "views": int(st.get("viewCount", 0)),
                    "thumb": (s.get("thumbnails", {}).get("high") or {}).get("url", ""),
                    "year": s["publishedAt"][:4], "licence": "YouTube Creative Commons",
                    "risk": "🟡", "why": "တင်သူက CC လို့ မှတ်ထားတာ — channel က တကယ့် studio ဟုတ်မဟုတ် ကြည့်ပါ"})
    return out[:n]


def runtime(ident):
    """Length of an archive.org item, from the longest video file it holds."""
    try:
        j = json.load(urllib.request.urlopen(f"https://archive.org/metadata/{ident}/files", timeout=25))
    except Exception:
        return 0
    best = 0
    for f in j.get("result", j if isinstance(j, list) else []):
        if not str(f.get("name", "")).lower().endswith((".mp4", ".mkv", ".avi", ".ogv", ".webm")):
            continue
        t = str(f.get("length", "") or "")
        if ":" in t:
            parts = [float(x) for x in t.split(":")]
            secs = sum(v * 60 ** i for i, v in enumerate(reversed(parts)))
        else:
            try:
                secs = float(t)
            except ValueError:
                secs = 0
        best = max(best, int(secs))
    return best

def archive_pd(q, n):
    """Public-domain features on archive.org, most-downloaded first."""
    query = f'({PD_COLLECTIONS}) AND mediatype:(movies)' + (f' AND ({q})' if q else "")
    url = (ARCHIVE_SEARCH + "?" + urllib.parse.urlencode(
        {"q": query, "rows": str(n * 3), "page": "1", "output": "json", "sort[]": "downloads desc"})
        + "".join(f"&fl[]={f}" for f in ("identifier", "title", "year", "downloads", "licenseurl", "description")))
    try:
        j = json.load(urllib.request.urlopen(url, timeout=40))
    except Exception as e:
        print(f"archive.org search failed: {e}", file=sys.stderr)
        return []
    out = []
    for d in j.get("response", {}).get("docs", []):
        ident = d.get("identifier")
        if not ident:
            continue
        secs = runtime(ident)
        if secs and secs < MIN_SECS:            # same rule as YouTube: a feature, not a short
            continue
        out.append({"url": f"https://archive.org/details/{ident}", "title": str(d.get("title", ident))[:120],
                    "channel": "archive.org", "secs": secs, "views": int(d.get("downloads", 0) or 0),
                    "thumb": f"https://archive.org/services/img/{ident}",
                    "year": str(d.get("year", "") or ""), "licence": d.get("licenseurl", "public domain"),
                    "risk": "🟢", "why": "Public domain စုစည်းမှုထဲက — licence က item နဲ့ တွဲပါလာတယ်"})
    return out[:n]


def scout(q, n, where):
    have, out = seen(), []
    if where in ("both", "youtube"):
        try:
            out += youtube_cc(q, n)
        except Exception as e:
            print(f"youtube search failed: {e}", file=sys.stderr)
    if where in ("both", "archive"):
        out += archive_pd(q, n)
    out = [c for c in out if c["url"] not in have]
    green = sorted([c for c in out if c["risk"] == "🟢"], key=lambda c: -c["views"])
    amber = sorted([c for c in out if c["risk"] != "🟢"], key=lambda c: -c["views"])
    # Half of each: all public domain would be nothing but silent films, all Creative Commons
    # would be nothing anyone has checked.
    half = (n + 1) // 2
    picked = green[:half] + amber[:n - len(green[:half])]
    return (picked + green[half:] + amber[n - len(green[:half]):])[:n]


def main():
    ap = argparse.ArgumentParser(description="Find films that are safe to recap")
    ap.add_argument("--q", default="full movie", help="what to look for")
    ap.add_argument("--n", type=int, default=5)
    ap.add_argument("--where", choices=["both", "youtube", "archive"], default="both")
    ap.add_argument("--seen", help="mark this url as used and exit")
    a = ap.parse_args()
    if a.seen:
        mark_seen(a.seen)
        return
    print(json.dumps(scout(a.q, a.n, a.where), ensure_ascii=False))


if __name__ == "__main__":
    main()
