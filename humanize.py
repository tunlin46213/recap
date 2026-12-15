"""Human-writer layer for the Burmese narration.

1. style_block(): real human narration excerpts (style_bank/bank.jsonl, nearest to the story by embedding) plus the admin's
   past corrections (style_bank/script_edits.jsonl) -> goes into the script-writer prompts.
2. lint(): free rule check for literary / translated-sounding sentences.
3. polish(): lint + back-translation check (Gemini) -> the flagged sentences are rewritten by the best writer
   available (Claude through FreeModel when it has quota, otherwise Gemini), length-guarded.
4. record_edits(): learn from a script the admin corrected.

No `import recap` here (recap.py runs as __main__): the caller passes its own module as `rec`.
"""
import difflib, json, math, os, random, re, threading, urllib.error, urllib.request
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.abspath(__file__))
BANK = os.path.join(ROOT, "style_bank", "bank.jsonl")
EMB = os.path.join(ROOT, "style_bank", "emb.json")
EDITS = os.path.join(ROOT, "style_bank", "script_edits.jsonl")
EMBED_MODEL = "gemini-embedding-001"
CHECK_MODELS = ["gemini-flash-latest", "gemini-3.5-flash", "gemini-3-flash-preview"]
WRITE_MODELS = ["gemini-3.8-flash", "gemini-flash-latest", "gemini-3.5-flash"]
CLAUDE_DOWN = False
WRITERS = {"Claude": 0, "Gemini": 0}
# Output language, set by recap.py via set_lang(); defaults to Burmese.
LANG_NAME = "Burmese"
LANG_SPOKEN = "everyday spoken Burmese (no ᄁည်/၏/၌/မည်/သော/နှင့်/ထို/၍)"
LANG_END = "Every sentence ends with ။."
LANG_IS_MY = True
LANG_CODE = "my"

SCRIPT_RE = {"my": r"[\u1000-\u109F]", "km": r"[\u1780-\u17FF]", "en": r"[A-Za-z]"}
TERM = {"my": "။", "km": "។", "en": "."}

def set_lang(code, name, spoken, end):
    global LANG_NAME, LANG_SPOKEN, LANG_END, LANG_IS_MY, LANG_CODE
    LANG_NAME, LANG_SPOKEN, LANG_END, LANG_IS_MY = name, spoken, end, code == "my"
    LANG_CODE = code

def in_script(t):
    """True if the text is written in the output language's script (a rewrite that is not gets dropped)."""
    return bool(re.search(SCRIPT_RE.get(LANG_CODE, SCRIPT_RE["my"]), t))

def term(t):
    """End the sentence with the output language's full stop."""
    e = TERM.get(LANG_CODE, "။")
    return t if t.endswith(e) or (LANG_CODE == "en" and t[-1:] in ".!?") else t + e

def _sent_count(t):
    """How many sentences the text holds, in the output language's punctuation."""
    return len(re.findall(r"[။]" if LANG_IS_MY else (r"[។]" if LANG_CODE == "km" else r"[.!?]"), t))

# ---------- Gemini helpers ----------
def _post(url, body, timeout=120):
    req = urllib.request.Request(url, json.dumps(body).encode(), {"Content-Type": "application/json"})
    return json.load(urllib.request.urlopen(req, timeout=timeout))

def _count(key, model):
    """Record the call against the daily per-key quota recap.py tracks, so /quota is not a lie."""
    try:
        import recap
        recap.gemini_count(key, model)
    except Exception:
        pass

def gemini_json(prompt, keys, models, temperature=0.3):
    last = ""
    for model in models:
        for key in keys:
            try:
                j = _post(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}",
                          {"contents": [{"parts": [{"text": prompt}]}],
                           "generationConfig": {"temperature": temperature, "maxOutputTokens": 16000,
                                                "responseMimeType": "application/json"}}, 180)
                _count(key, model)
                txt = "".join(p.get("text", "") for p in j["candidates"][0]["content"]["parts"] if not p.get("thought"))
                return json.JSONDecoder().raw_decode(txt[min(i for i in (txt.find("{"), txt.find("[")) if i >= 0):])[0]
            except urllib.error.HTTPError as e:
                last = f"{model} HTTP {e.code}"
            except Exception as e:
                last = f"{model} {e}"
    raise RuntimeError("gemini unavailable: " + last)

def claude_json(prompt, rec, workdir, tag):
    """Claude (FreeModel) when it still has quota, else None."""
    global CLAUDE_DOWN
    if CLAUDE_DOWN:
        return None
    try:
        # a whole-script editor reply carries 8-15 rewritten sentences; 6000 tokens truncated it
        # every round, so Claude's answer was unparseable and Gemini did the work anyway
        out = rec.fm_chat([{"role": "user", "content": prompt}], workdir, tag, max_tokens=12000,
                          temperature=0.5, max_rounds=2)
        return json.JSONDecoder().raw_decode(out[min(i for i in (out.find("{"), out.find("[")) if i >= 0):])[0]
    except SystemExit as e:
        CLAUDE_DOWN = True
        rec.log(f"humanize: Claude unavailable ({e}) - Gemini writes the rewrites")
    except Exception as e:
        rec.log(f"humanize: Claude reply unusable ({e})")
    return None

# ---------- 1. style bank + admin edits ----------
def bank(lang=None):
    """Excerpts for one output language. Rows written before languages existed have no `lang`: they are Burmese."""
    lang = lang or ("my" if LANG_IS_MY else LANG_CODE)
    rows = []
    try:
        for l in open(BANK, encoding="utf-8"):
            r = json.loads(l)
            t = r.get("text", "")
            if r.get("lang", "my") != lang:
                continue
            spaced = t.count(" ") / len(t) if t else 1
            # Burmese/Khmer transcripts are sometimes split syllable-by-syllable; English is legitimately spaced
            if len(t) >= 200 and (spaced < 0.18 or lang == "en"):
                rows.append(r)
    except FileNotFoundError:
        pass
    return rows

def _cos(a, b):
    return sum(x * y for x, y in zip(a, b)) / ((math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))) or 1)

def _embed(texts, keys):
    for key in keys:
        try:
            j = _post(f"https://generativelanguage.googleapis.com/v1beta/models/{EMBED_MODEL}:batchEmbedContents?key={key}",
                      {"requests": [{"model": f"models/{EMBED_MODEL}", "taskType": "SEMANTIC_SIMILARITY",
                                     "content": {"parts": [{"text": t[:2000]}]}} for t in texts]}, 90)
            _count(key, EMBED_MODEL)
            return [e["values"] for e in j["embeddings"]]
        except Exception:
            continue
    raise RuntimeError("embedding unavailable")

def _cut(t, n):
    if len(t) <= n:
        return t
    c = t[:n]
    i = max(c.rfind(x) for x in ("။", ".", "!", "?"))
    return c[: i + 1] if i > n * 0.5 else c

def examples(story_en, keys, k=4):
    rows = bank()
    if not rows:
        return []
    try:
        cache = json.load(open(EMB)) if os.path.exists(EMB) else {}
        ids = [f"{r['vid']}:{r['kind']}" for r in rows]
        miss = [i for i, r in enumerate(rows) if ids[i] not in cache]
        if miss:
            for i, v in zip(miss, _embed([rows[i].get("gist") or rows[i]["text"][:300] for i in miss], keys)):
                cache[ids[i]] = v
            json.dump(cache, open(EMB, "w"))
        sv = _embed([story_en[:2000]], keys)[0]
        order = sorted(range(len(rows)), key=lambda i: -_cos(sv, cache[ids[i]]))
    except Exception:
        order = random.Random(len(story_en)).sample(range(len(rows)), len(rows))
    out, seen = [], set()
    for i in order:
        if rows[i]["channel"] in seen:
            continue
        seen.add(rows[i]["channel"]); out.append(rows[i])
        if len(out) >= k:
            break
    return out

def edit_pairs(n=6):
    try:
        rows = [json.loads(l) for l in open(EDITS, encoding="utf-8") if l.strip()]
    except FileNotFoundError:
        return []
    return rows[-n:]

def style_block(story_en, keys):
    parts = []
    try:
        ex = examples(story_en, keys)
    except Exception:
        ex = []
    if ex:
        parts.append("REAL HUMAN NARRATION from top " + LANG_NAME + " recap channels (transcribed excerpts). Imitate their rhythm, word "
                     "choice, connectors, sentence endings and the way they build tension. NEVER copy their facts, names or "
                     "channel greetings:\n" + "\n".join(f"[{i + 1}] {_cut(r['text'], 650)}" for i, r in enumerate(ex)))
    ed = edit_pairs()
    if ed:
        parts.append("Corrections the channel admin made to earlier AI drafts - avoid the LEFT wording, write like the RIGHT:\n" +
                     "\n".join(f"- {e['before']}  =>  {e['after']}" for e in ed))
    return "\n\n".join(parts)

# ---------- 2. lint ----------
LITERARY = re.compile(r"ထို့နောက်|ထို့ကြောင့်|ထိုအခါ|၎င်း|ယင်း|အဆိုပါ|သို့ဖြစ်၍|သို့ရာတွင်|သို့သော်|ဖြစ်ပေါ်လာ|၏|၌|၍|သဖြင့်|နှင့်"
                      r"|(?<!ဒုက္ခ)(?<!ဝန်)သည်(?=[။၊\s]|$)|(?<!အ)မည်(?=[။၊\s]|$)|ဤ(?![က-အ])|ထို(?![း့]|[က-အ]်)|သော(?=\s|$)")

def lint(sents):
    """sents: list of sentence bodies -> {index: [reasons]}"""
    bad = {}
    ends = [re.sub(r"[။\s]+$", "", s)[-4:] for s in sents]
    for i, s in enumerate(sents):
        r = []
        if LANG_IS_MY:
            if LITERARY.search(s):
                r.append("literary/written-style word")
            if s.count("တဲ့") >= 4:
                r.append("chain of တဲ့ clauses (translated relative clause)")
            if len(s) > 120 and "၊" not in s:
                r.append("very long sentence without pauses")
        elif len(s) > 200:
            r.append("very long sentence")
        if i >= 2 and ends[i] and ends[i] == ends[i - 1] == ends[i - 2]:
            r.append("same ending three times in a row")
        if r:
            bad[i] = r
    return bad

# ---------- 3. polish ----------
UNIT_MARK = re.compile(r"^(\{\d{1,3}:\d{2}\}\s*)")

def split_units(text):
    out = []
    sep = r"(?<=။)\s*" if LANG_IS_MY else r"(?<=[.!?])\s+"
    for u in re.split(sep, text):
        u = u.strip()
        if u:
            m = UNIT_MARK.match(u)
            out.append((m.group(1).strip() if m else "", u[m.end():] if m else u))
    return out

def join_units(units):
    return " ".join((f"{m} " if m else "") + s for m, s in units)

BATCH = 8
FM_PARALLEL = 3            # what the FreeModel account allows at once
_COUNT = threading.Lock()

def polish(parts, paras, story, workdir, rec, style=""):
    """parts: list[str] (one per story paragraph, '{m:ss} sentence။ ...') -> polished list, same length."""
    keys = rec.gemini_keys()
    if not keys:
        return parts
    units = [split_units(p) for p in parts]
    flat = [(k, j) for k in range(len(units)) for j in range(len(units[k]))]
    n_sent = len(flat)
    lint_bad = {k: lint([s for _, s in units[k]]) for k in range(len(units))}
    n_lint = sum(len(v) for v in lint_bad.values())
    rec.log(f"humanize: {n_sent} sentences, rule lint flags {n_lint}")
    # One batch at a time was the whole reason a script took hours: the account allows three
    # concurrent requests and the loop asked for one. Batches touch disjoint parts, so they can run
    # together; only the counters are shared.
    fixed = [0]
    def _batch(b0):
        ids = list(range(b0, min(b0 + BATCH, len(units))))
        # (a) back-translation check by a second model
        blocks = []
        for k in ids:
            blocks.append(f"### PART {k + 1}\nEnglish source:\n{paras[k][2][:900]}\n" + LANG_NAME + " narration (numbered):\n" +
                          "\n".join(f"{j}: {s}" for j, (_, s) in enumerate(units[k])))
        chk = ("You are a strict native " + LANG_NAME + " editor who also reads English. For every " + LANG_NAME + " sentence below, silently "
               "back-translate it literally into English and compare with the English source of its part. Report ONLY sentences that "
               "(1) change the meaning, invent an event, or drop a key event, or (2) a native ear would hear as TRANSLATED or stiff: "
               "unnatural word order, literal idiom, unidiomatic verb or collocation, written/literary register, wrong relationship "
               "word. Do not flag sentences that are fine; flag at most 35% of them.\n"
               'Reply JSON only: {"issues": [{"part": 1, "s": 0, "problem": "meaning|stiff|invented|missing", "back": "literal English back-translation", "why": "short"}]}\n\n'
               + "\n\n".join(blocks))
        issues = {}
        try:
            for it in gemini_json(chk, keys, CHECK_MODELS, 0.0).get("issues", []):
                k, j = int(it["part"]) - 1, int(it["s"])
                if k in ids and 0 <= j < len(units[k]):
                    kind = "fix-meaning" if it.get("problem") in ("meaning", "invented", "missing") else "rephrase"
                    issues[(k, j)] = (kind, f"{it.get('problem', 'stiff')}: {it.get('why', '')} (back-translation: {it.get('back', '')})")
        except Exception as e:
            rec.log(f"humanize: check skipped for parts {ids[0] + 1}-{ids[-1] + 1} ({e})")
        for k in ids:
            for j, rs in lint_bad[k].items():
                issues.setdefault((k, j), ("rephrase", "; ".join(rs)))
        if not issues:
            return
        # (b) rewrite the flagged sentences with the best writer available
        todo = sorted(issues)
        items = []
        for n, (k, j) in enumerate(todo):
            prev = units[k][j - 1][1] if j else ""
            kind, why = issues[(k, j)]
            items.append(f"id {n} | MODE {kind} | part {k + 1} English: {paras[k][2][:500]}\n  previous sentence: {prev}\n"
                         f"  SENTENCE: {units[k][j][1]}\n  problem: {why}")
        wr = ("You are a hugely popular " + LANG_NAME + " YouTube movie-recap narrator. Some sentences of your script sound stiff or "
              "translated. Rewrite ONLY the listed sentences the way a native narrator would actually SAY them to friends: "
              "everyday spoken " + LANG_NAME + " (no သည်/၏/၌/မည်/သော/နှင့်/ထို/၍), natural word order and idioms, same names, about the same "
              "length (within 20%), end with ။.\n"
              "MODE rephrase: the facts are right - change ONLY the wording. Keep exactly the same facts, the same who-does-what-to-"
              "whom, the same way of addressing people (ခင်ဗျား/မင်း/သူ...) and the same relationship words. Add nothing, drop nothing.\n"
              "MODE fix-meaning: the sentence does not match the English - rewrite it so it says what the English part says, "
              "without inventing anything.\n"
              "English words people really say in spoken " + LANG_NAME + " (Follow, Subscribe, like) are fine to keep.\n\n" +
              (style + "\n\n" if style else "") +
              'Reply JSON only: {"fixes": [{"id": 0, "text": "<rewritten sentence>"}]}\n\nSENTENCES:\n' + "\n".join(items))
        got = claude_json(wr, rec, workdir, f"polish{b0}")
        who = "Claude"
        if got is None:
            who = "Gemini"
            try:
                got = gemini_json(wr, keys, WRITE_MODELS, 0.5)
            except Exception as e:
                rec.log(f"humanize: rewrite skipped for parts {ids[0] + 1}-{ids[-1] + 1} ({e})")
                return
        cand = {}
        for f in got.get("fixes", []):
            try:
                n = int(f["id"]); k, j = todo[n]
                new = rec.spoken_fix(str(f["text"]), quiet=True).strip()
                old = units[k][j][1]
                if in_script(new) and 0.7 <= len(new) / max(len(old), 1) <= 1.3 and not re.search(r"[{}\[\]]", new) and _sent_count(new.rstrip("။។. ")) == 0:
                    if LANG_IS_MY and re.search(r"လား|မလဲ|လဲ။", old) and not re.search(r"လား|မလဲ|လဲ။", new):
                        continue
                    cand[n] = term(new)
            except Exception:
                continue
        if not cand:
            return
        # (c) a different model verifies that every rewrite keeps the meaning; anything doubtful is reverted
        vitems = [f"id {n} | MODE {issues[todo[n]][0]}\n  English: {paras[todo[n][0]][2][:500]}\n  OLD: {units[todo[n][0]][todo[n][1]][1]}\n  NEW: {c}"
                  for n, c in cand.items()]
        vp = ("You verify rewrites of " + LANG_NAME + " narration sentences. For each id, FIRST translate OLD and NEW into English, then list "
              "every fact/event/claim that NEW states but OLD does not (added) and every one OLD states that NEW lost (dropped). "
              "Changed addressing or relationship words and changed who-does-what count as added+dropped.\n"
              "MODE rephrase: faithful=true ONLY if added and dropped are both empty.\n"
              "MODE fix-meaning: compare NEW with the English part instead: faithful=true ONLY if NEW is supported by the English "
              "and added is empty.\n"
              'Reply JSON only: {"v": [{"id": 0, "old_en": "...", "new_en": "...", "added": [], "dropped": [], "faithful": true}]}\n\n' + "\n".join(vitems))
        try:
            ok = {int(v["id"]) for v in gemini_json(vp, keys, CHECK_MODELS, 0.0).get("v", []) if v.get("faithful") is True and not v.get("added") and not v.get("dropped")}
        except Exception as e:
            rec.log(f"humanize: verification failed ({e}) - rewrites for parts {ids[0] + 1}-{ids[-1] + 1} dropped")
            ok = set()
        for n, c in cand.items():
            if n in ok:
                k, j = todo[n]
                units[k][j] = (units[k][j][0], c)
                with _COUNT:
                    fixed[0] += 1
                    WRITERS[who] += 1
        rec.log(f"humanize: parts {ids[0] + 1}-{ids[-1] + 1}: {len(todo)} flagged, {len(cand)} rewritten, {len(ok & set(cand))} verified")

    with ThreadPoolExecutor(max_workers=FM_PARALLEL) as ex:
        list(ex.map(_batch, range(0, len(units), BATCH)))
    fixed = fixed[0]
    after = sum(len(lint([s for _, s in u])) for u in units)
    rec.log(f"humanize: {fixed} sentences rewritten (Claude {WRITERS['Claude']}, Gemini {WRITERS['Gemini']}); lint flags {n_lint} -> {after}")
    return [join_units(u) for u in units]

# ---------- 3b. whole-script editor pass (professional content-writer level) ----------
def _end(s):
    return re.sub(r"[။၊\s]+$", "", s)[-4:]

def report(sents):
    """Free craft metrics of a script (list of sentence bodies)."""
    n = max(len(sents), 1)
    lens = [len(s) for s in sents] or [0]
    mean = sum(lens) / n
    sd = math.sqrt(sum((x - mean) ** 2 for x in lens) / n)
    ends = {}
    for s in sents:
        ends[_end(s)] = ends.get(_end(s), 0) + 1
    top = sorted(ends.items(), key=lambda kv: -kv[1])[:3]
    starts = {}
    for s in sents:
        w = s.split()[0][:4] if s.split() else ""
        starts[w] = starts.get(w, 0) + 1
    topstart = max(starts.values()) / n if starts else 0
    return {"n": len(sents), "mean_len": round(mean), "len_sd": round(sd), "top_end": top[0][1] / n if top else 0,
            "top_ends": top, "pototeh": sum("ပါတော့တယ်" in s for s in sents) / n,
            "questions": sum(bool(re.search(r"လား|မလဲ|လဲ။", s)) for s in sents), "top_start": round(topstart, 2),
            "lint": len(lint(sents))}

def fmt_report(r):
    return (f"{r['n']} sentences, avg {r['mean_len']} chars (sd {r['len_sd']}), top ending {r['top_end']:.0%} "
            f"{[(e, c) for e, c in r['top_ends']]}, ပါတော့တယ် {r['pototeh']:.0%}, questions {r['questions']}, "
            f"same opening word {r['top_start']:.0%}, lint {r['lint']}")

def unify_spacing(texts):
    """Names/terms written both 'AB' and 'A B' -> the majority form everywhere. Returns new texts."""
    whole = "\n".join(texts)
    toks = re.findall(r"[က-အက-႟]+", whole)
    pairs = set(zip(toks, toks[1:]))
    subs = {}
    for a, b in pairs:
        if len(a) < 3 or len(b) < 3 or (a, b) in subs:
            continue
        sp = len(re.findall(re.escape(a) + r" " + re.escape(b), whole))
        jn = len(re.findall(re.escape(a + b), whole))
        if sp and jn:
            subs[(a, b)] = " " if sp > jn else ""
    out = list(texts)
    for (a, b), sep in subs.items():
        out = [t.replace(a + " " + b, a + sep + b) if sep == "" else t.replace(a + b, a + " " + b) for t in out]
    return out, len(subs)

def editor_prompt():
    return ("You are the chief script editor of the most successful " + LANG_NAME + " YouTube movie-recap channel. The draft below was "
          "written sentence by sentence and lightly polished. Edit it so it reads as if ONE veteran professional content "
          "writer wrote the whole script in one sitting and read it aloud until it flowed.\n"
          "Edit ONLY by rewriting single sentences (by id) or dropping a repeated one. Leave good sentences alone: "
          "edit at most 40% of them.\n"
          "HARD LIMIT - every rewrite is checked by a second model that translates OLD and NEW into English and lists "
          "any fact NEW states that OLD does not. One such fact and your edit is thrown away. So a rewrite may only "
          "re-say what OLD already says: same events, same people, same order, same outcome, no detail, object, "
          "number, motive, feeling or consequence that is not already in OLD. You are changing WORDS, not content. "
          "If a sentence cannot be improved without adding something, leave it alone.\n"
          "CRAFT CHECKLIST\n"
          "1 HOOK: sentences 0-2 must grab in the first 5 seconds. Build it from the most striking thing those sentences "
          "ALREADY say - lead with it, or turn it into a question. Not a flat 'this movie is about...' opening, and not a "
          "promise of anything the draft does not contain. The hook may use up to 2 sentences.\n"
          "2 RHYTHM: alternate short punchy sentences (5-9 syllable-words) at climaxes with medium ones; never 3 sentences of "
          "similar length in a row.\n"
          "3 ENDINGS: the DIAGNOSTICS list overused endings. No ending may exceed ~20% of sentences. "
          + ("Use ပါတော့တယ် at most 1 in 12 and the full natural palette: …တယ်၊ …လိုက်တယ်၊ …သွားတယ်၊ …တာပေါ့၊ …ပါရော၊ "
             "…တာကိုး၊ …လေ၊ …ပဲ၊ …ပြီ၊ questions.\n" if LANG_IS_MY else "Vary the shape of every sentence.\n") +
          "4 TENSION: before each turning point, hold the known outcome back to the end of the sentence and lead with the "
          "set-up, so the reader waits for it"
          + (" (…ဒါပေမဲ့ ထင်မထားတာက…၊ …အဲဒီအချိန်မှာပဲ…)" if LANG_IS_MY else "")
          + ". This is re-ordering what the sentence says, never hinting at something it does not say.\n"
          "5 FLOW: each sentence must grow out of the previous one (varied connectors; never 3 sentences opening with the same "
          "word). Pronoun/name use should feel like natural speech, not repeated full names every time.\n"
          "6 NO REPEATS: if a sentence only restates a beat an earlier sentence already told, DROP it (give same_as = the earlier id).\n"
          "7 VOICE: vivid concrete verbs and " + LANG_NAME + " idioms instead of flat translation - a stronger word for the SAME action, "
          "never a more dramatic action; at most 1 direct address to the viewer per ~10 sentences; rhetorical questions only "
          "at real suspense points.\n"
          "8 NAMES: keep every name/title spelled EXACTLY as in the draft (the glossary is reference only), without inner spaces, identical every time.\n"
          "9 CLOSING: the last 1-2 sentences must land - a punchy, memorable final beat, not a fade-out.\n"
          "Spoken " + LANG_SPOKEN + " only. " + LANG_END + " A rewrite should be 0.6x-1.5x "
          "the length of the original.\n")

def _verify_edits(items, keys):
    vp = ("You verify edits made by an editor to " + LANG_NAME + " narration. For each id translate OLD and NEW into English, then list "
          "every FACT, event or claim that NEW states but OLD does not (added) and every one OLD states that NEW lost (dropped). "
          "Rhetorical questions, teasers, exclamations, emphasis and re-ordered wording that assert NO new fact do NOT count as "
          "added. Changed who-does-what, new events, numbers or relationships DO count. For MODE drop, DUP is the earlier "
          "sentence: duplicate=true only if OLD tells nothing that DUP did not already say.\n"
          'Reply JSON only: {"v": [{"id": 0, "old_en": "...", "new_en": "...", "added": [], "dropped": [], "faithful": true, '
          '"duplicate": false}]}\n\n' + "\n".join(items))
    return gemini_json(vp, keys, CHECK_MODELS, 0.0).get("v", [])

def editor_pass(parts, paras, story, workdir, rec, names=None, style=""):
    """Whole-script editor (Claude when it has quota, else Gemini): hook, rhythm, ending variety, no repeated beats,
    tension, closing line; every edit is checked by a second model. parts as in polish(). -> new parts."""
    keys = rec.gemini_keys()
    if not keys:
        return parts
    units = [split_units(p) for p in parts]
    gl = "\n".join(f"- {k} = {v}" for k, v in (names or {}).items()) or "- (none)"
    before = report([s for u in units for _, s in u])
    rec.log("editor: before - " + fmt_report(before))
    total_edits = total_drops = 0
    for rnd in range(2):
        flat = [(k, j) for k in range(len(units)) for j in range(len(units[k]))]
        sents = [units[k][j][1] for k, j in flat]
        r = report(sents)
        if rnd and r["top_end"] <= 0.22 and r["pototeh"] <= 0.09 and r["top_start"] <= 0.2:
            break
        flat_s = [t for u in units for _, t in u]
        worst_end = r["top_ends"][0][0] if r["top_ends"] else ""
        first_word = lambda t: (t.split()[0][:4] if t.split() else "")
        starts = {}
        for t in flat_s:
            starts.setdefault(first_word(t), []).append(t)
        worst_start = max(starts, key=lambda w: len(starts[w])) if starts else ""
        ids_end = [i for i, t in enumerate(flat_s) if _end(t) == worst_end]
        ids_start = [i for i, t in enumerate(flat_s) if first_word(t) == worst_start]
        ids_lint = sorted(lint(flat_s))
        # naming the offending ids: with only the percentages the editor rewrote whatever it liked
        # and the overused ending came out of the round higher than it went in
        diag = [f"- endings: " + ", ".join(f"…{e} {c}x ({c / r['n']:.0%})" for e, c in r["top_ends"]),
                (f"- ids ending in …{worst_end} (change most of these): {ids_end}"
                 if len(ids_end) > 2 and r["top_end"] > 0.22 else
                 "- endings are already varied enough: do not rewrite a sentence just to change its ending"),
                f"- ပါတော့တယ် in {r['pototeh']:.0%} of sentences", f"- {r['questions']} questions in {r['n']} sentences",
                f"- most common opening word starts {r['top_start']:.0%} of sentences",
                (f"- ids opening with '{worst_start}' (vary most of these): {ids_start}"
                 if len(ids_start) > 2 and r["top_start"] > 0.2 else ""),
                f"- ids flagged as stiff/translated: {ids_lint}" if ids_lint else "",
                f"- sentence length avg {r['mean_len']} chars, sd {r['len_sd']} (higher sd = better rhythm)",
                "- SPEND YOUR EDITS ON THE IDS LISTED ABOVE FIRST; an edit elsewhere only counts if it fixes "
                "the hook, the closing line or a real repeat."]
        diag = [d for d in diag if d]
        body, gi = [], 0
        for k in range(len(units)):
            body.append(f"### PART {k + 1} (English source: {paras[k][2][:450]})")
            for j in range(len(units[k])):
                body.append(f"{gi}: {units[k][j][1]}")
                gi += 1
        prompt = (editor_prompt() + ("\n" + style + "\n" if style else "") + "\nGLOSSARY:\n" + gl + "\n\nDIAGNOSTICS:\n" + "\n".join(diag) +
                  '\n\nReply JSON only: {"edits": [{"id": 0, "text": "<rewritten sentence>", "why": "hook|rhythm|ending|tension|flow|voice|closing"}], '
                  '"drops": [{"id": 5, "same_as": 4}]}\n\nSCRIPT:\n' + "\n".join(body))
        got = claude_json(prompt, rec, workdir, f"editor{rnd}")
        who = "Claude"
        if got is None:
            who = "Gemini"
            try:
                got = gemini_json(prompt, keys, WRITE_MODELS, 0.5)
            except Exception as e:
                rec.log(f"editor: skipped ({e})")
                break
        cand, drops = {}, {}
        for e in got.get("edits", []):
            try:
                i = int(e["id"]); old = sents[i]
                new = rec.spoken_fix(str(e["text"]), quiet=True).strip()
                if not in_script(new) or re.search(r"[{}\[\]]", new) or not 0.6 <= len(new) / max(len(old), 1) <= 1.5:
                    continue
                if _sent_count(new) > (2 if i < 3 else 1) or (i >= 3 and _sent_count(new.rstrip("။។. "))):
                    continue
                if LANG_IS_MY and re.search(r"လား|မလဲ|လဲ။", old) and not re.search(r"လား|မလဲ|လဲ။", new) and i < 3:
                    continue
                if new != old:
                    cand[i] = term(new)
            except Exception:
                continue
        for d in got.get("drops", []):
            try:
                i, m = int(d["id"]), int(d["same_as"])
                if 0 < i < len(sents) and 0 <= m < i and i - m <= 8 and i not in cand and i != len(sents) - 1:
                    drops[i] = m
            except Exception:
                continue
        if len(cand) > 0.5 * len(sents):                       # editor ignored "at most 40%": keep the first ones only
            cand = dict(sorted(cand.items())[: int(0.5 * len(sents))])
        items = [f"id {i} | MODE edit\n  OLD: {sents[i]}\n  NEW: {c}" for i, c in sorted(cand.items())]
        items += [f"id {i} | MODE drop\n  DUP: {sents[m]}\n  OLD: {sents[i]}\n  NEW: (removed)" for i, m in sorted(drops.items())]
        ok_edit, ok_drop, why = set(), set(), []
        for b in range(0, len(items), 24):
            try:
                for v in _verify_edits(items[b:b + 24], keys):
                    i = int(v["id"])
                    if i in drops and v.get("duplicate") is True:
                        ok_drop.add(i)
                    elif i in cand and v.get("faithful") is True and not v.get("added") and not v.get("dropped"):
                        ok_edit.add(i)
                    elif i in cand:
                        why.append("fact added" if v.get("added") else
                                   "fact lost" if v.get("dropped") else "not faithful")
            except Exception as e:
                rec.log(f"editor: verification failed ({e}) - this batch reverted")
        if why:      # most edits get rejected; say why, so a bad editor prompt is visible
            import collections as _c
            rec.log("editor: rejected " + ", ".join(f"{n}x {r}" for r, n in _c.Counter(why).most_common()))
        snapshot = [list(u) for u in units]
        for i in ok_edit:
            k, j = flat[i]
            units[k][j] = (units[k][j][0], cand[i])
        for i in sorted(ok_drop, reverse=True):
            k, j = flat[i]
            if len(units[k]) > 1:
                del units[k][j]
        # The edits are faithful, but a round can still leave the craft metrics worse than it found
        # them - most often by pushing an already-varied ending back over target. Measure and undo.
        got = report([t for u in units for _, t in u])
        spoilt = [m for m in ("top_end", "pototeh", "top_start")
                  if got[m] > r[m] + 0.02 and got[m] > {"top_end": 0.22, "pototeh": 0.09, "top_start": 0.2}[m]]
        if spoilt:
            units = snapshot
            rec.log(f"editor round {rnd + 1} ({who}): rolled back - it made {', '.join(spoilt)} worse")
            continue
        total_edits += len(ok_edit); total_drops += len(ok_drop)
        WRITERS[who] += len(ok_edit)
        rec.log(f"editor round {rnd + 1} ({who}): {len(cand)} edits proposed, {len(ok_edit)} verified; {len(drops)} repeats found, {len(ok_drop)} dropped")
    texts, nsp = unify_spacing([join_units(u) for u in units])
    after = report([s for u in split_all(texts) for _, s in u])
    rec.log("editor: after  - " + fmt_report(after) + (f"; {nsp} name spacings unified" if nsp else ""))
    return texts

def split_all(texts):
    return [split_units(t) for t in texts]

# ---------- 3c. source-grounding audit + continuity/logic pass ----------
def _window(transcript, t0, t1):
    out = []
    for l in (transcript or "").splitlines():
        m = re.match(r"\[(\d+):(\d{2})\]", l)
        if m and t0 - 8 <= int(m[1]) * 60 + int(m[2]) < t1 + 8:
            out.append(l.strip())
    return "\n".join(out)[:1500]

def _source(k, paras, transcript):
    prev = ("(previous part) " + paras[k - 1][2][-350:] + "\n") if k else ""
    nxt = ("\n(next part) " + paras[k + 1][2][:350]) if k + 1 < len(paras) else ""
    tr = _window(transcript, paras[k][0], paras[k][1])
    return prev + paras[k][2][:1500] + nxt + (("\n(original-language transcript, noisy) " + tr) if tr else "")

def _strict_verify(items, keys):
    """items: [(id, source, old, new)] -> {id: faithful?}. NEW may only state what SOURCE supports."""
    blocks = [f"id {i}\n  SOURCE: {src}\n  OLD: {old}\n  NEW: {new}" for i, src, old, new in items]
    vp = ("You are a strict fact-checker of " + LANG_NAME + " narration. For each id, translate NEW literally into English, then list every "
          "concrete claim in NEW that SOURCE does not support: objects, weapons, foods, body parts, places, numbers, feelings, "
          "motives, causes, similes or flourishes stated as fact, who-does-what, titles/roles, relationships. A detail that is "
          "merely plausible is NOT supported. Pure style (rhetorical question, exclamation, teaser, idiom with no factual content) "
          "is fine. Also list key events/facts of OLD that NEW lost AND that matter to the plot (dropped).\n"
          'Reply JSON only: {"v": [{"id": 0, "new_en": "...", "unsupported": [], "dropped": [], "ok": true}]} where ok is true '
          "ONLY if unsupported and dropped are both empty.\n\n" + "\n".join(blocks))
    out = {}
    for v in gemini_json(vp, keys, CHECK_MODELS, 0.0).get("v", []):
        out[int(v["id"])] = v.get("ok") is True and not v.get("unsupported") and not v.get("dropped")
    return out

def _clean(rec, text, old, maxsent=1, lo=0.6, hi=1.5):
    new = rec.spoken_fix(str(text), quiet=True).strip()
    if not in_script(new) or re.search(r"[{}\[\]]", new) or not lo <= len(new) / max(len(old), 1) <= hi:
        return None
    if _sent_count(new) > maxsent or (_sent_count(new.rstrip("။។. ")) and maxsent == 1):
        return None
    if LANG_IS_MY and re.search(r"လား|မလဲ|လဲ။", old) and not re.search(r"လား|မလဲ|လဲ။", new):
        return None
    return term(new)

def _writer(prompt, keys, rec, workdir, tag):
    got = claude_json(prompt, rec, workdir, tag)
    who = "Claude"
    if got is None:
        who = "Gemini"
        got = gemini_json(prompt, keys, WRITE_MODELS, 0.4)
    return got, who

def audit_pass(parts, paras, story, transcript, workdir, rec, names=None, style=""):
    """(1) Independent grounding audit: every sentence is checked against the English story (and the original-language
    transcript); sentences with invented specifics are rewritten and re-verified, else left to the next try.
    (2) Continuity/logic pass over the whole script: hook truth, who fights whom, results, deciding round, titles.
    Every change must pass a strict fact-check against the source. -> new parts."""
    keys = rec.gemini_keys()
    if not keys:
        return parts
    units = [split_units(p) for p in parts]
    gl = "\n".join(f"- {k} = {v}" for k, v in (names or {}).items()) or "- (none)"
    # ---- (1) grounding audit ----
    flagged = {}
    # Each batch only ever writes its own parts into `flagged`, so they can be checked at once.
    def _audit(b0):
        ids = list(range(b0, min(b0 + BATCH, len(units))))
        blocks = [f"### PART {k + 1}\nSOURCE:\n{_source(k, paras, transcript)}\n" + LANG_NAME + " narration (numbered):\n" +
                  "\n".join(f"{j}: {s}" for j, (_, s) in enumerate(units[k])) for k in ids]
        ap = ("You are an independent fact auditor. For each " + LANG_NAME + " sentence below, translate it literally into English and "
              "compare it with the SOURCE of its part. Report every sentence that states ANY concrete detail the SOURCE does not "
              "contain: an object, weapon, food, body part, number, name, feeling, motive, cause, simile or flourish presented as "
              "fact, a different who-does-what, a different title/role (e.g. king instead of marshal), or an exaggeration "
              "(e.g. 'panic' where the source says 'worry'). Plausible is NOT enough - it must be in the SOURCE. Do not flag pure "
              "style (idioms, questions, teasers, exclamations).\n"
              'Reply JSON only: {"issues": [{"part": 1, "s": 0, "unsupported": ["detail", "..."]}]}\n\n' + "\n\n".join(blocks))
        try:
            for it in gemini_json(ap, keys, CHECK_MODELS, 0.0).get("issues", []):
                k, j = int(it["part"]) - 1, int(it["s"])
                if k in ids and 0 <= j < len(units[k]) and it.get("unsupported"):
                    flagged[(k, j)] = [str(x) for x in it["unsupported"]][:4]
        except Exception as e:
            rec.log(f"audit: grounding check skipped for parts {ids[0] + 1}-{ids[-1] + 1} ({e})")

    with ThreadPoolExecutor(max_workers=FM_PARALLEL) as ex:
        list(ex.map(_audit, range(0, len(units), BATCH)))
    n_all = sum(len(u) for u in units)
    rec.log(f"audit: {len(flagged)} of {n_all} sentences state details the source does not contain")
    fixed_g = 0
    feedback = {}
    for attempt in range(2):
        todo = sorted(flagged)
        if not todo:
            break
        items = [f"id {n} | part {k + 1} SOURCE: {_source(k, paras, transcript)[:900]}\n  previous sentence: "
                 f"{units[k][j - 1][1] if j else ''}\n  SENTENCE: {units[k][j][1]}\n  NOT IN SOURCE (remove or replace with what the "
                 f"source says): {'; '.join(flagged[(k, j)])}" + (f"\n  last attempt failed because: {feedback[(k, j)]}" if (k, j) in feedback else "")
                 for n, (k, j) in enumerate(todo)]
        wp = ("You are a " + LANG_NAME + " movie-recap narrator and a stickler for facts. Rewrite ONLY the listed sentences so they contain "
              "NOTHING that is not in the SOURCE: delete or replace the unsupported details, keep every supported fact, same "
              "names/titles as the glossary, everyday spoken " + LANG_NAME + " (no သည်/၏/၌/မည်/သော/နှင့်/ထို/၍), about the same length, one "
              "sentence ending with ။. If the unsupported detail is the whole point of the sentence, say what the SOURCE says at "
              "that moment instead.\nGLOSSARY:\n" + gl + "\n\n" + (style + "\n\n" if style else "") +
              'Reply JSON only: {"fixes": [{"id": 0, "text": "<rewritten sentence>"}]}\n\nSENTENCES:\n' + "\n".join(items))
        try:
            got, who = _writer(wp, keys, rec, workdir, f"ground{attempt}")
        except Exception as e:
            rec.log(f"audit: rewrite skipped ({e})"); break
        cand = {}
        for f in got.get("fixes", []):
            try:
                n = int(f["id"]); k, j = todo[n]
                c = _clean(rec, f["text"], units[k][j][1], 1, 0.4, 1.4)
                if c and c != units[k][j][1]:
                    cand[n] = c
            except Exception:
                continue
        if not cand:
            break
        try:
            ok = _strict_verify([(n, _source(todo[n][0], paras, transcript), units[todo[n][0]][todo[n][1]][1], c) for n, c in cand.items()], keys)
        except Exception as e:
            rec.log(f"audit: verification failed ({e}) - rewrites dropped"); break
        for n, c in cand.items():
            k, j = todo[n]
            if ok.get(n):
                units[k][j] = (units[k][j][0], c); fixed_g += 1; WRITERS[who] += 1
                flagged.pop((k, j), None)
            else:
                feedback[(k, j)] = "the rewrite still contained details not in the source"
    rec.log(f"audit: {fixed_g} sentences rewritten to match the source; {len(flagged)} still unresolved")
    # ---- (2) continuity / logic over the whole script ----
    flat = [(k, j) for k in range(len(units)) for j in range(len(units[k]))]
    body, gi = [], 0
    for k in range(len(units)):
        body.append(f"### PART {k + 1}")
        for j in range(len(units[k])):
            body.append(f"{gi}: {units[k][j][1]}"); gi += 1
    story_txt = re.sub(r"\[\d+:\d{2}\]", "\n", re.sub(r"[*#_`]+", "", story))[:7000]
    lp = ("You are the story editor of a " + LANG_NAME + " movie-recap channel. A viewer who has NOT seen the video will hear this narration "
          "ONCE. Compare the narration with the English STORY and find every place that would confuse or mislead that viewer:\n"
          "A HOOK TRUTH: sentences 0-2 must not contradict or twist the story (e.g. saying someone was 'saved' when he fled).\n"
          "B CONTESTS: for EVERY fight/duel/round/bet/negotiation the narration must make clear (1) who faces whom, (2) how it "
          "ENDS (winner, loser, draw), (3) what is at stake and whether it is the deciding one. If the STORY has this but the "
          "narration leaves it out or blurs it, fix the nearest sentence.\n"
          "C WHO'S WHO: a character introduced without role; two same-gender actors with an ambiguous pronoun; the same person "
          "called by two different titles (marshal vs king...) - use the STORY's title everywhere.\n"
          "D CAUSE/EFFECT: an event with no stated cause or permission that the STORY gives (who orders/allows/hands over what).\n"
          "For each real problem give ONE replacement text for ONE sentence id (it may become up to 2 sentences, at most 1.8x the "
          "length), using ONLY facts of the STORY, same names as the glossary, everyday spoken " + LANG_NAME + " (no သည်/၏/၌/မည်/သော/နှင့်/ထို/၍), "
          "ending with ။. At most 12 fixes; skip anything that is already clear. Never invent.\n"
          'Reply JSON only: {"fixes": [{"id": 0, "kind": "hook|contest|who|cause", "problem": "short English", "text": "<replacement>"}]}\n\n'
          "GLOSSARY:\n" + gl + "\n\nSTORY:\n" + story_txt + "\n\nNARRATION:\n" + "\n".join(body))
    nfix = 0
    try:
        got, who = _writer(lp, keys, rec, workdir, "logic")
    except Exception as e:
        rec.log(f"logic: skipped ({e})")
        return [join_units(u) for u in units]
    cand, why = {}, {}
    for f in got.get("fixes", [])[:12]:
        try:
            i = int(f["id"]); old = flat and units[flat[i][0]][flat[i][1]][1]
            c = _clean(rec, f["text"], old, 2, 0.6, 1.8)
            if c and c != old:
                cand[i] = c; why[i] = f"{f.get('kind', '')}: {f.get('problem', '')}"
        except Exception:
            continue
    if cand:
        try:
            ok = _strict_verify([(i, story_txt, units[flat[i][0]][flat[i][1]][1], c) for i, c in cand.items()], keys)
        except Exception as e:
            rec.log(f"logic: verification failed ({e}) - nothing applied"); ok = {}
        for i, c in cand.items():
            k, j = flat[i]
            if ok.get(i):
                units[k][j] = (units[k][j][0], c); nfix += 1; WRITERS[who] += 1
                rec.log(f"logic: fixed sentence {i} [{why[i][:90]}]")
            else:
                rec.log(f"logic: fix for sentence {i} rejected by fact-check [{why[i][:60]}]")
    rec.log(f"logic ({who}): {len(cand)} fixes proposed, {nfix} verified and applied")
    texts, _ = unify_spacing([join_units(u) for u in units])
    return texts

# ---------- 4. learn from the admin's corrections ----------
def _sents(t):
    t = re.sub(r"\{\d+:\d{2}\}|\[\d+:\d{2}\]", " ", t)
    return [s.strip() + "။" for s in re.split(r"။", t) if s.strip()]

def record_edits(before, after):
    """Sentence pairs the admin changed -> style_bank/script_edits.jsonl. Returns how many were stored."""
    a, b = _sents(before), _sents(after)
    pairs = []
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if op != "replace":
            continue
        for x in a[i1:i2]:
            best = max(b[j1:j2], key=lambda y: difflib.SequenceMatcher(None, x, y).ratio())
            if 0.3 <= difflib.SequenceMatcher(None, x, best).ratio() < 0.98:
                pairs.append({"before": x, "after": best})
    if pairs:
        os.makedirs(os.path.dirname(EDITS), exist_ok=True)
        with open(EDITS, "a", encoding="utf-8") as f:
            for p in pairs:
                f.write(json.dumps(p, ensure_ascii=False) + "\n")
        rows = open(EDITS, encoding="utf-8").read().splitlines()
        if len(rows) > 300:
            open(EDITS, "w", encoding="utf-8").write("\n".join(rows[-300:]) + "\n")
    return len(pairs)

def apply_to_marked(marked, new_text):
    """Put the admin's corrected sentences back into recap_marked.txt (same sentence count only) -> new text or None."""
    new = _sents(new_text)
    pat = re.compile(r"(\s*(?:\[\d{1,3}:\d{2}\]\s*)?(?:\{\d{1,3}:\d{2}\}\s*)?)([^။]*?)။")
    spans = [m for m in pat.finditer(marked) if m.group(2).strip()]
    if len(spans) != len(new):
        return None
    out, last = [], 0
    for m, s in zip(spans, new):
        lead = m.group(1) if re.search(r"[\[{]|\n", m.group(1)) or not out else (m.group(1) or " ")
        out.append(marked[last:m.start()] + lead + s)
        last = m.end()
    out.append(marked[last:])
    return "".join(out)
