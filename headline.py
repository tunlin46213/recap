"""Thumbnail headline written by two different AI models that critique each other:
Claude Haiku 5.5 (FreeModel) and Gemini flash (Google). Three rounds - propose, cross-critique + rewrite,
audit the shortlist for spoken-Burmese naturalness, story grounding and hook - weak ones are dropped. The whole discussion is saved to thumb_debate.txt.

usage (library): headline.debate(script_my, story_en, title, names, workdir) -> ranked list of "line1 | line2 | line3"
(best first, up to TOP options for the admin to choose from)
"""
import json, os, re, urllib.request, urllib.error
from concurrent.futures import ThreadPoolExecutor

import recap
from recap import log, fm_chat, gemini_keys

TOP = 5  # 2 loglines (market-proven) + 3 punchy
GEMINI_MODELS = ["gemini-flash-latest", "gemini-3.8-flash", "gemini-3.5-flash",
                 "gemini-3-flash-preview", "gemini-2.5-flash"]
A_NAME, B_NAME = "Claude Haiku 5.5", "Gemini Flash"

RULES = (
    "Thumbnail headline rules (Burmese). Two accepted styles, both EXACTLY 2 lines separated by ' | ':\n"
    "STYLE LOGLINE (the proven top performer for Burmese movie-recap channels, 800K-1M views): one natural spoken "
    "sentence split in two. Line 1 = a LOWLY / ordinary / hidden-identity role doing something (up to ~22 chars); "
    "line 2 (gold) = the shocking secret, fate or reversal (up to ~22 chars). Role-based, no names. Typical endings: "
    "'...တဲ့အခါ', '...ဖြစ်နေတယ်', '...ခဲ့တယ်'. Contrast formulas: humble role -> extreme power; victim -> avenger; "
    "disguise -> true identity; ordinary person -> impossible stakes. Put a concrete number/amount/years in it when the "
    "story has one (e.g. ၇နှစ်ကြာ, ဒေါ်လာ ၃၀ သန်း). A LOGLINE must contain BOTH a lowly/hidden role AND a secret, "
    "hidden power or reversal - a plain event ('X saves Y') is not enough. Copy numbers exactly from the English retelling; "
    "put a real number in at least 2 loglines when the story has one, never invent one.\n"
    "FAMILY WORDS: never use a relationship word (daughter, son, sister, wife, father, brother, master...) unless the "
    "story states that exact relationship; otherwise say 'ကလေးမလေး', 'ကောင်လေး', 'မိန်းကလေး', 'အဘိုးကြီး' etc.\n"
    "STYLE PUNCH: very short and sharp, max 14 chars per line (2-3 words): a shock claim, a forbidden choice, a bold "
    "dialogue line, a threat or a countdown. Line 2 is the punch (gold).\n"
    "- MEANING (hard rule): the two lines together must state ONE specific thing a stranger can picture - who, and what "
    "happens to them. A reader who never saw the film must understand what is being promised. Banned: content-free "
    "teases that promise nothing ('ဆန်းတာကြည့်ချင်လား', 'ဘာဖြစ်မလဲ ထင်လဲ', 'မယုံရင် ကြည့်'), and a line that is only an "
    "object or a body part with no consequence ('အဘိုးကြီးရဲ့ အပြာတုတ်'). Name the stake, not the curiosity.\n"
    "For both: never split one phrase across the two lines.\n"
    "- It must sound like NATURAL SPOKEN Burmese that a real Myanmar teen or adult says or types on Facebook/TikTok "
    "- never translated-sounding, never textbook or literary Burmese, no odd verbs (e.g. do not use စား for 'kill'). "
    "If you are not sure a phrase is idiomatic, choose simpler everyday words.\n"
    "- At first sight it must make the viewer NEED to open the video: an open loop built from the highest stake in "
    "this story (death, betrayal, a forbidden choice, a deadline, a hidden truth, a price someone must pay). "
    "Emotion first, plot second.\n"
    "- Grounded: every claim must be something that really happens in THIS story (see the script and the English "
    "retelling). Never invent facts. Never reveal the ending.\n"
    "- Use roles (the boxer, the princess, the servant, the boss's son), not character names, unless the name is the hook.\n"
    "- No emoji, quotes, hashtags.\n")

PICKS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "thumb_picks.jsonl")

def record_pick(title):
    """Remember a headline the admin chose (or typed) so later debates can imitate that taste."""
    t = " | ".join(x.strip() for x in title.split("|"))
    if not _fits(t):
        return
    with open(PICKS, "a", encoding="utf-8") as f:
        f.write(json.dumps({"t": t}, ensure_ascii=False) + "\n")

def _picks(n=5):
    try:
        rows = [json.loads(x)["t"] for x in open(PICKS, encoding="utf-8") if x.strip()]
    except Exception:
        return []
    return list(dict.fromkeys(rows[::-1]))[:n]

def gemini_chat(prompt, temperature=0.8, max_tokens=12000, models=None):
    """One Gemini text call; rotates over the keys when one is rate limited."""
    body = json.dumps({"contents": [{"parts": [{"text": prompt}]}],
                       "generationConfig": {"temperature": temperature, "maxOutputTokens": max_tokens,
                                            "responseMimeType": "application/json"}}).encode()
    last = ""
    for model in (models or GEMINI_MODELS):
        for key in gemini_keys():
            req = urllib.request.Request(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}",
                body, {"Content-Type": "application/json"})
            try:
                j = json.load(urllib.request.urlopen(req, timeout=120))
                recap.gemini_count(key, model)
                return "".join(p.get("text", "") for p in j["candidates"][0]["content"]["parts"])
            except urllib.error.HTTPError as e:
                last = f"{model} HTTP {e.code}"
            except Exception as e:
                last = f"{model} {e}"
    raise RuntimeError("gemini unavailable: " + last)

def claude_chat(prompt, workdir, tag, temperature=0.8):
    try:
        return fm_chat([{"role": "user", "content": prompt}], workdir, tag, max_tokens=3000,
                       temperature=temperature, max_rounds=1)
    except SystemExit as e:                                  # FreeModel quota out: Gemini Pro takes the second seat
        global A_NAME
        A_NAME = "Gemini 3 Flash (stand-in for Claude)"
        log(f"freemodel unavailable ({e}) - another Gemini model replaces Claude in the debate")
        return gemini_chat(prompt, temperature, models=["gemini-3-flash-preview", "gemini-3.5-flash", "gemini-2.5-flash"])

def _json(text):
    return json.loads(re.search(r"[\{\[].*[\}\]]", text, re.S).group(0))

def _fits(c):
    ls = [x.strip() for x in c.split("|")]
    return len(ls) == 2 and all(2 <= len(x) <= 30 for x in ls)

def _ask(model, prompt, workdir, tag, temp=0.8):
    """Raw answer that already contains parseable JSON (one retry otherwise)."""
    for attempt in range(2):
        out = claude_chat(prompt, workdir, f"{tag}_{attempt}", temp) if model == "A" else gemini_chat(prompt, temp)
        try:
            _json(out)
            return out
        except Exception:
            continue
    raise RuntimeError("no JSON in answer: " + out[:120].replace("\n", " "))

def debate(script, story_en, title, names, workdir, out_path=None):
    picks = _picks()
    ctx = (RULES + ("Headlines the channel admin personally picked before (match this taste and rhythm, never copy them):\n" +
                    "\n".join(f"- {p}" for p in picks) + "\n" if picks else "") +
           ("Known character names: " + ", ".join(names) + "\n" if names else "") +
           f"\nWeak current title (do not reuse): {title}\n\nBurmese recap script:\n{script[:4500]}\n\n"
           f"English retelling (accurate plot, may contain names):\n{story_en[:3500]}\n")
    who = {"A": "Claude Haiku 5.5", "B": B_NAME}
    answered = {"A": 0, "B": 0}
    log: list = []
    def say(s):
        log.append(s.replace('Claude Haiku 5.5', A_NAME))

    # round 1: independent proposals (in parallel)
    p1 = ctx + ('\nYou are a YouTube thumbnail copywriter. Write 12 different headlines: 6 in STYLE LOGLINE '
                '(different contrast formulas) and 6 in STYLE PUNCH (angles: shocking claim, forbidden choice, '
                'hidden truth, deadly object, bold dialogue line, countdown). Spoken Burmese. '
                'Reply JSON only: {"headlines": ["l1 | l2", ...]}')
    props = {}
    with ThreadPoolExecutor(2) as ex:
        futs = {m: ex.submit(_ask, m, p1, workdir, f"hl_r1{m}", 0.95) for m in "AB"}
    for m, f in futs.items():
        try:
            props[m] = [c.strip().strip('"“”') for c in _json(f.result())["headlines"] if isinstance(c, str)]
        except Exception as e:
            props[m] = []
            say(f"[round 1] {who[m]} failed: {e}")
    for m in "AB":
        answered[m] += bool(props[m])
        say(f"[round 1] {who[m]} proposes:\n  " + "\n  ".join(props[m]))
    pool = [c for m in "AB" for c in props[m] if _fits(c)]
    if not pool:
        raise RuntimeError("no usable headline candidates")

    # round 2: each model critiques the other's list and rewrites the best ideas
    listing = lambda m: "\n".join(f"- {c}" for c in props[m])
    crit, revised = {}, {}
    def r2(m):
        o = "B" if m == "A" else "A"
        p = (ctx + f"\nYou are a ruthless growth editor. A colleague ({who[o]}) proposed these headlines:\n{listing(o)}\n"
             f"and you proposed:\n{listing(m)}\n\nCritique the colleague's list in 2-3 short English sentences "
             "(what is weak / what is strong), then write 5 NEW or improved headlines (at least 3 in STYLE LOGLINE) that beat everything above, "
             'borrowing the best idea of the colleague where it is good. Reply JSON only: '
             '{"critique": "...", "headlines": ["l1 | l2", ...5 items]}')
        return _json(_ask(m, p, workdir, f"hl_r2{m}", 0.8))
    with ThreadPoolExecutor(2) as ex:
        futs = {m: ex.submit(r2, m) for m in "AB"}
    for m, f in futs.items():
        try:
            j = f.result()
            crit[m] = j.get("critique", "")
            revised[m] = [c.strip().strip('"“”') for c in j["headlines"] if isinstance(c, str) and _fits(c)]
            answered[m] += 1
            say(f"[round 2] {who[m]} critique: {crit[m]}\n  rewrites:\n  " + "\n  ".join(revised[m]))
        except Exception as e:
            revised[m] = []
            say(f"[round 2] {who[m]} failed: {e}")
    keep = lambda m: [c for c in props[m] if _fits(c)][:3] + [c for c in props[m] if _fits(c)][-3:]
    short = list(dict.fromkeys(revised["A"] + revised["B"] + keep("A") + keep("B")))

    # round 3: both models audit EVERY finalist (spoken-Burmese naturalness, story grounding, hook), nothing weak survives
    ANGLES = "logline|shock|question|choice|dialogue|secret|countdown|threat"
    p3 = (ctx + "\nFinalists:\n" + "\n".join(f"{i}: {c}" for i, c in enumerate(short)) +
          "\n\nAudit EACH finalist strictly as a native Burmese speaker who also read the story. For each give: "
          '"natural" 1-10 (would a real person say/type this in everyday spoken Burmese? 10 = totally natural, '
          '<=6 = translated/odd/unidiomatic word choice or phrase broken across lines), '
          '"evidence" (quote or paraphrase in <=10 English words the exact story event this headline refers to; write "none" if there is no such event or the headline would mislead about what happens), "grounded" true/false (true ONLY if the evidence is a real event of this story, the headline does not misrepresent it, the ending is not revealed, and any relationship word (daughter, son, sister, wife...) is a relationship the story really states), '
          '"meaning" 1-10 (can a stranger who never saw the film picture ONE specific thing from these two lines - '
          'who it is and what happens? 10 = fully clear, <=6 = vague tease, a bare object, or words that only make sense '
          'if you already saw the film), '
          '"hook" 1-10 (does it make a stranger NEED to watch within 2 seconds?), '
          f'"angle" one of {ANGLES} (use logline for STYLE LOGLINE headlines). Be harsh, use the full range. Reply JSON only: '
          '{"audit": [{"i": 0, "natural": n, "evidence": "...", "grounded": true, "meaning": n, "hook": n, "angle": "..."}, ...]}')
    rec = [{"nat": [], "hook": [], "mean": [], "ok": []} for _ in short]
    angle = [""] * len(short)
    with ThreadPoolExecutor(2) as ex:
        futs = {m: ex.submit(lambda mm: _json(_ask(mm, p3, workdir, f"hl_r3{mm}", 0.0)), m) for m in "AB"}
    for m, f in futs.items():
        try:
            rows = f.result()["audit"]
            for r in rows:
                i = int(r["i"])
                if 0 <= i < len(short):
                    rec[i]["nat"].append(float(r["natural"])); rec[i]["hook"].append(float(r["hook"]))
                    rec[i]["mean"].append(float(r.get("meaning", r["natural"])))
                    rec[i]["ok"].append(bool(r["grounded"]) and str(r.get("evidence", "none")).strip().lower() not in ("", "none"))
                    if not angle[i] or m == "B":
                        angle[i] = str(r.get("angle", ""))
            answered[m] += 1
            say(f"[round 3] {who[m]} audit: " + ", ".join(
                f"{r['i']}=n{r['natural']}/m{r.get('meaning', '-')}/h{r['hook']}/{'ok' if r['grounded'] else 'NO'}" for r in rows))
        except Exception as e:
            say(f"[round 3] {who[m]} failed: {e}")
    MEANING_FLOOR = 7                                  # below this the viewer cannot tell what is promised
    def passes(r, nat_min):
        return (bool(r["nat"]) and min(r["nat"]) >= nat_min and all(r["ok"])
                and (not r["mean"] or min(r["mean"]) >= MEANING_FLOOR))
    score = [(sum(r["hook"]) / max(len(r["hook"]), 1)) + (min(r["nat"]) if r["nat"] else 0) * 0.5
             + (min(r["mean"]) if r["mean"] else 0) * 0.5 for r in rec]
    good = []
    for nat_min in (8, 7, 6):                          # relax only if too few survive
        good = [i for i in range(len(short)) if passes(rec[i], nat_min)]
        if len(good) >= 3:
            break
    if len(good) < 3:                                  # top up, but never with one nobody can picture
        rest = [i for i in range(len(short)) if i not in good
                and (not rec[i]["mean"] or min(rec[i]["mean"]) >= MEANING_FLOOR)]
        rest.sort(key=lambda i: (all(rec[i]["ok"]), score[i]), reverse=True)
        good += rest[:3 - len(good)]
    order = sorted(good, key=lambda i: -score[i])
    if len(order) > 3:                                 # one model pass merges headlines that tell the same idea
        pool_i = order[:14]
        pd = ("Headlines for ONE movie-recap thumbnail:\n" + "\n".join(f"{i}: {short[i]}" for i in pool_i) +
              "\n\nGroup headlines that express essentially the SAME idea, event or question, even if the words differ "
              "(e.g. 'learn or die' vs 'train or sacrifice'). Every index appears in exactly one group. "
              'Reply JSON only: {"groups": [[0, 3], [1], ...]}')
        try:
            groups = _json(_ask("B", pd, workdir, "hl_dedupe", 0.0))["groups"]
            drop = set()
            for g in groups:
                g = [int(x) for x in g if int(x) in pool_i]
                best = max(g, key=lambda i: score[i], default=None)
                drop |= {i for i in g if i != best}
            if drop and len(order) - len(drop) >= 3:
                say("[dedupe] same-meaning headlines dropped: " + " ; ".join(short[i] for i in sorted(drop)))
                order = [i for i in order if i not in drop]
        except Exception as e:
            say(f"[dedupe] skipped: {e}")
    import difflib
    def distinct(i, j):
        a, b = [x.strip() for x in short[i].split("|")], [x.strip() for x in short[j].split("|")]
        return not (set(a) & set(b)) and difflib.SequenceMatcher(None, short[i], short[j]).ratio() < 0.8
    ranked, seen = [], {"logline"}
    for i in [i for i in order if angle[i] == "logline"][:3]:       # the proven market style gets 3 slots
        if all(distinct(i, j) for j in ranked):
            ranked.append(i)
    asks = lambda: sum(angle[j] in ("question", "choice") for j in ranked)   # questions are ~4% of top videos: max 1
    for rnd in (0, 1, 2):                              # best of each angle; then the rest; then anything to reach 3
        for i in (order if rnd < 2 else sorted(range(len(short)), key=lambda i: -score[i])):
            if i in ranked or len(ranked) >= (TOP if rnd < 2 else 3):
                continue
            if rnd < 2 and angle[i] in ("question", "choice") and asks() >= 1:
                continue
            if rnd == 0 and angle[i] in seen:
                continue
            if rnd == 2 or all(distinct(i, j) for j in ranked):
                ranked.append(i); seen.add(angle[i])
    ranked.sort(key=lambda i: -score[i])
    tot = score
    say("[result] " + " ; ".join(f"{short[i]} ({tot[i]:.1f}, {angle[i]})" for i in ranked))
    silent = [who[m] for m in "AB" if not answered[m]]
    if silent:
        # the whole point is two models checking each other; say so when only one of them showed up
        warn = (f"only {who['B' if silent[0] == who['A'] else 'A']} wrote and audited these headlines - "
                f"{silent[0]} never answered (quota), so nothing cross-checked them")
        recap.log("headline: " + warn)
        say("[warning] " + warn)
    if out_path:
        open(out_path, "w", encoding="utf-8").write("\n\n".join(log) + "\n")
    recap.log("headline debate -> " + " ; ".join(short[i] for i in ranked) + "  [" + ", ".join(f"{i}={t:g}" for i, t in enumerate(tot)) + "]")
    return [short[i] for i in ranked]
