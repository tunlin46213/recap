#!/usr/bin/env python3
"""What a country is watching, and when the videos that do well there were posted.

    trends.py --lang km              everything, as JSON
    trends.py --lang km --best       just the posting times

Two sources, and they are not equally useful. YouTube's most-popular chart for a region is films
the audience is actually watching this week, by name. Google's daily search trends are whatever the
country is googling, which is usually a football result or an outage, and only occasionally a film.

The posting times are measured, not assumed: take the videos on the region's film chart, read the
hour each was published in local time, and count. That is not the same as when viewers are online -
YouTube keeps that to Studio - but it is what the channels winning that chart actually do.
"""
import argparse, collections, datetime, json, os, subprocess, sys
import xml.etree.ElementTree as ET

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
RSS_NS = {"ht": "https://trends.google.com/trending/rss"}
# geo and the audience's own clock, per recap language. Myanmar is not one of YouTube's 111
# chart regions, so "my" gets the search trends and no chart.
MARKETS = {"km": {"geo": "KH", "utc": 7.0, "chart": True, "name": "Cambodia"},
           "my": {"geo": "MM", "utc": 6.5, "chart": False, "name": "Myanmar"},
           "en": {"geo": "US", "utc": -5.0, "chart": True, "name": "United States"}}
# Fallback when there is no chart to measure: evening, which is when people watch films.
DEFAULT_HOURS = [19, 20, 18, 21]


def chart(geo, pages=3):
    """Up to 150 videos from a region's Film & Animation chart, most popular first."""
    import publish, requests
    h = {"Authorization": f"Bearer {publish._yt_access()}"}
    out, tok = [], None
    for _ in range(pages):
        p = {"part": "snippet,statistics", "chart": "mostPopular", "regionCode": geo,
             "videoCategoryId": "1", "maxResults": 50}
        if tok:
            p["pageToken"] = tok
        j = requests.get("https://www.googleapis.com/youtube/v3/videos",
                         headers=h, params=p, timeout=30).json()
        if "error" in j:
            raise RuntimeError(str(j["error"].get("message", j["error"]))[:200])
        out += j.get("items", [])
        tok = j.get("nextPageToken")
        if not tok:
            break
    return out


def posting_times(items, utc_offset):
    """Which local hours and weekdays the chart's videos were published in."""
    tz = datetime.timezone(datetime.timedelta(hours=utc_offset))
    hrs, wd = collections.Counter(), collections.Counter()
    for v in items:
        t = datetime.datetime.fromisoformat(
            v["snippet"]["publishedAt"].replace("Z", "+00:00")).astimezone(tz)
        hrs[t.hour] += 1
        wd[t.strftime("%a")] += 1
    return hrs, wd


def google_trends(geo):
    xml = subprocess.run(["curl", "-s", "--max-time", "25", "-A", "Mozilla/5.0",
                          f"https://trends.google.com/trending/rss?geo={geo}"],
                         capture_output=True, text=True).stdout
    try:
        items = ET.fromstring(xml).find("channel").findall("item")
    except Exception:
        return []
    return [{"term": it.findtext("title", ""),
             "traffic": it.findtext("ht:approx_traffic", "", RSS_NS),
             "headline": next((n.findtext("ht:news_item_title", "", RSS_NS)
                               for n in it.findall("ht:news_item", RSS_NS)), "")}
            for it in items]


def report(lang, top=6, searches=True):
    mk = MARKETS.get(lang) or MARKETS["en"]
    out = {"lang": lang, "geo": mk["geo"], "market": mk["name"], "utc": mk["utc"],
           "watching": [], "searching": google_trends(mk["geo"]) if searches else [],
           "hours": [], "weekdays": [], "sampled": 0, "measured": False}
    if mk["chart"]:
        try:
            items = chart(mk["geo"])
        except Exception as e:
            print(f"chart unavailable: {e}", file=sys.stderr)
            items = []
        out["watching"] = [{"title": v["snippet"]["title"], "channel": v["snippet"]["channelTitle"],
                            "views": int(v.get("statistics", {}).get("viewCount", 0)),
                            "url": f"https://www.youtube.com/watch?v={v['id']}"}
                           for v in items[:top]]
        if items:
            hrs, wd = posting_times(items, mk["utc"])
            out.update(sampled=len(items), measured=True,
                       hours=[{"hour": h, "n": n} for h, n in hrs.most_common()],
                       weekdays=[{"day": d, "n": n} for d, n in wd.most_common()])
    if not out["hours"]:
        out["hours"] = [{"hour": h, "n": 0} for h in DEFAULT_HOURS]
    return out


def best_hours(lang, k=4):
    """The k local hours to aim for, and whether that came from data or from a default."""
    r = report(lang, top=0, searches=False)
    return [h["hour"] for h in r["hours"][:k]], r["measured"], r["sampled"], r["utc"]


def main():
    ap = argparse.ArgumentParser(description="What a market is watching, and when winners post")
    ap.add_argument("--lang", default="km", choices=sorted(MARKETS))
    ap.add_argument("--best", action="store_true", help="print only the posting hours")
    a = ap.parse_args()
    if a.best:
        hrs, measured, n, utc = best_hours(a.lang)
        print(json.dumps({"hours": hrs, "measured": measured, "sampled": n, "utc": utc}))
    else:
        print(json.dumps(report(a.lang), ensure_ascii=False))


if __name__ == "__main__":
    main()
