"""Reads a campaign brief for the things that decide how clips are made and posted, so a campaign added from
New campaigns is ready without digging: clip length, who to tag, links the description needs, speaker credit,
brand spellings for the transcriber, keeping the logo in frame, and what moments to look for."""
from __future__ import annotations

import re

_STOP = set("""a about above after again all also an and any are as at be because been before being below between both but by
can could did do does doing don down during each few for from further had has have having he her here hers him his how i if in
into is it its just like make me more most my no nor not now of off on once only or other our out over own same she should so
some such than that the their them then there these they this those through to too under until up very was we were what when
where which while who why will with would you your clip clips video videos post posts moment moments second seconds caption
captions rules rule don't doesn't full talk session conference viewers people someone thinks watches want send every one idea
should need team chat line look leave whole looks right still what's it's they're you've you're""".split())

PLATFORM_HOSTS = [
    ("youtube", r"youtube\.com/@([\w.-]+)"), ("tiktok", r"tiktok\.com/@([\w.-]+)"),
    ("x", r"(?:x|twitter)\.com/(?!i/|intent|home|search)([A-Za-z0-9_]{2,15})\b"),
    ("instagram", r"instagram\.com/(?!p/|reel/)([\w.]{2,30})"), ("facebook", r"facebook\.com/(?!groups/|share)([\w.]{2,50})"),
]


def _sections(t: str, *heads: str, size: int = 900) -> str:
    out = []
    for h in heads:
        for m in re.finditer(rf"(?im)^\W*{h}\W*:?\s*$|\b{h}\s*:", t):
            out.append(t[m.end():m.end() + size])
    return "\n".join(out)


def clip_length(t: str):
    """(min, max) seconds the brief asks for, or (None, None)."""
    low = t.lower()
    m = re.search(r"(\d{1,3})\s*-?\s*(?:s|secs?|seconds?)?\s*(?:-|–|—|to)\s*(\d{1,3})\s*-?\s*(?:s\b|secs?\b|seconds?\b)", low)
    if m:
        a, b = int(m.group(1)), int(m.group(2))
        if 3 <= a < b <= 600:
            return a, b
    lo = re.search(r"(?:at least|minimum(?: of)?|min\.?|no shorter than|longer than)\s*(\d{1,3})\s*(?:s\b|secs?\b|seconds?\b)", low)
    hi = re.search(r"(?:under|max(?:imum)?(?: of)?|no longer than|up to|less than|shorter than)\s*(\d{1,3})\s*(?:s\b|secs?\b|seconds?\b)", low)
    a, b = (int(lo.group(1)) if lo else None), (int(hi.group(1)) if hi else None)
    if a or b:
        return a, b
    return None, None


def pick_length(a, b) -> tuple[int, int]:
    """Comfortably inside the brief's range: 15 to 60 becomes 20 to 45."""
    a = a or 0
    b = b or 90
    lo = max(a, min(20, b - 10))
    hi = min(b, max(lo + 15, 45))
    return int(lo), int(max(hi, lo + 5))


def mentions(t: str) -> dict:
    """Accounts the brief asks you to tag, per platform: {"youtube": "@TestMuAI", ...}."""
    out = {}
    zone = _sections(t, r"tag", size=900)
    for m in re.finditer(r"(?i)\btag\b", t):
        zone += "\n" + t[m.start():m.start() + 900]
    for plat, rx in PLATFORM_HOSTS:
        mm = re.search(rx, zone, re.I)
        if mm and plat not in out:
            out[plat] = "@" + mm.group(1).rstrip(".")
    return out


def description_links(t: str) -> list[str]:
    """Links the brief wants in the YouTube description (e.g. a tracking link)."""
    links = []
    for m in re.finditer(r"(?i)description", t):
        near = t[m.start():m.start() + 300]
        for u in re.findall(r"https?://[^\s\"'<>)\]]+", near)[:1]:
            u = u.rstrip(".,;")
            if u not in links and not re.search(r"(youtube|tiktok|instagram|facebook|x|twitter|linkedin)\.com", u):
                links.append(u)
    return links[:3]


def caption_examples(t: str) -> list[str]:
    zone = _sections(t, r"examples? of captions?", r"caption examples?", r"example captions?", size=700)
    out = []
    for ln in zone.splitlines():
        ln = ln.strip(" -•*\t")
        if not ln:
            continue
        if re.match(r"(?i)(rules?|what to do|summary|reference|brief|tag|\d+\.)\b", ln) or ln.endswith(":"):
            if out:
                break
            continue
        if 5 <= len(ln.split()) <= 45:
            out.append(ln)
        if len(out) >= 4:
            break
    return out


def vocabulary(t: str, name: str = "", hashtags=None) -> list[str]:
    """Brand and people names to spell right: TestMu, GitHub, Replit, Citi Ventures...
    Hashtags, @handles and links are left out: nobody says "TestMuConf" out loud."""
    spoken = re.sub(r"https?://\S+|[#@][\w.]+|\b[\w-]+\.(?:com|io|ai|co|gg|net|org)\S*", " ", t)
    words = []
    for h in hashtags or []:
        core = re.sub(r"(Conf|Conference|Partner|Official|Clips?|Tv|Live|Ai|AI)$", "", h.lstrip("#"))
        if len(core) >= 3:
            words.append(core)
    words += re.findall(r"\b[A-Z][a-z]+[A-Z][A-Za-z]+\b", spoken)                 # TestMu, GitHub
    for m in re.finditer(r"(?:from|featuring|with speakers from|like)\s+((?:[A-Z][\w.&]+(?:\s[A-Z][\w.&]+)?(?:,\s*|\s+and\s+|,\s*and\s+)?){2,10})", spoken):
        words += [w.strip(" ,.") for w in re.split(r",|\band\b", m.group(1)) if w.strip(" ,.")]
    generic = {"session", "sessions", "clips", "clip", "conference", "campaign", "talks", "keynotes", "shorts", "reels",
               "highlights", "moments", "official", "the", "and", "more", "youtube", "tiktok", "linkedin", "instagram", "facebook"}
    for w in re.findall(r"[A-Z][\w&]+(?:\s[A-Z][\w&]+)?", name or ""):
        if len(w) > 2 and not all(x.lower() in generic for x in w.split()):
            words.append(w)
    out = []
    for w in words:
        w = w.strip()
        if not w or all(x.lower() in generic for x in w.split()) or len(w) > 30:
            continue
        if w.lower() not in {o.lower() for o in out}:
            out.append(w)
    # a longer name that only adds a generic word ("TestMu Conference") is covered by the shorter one
    return out[:20]


_LOOK_STOP = _STOP | set("""answer stop something speaker speakers rethink worth former job find asked whole assumes
comments question questions send think thinking said says makes make made want wants going coming looking looks
your youre they them them what which where when while after before again still""".split())


def look_keywords(t: str, vocab=None) -> list[str]:
    """What the brief wants clips about: "agents", "testing", "developers", "future"..."""
    zone = _sections(t, r"what to do", r"summary", r"what to look for", r"look for", r"what we want", size=800) or t[:1500]
    zone = re.sub(r"https?://\S+|[#@][\w.]+", " ", zone)
    names = {w.lower() for v in (vocab or []) for w in re.findall(r"[A-Za-z]+", v)}
    counts: dict[str, int] = {}
    for w in re.findall(r"[A-Za-z][A-Za-z'-]{3,}", zone):
        k = w.lower().strip("'-")
        if k in _LOOK_STOP or k in names or k.startswith("http") or k.endswith("'s"):
            continue
        counts[k] = counts.get(k, 0) + 1
    ranked = sorted(counts, key=lambda k: (-counts[k], zone.lower().find(k)))
    out = ranked[:10]
    if re.search(r"\bAI\b", zone) and "ai" not in out:
        out.insert(0, "AI")
    return out


def extract(text: str, name: str = "", hashtags=None) -> dict:
    t = (text or "").replace("\r", "")
    a, b = clip_length(t)
    low = t.lower()
    out = {
        "mentions": mentions(t), "desc_links": description_links(t), "caption_examples": caption_examples(t),
        "vocab": vocabulary(t, name, hashtags), "keep_logo": bool(re.search(r"(crop|cover|remove|blur)[^.\n]{0,60}logo|logo[^.\n]{0,60}(crop|cover|remove)", low)),
        "credit_speaker": bool(re.search(r"credit[^.\n]{0,60}speaker|speaker[^.\n]{0,60}credit|remove credit", low)),
    }
    out["look_keywords"] = look_keywords(t, out["vocab"])
    if a or b:
        out["brief_len"] = [a, b]
        out["clip_min"], out["clip_max"] = pick_length(a, b)
    return out


def summary(x: dict) -> str:
    """One line saying what was set from the brief."""
    bits = []
    if x.get("clip_min"):
        a, b = x.get("brief_len") or [None, None]
        bits.append(f"clips {x['clip_min']} to {x['clip_max']} s" + (f" (brief: {a or 0} to {b or 'any'} s)" if a or b else ""))
    if x.get("mentions"):
        nice = {"youtube": "YouTube", "tiktok": "TikTok", "x": "X", "instagram": "Instagram", "facebook": "Facebook"}
        bits.append("tags " + ", ".join(f"{h} on {nice.get(p, p)}" for p, h in x["mentions"].items()))
    if x.get("desc_links"):
        bits.append("link in every YouTube description")
    if x.get("credit_speaker"):
        bits.append("speaker credit in descriptions")
    if x.get("keep_logo"):
        bits.append("full-frame layout so the logo stays in view")
    if x.get("vocab"):
        bits.append("spells " + ", ".join(x["vocab"][:6]) + (" and more" if len(x["vocab"]) > 6 else "") + " correctly in subtitles")
    return ("Set from the brief: " + "; ".join(bits) + ".") if bits else ""


# ---------------------------------------------------------------- spelling fixes after transcription
def _split_camel(w: str) -> list[str]:
    return re.findall(r"[A-Z][a-z]*|[a-z]+|\d+", w)


def fixer(vocab: list[str]):
    """Returns fix(text) that writes the brand names the way the brief does: "test mu conf" -> "TestMu Conf"."""
    rules = []
    for term in vocab or []:
        if " " in term:
            rules.append((re.compile(r"(?<![\w])" + r"\s+".join(map(re.escape, term.split())) + r"(?![\w])", re.I), term))
            continue
        parts = _split_camel(term)
        if len(parts) >= 2:
            joined = r"\s*-?\s*".join(map(re.escape, parts))
            rules.append((re.compile(rf"(?<![\w]){joined}(?![\w])", re.I), term))
            # a short last part is often misheard (TestMu -> "test me"): only fix it next to words that give it away
            if len(parts[-1]) <= 3:
                loose = r"\s*".join(map(re.escape, parts[:-1])) + rf"\s+{parts[-1][0]}\w{{0,2}}"
                rules.append((re.compile(rf"(?<![\w]){loose}(?=\s*(?:conf|conference|ai|partner|community|summit|event)\b)", re.I), term))
                rules.append((re.compile(rf"(?<=this\s){loose}(?=\s*[?.!,])", re.I), term))
        else:
            rules.append((re.compile(rf"(?<![\w]){re.escape(term)}(?![\w])", re.I), term))

    def fix(s: str) -> str:
        for rx, term in rules:
            s = rx.sub(term, s or "")
        return s
    return fix


def fix_segments(segs: list[dict], vocab: list[str]) -> list[dict]:
    """Applies the spellings to transcript segments and their timed words (joining split words)."""
    if not vocab:
        return segs
    fix = fixer(vocab)
    for s in segs:
        s["text"] = fix(s.get("text", ""))
        words = s.get("words") or []
        i, out = 0, []
        while i < len(words):
            merged = False
            for n in (3, 2):
                if i + n <= len(words):
                    chunk = " ".join(w["w"] for w in words[i:i + n])
                    fixed = fix(chunk)
                    if fixed != chunk and " " not in fixed.strip(" .,!?"):
                        tail = re.sub(r"^.*?([.,!?]*)$", r"\1", chunk)
                        out.append({"s": words[i]["s"], "e": words[i + n - 1]["e"], "w": fixed.strip(" .,!?") + tail})
                        i += n
                        merged = True
                        break
            if not merged:
                w = dict(words[i])
                w["w"] = fix(w["w"])
                out.append(w)
                i += 1
        s["words"] = out
    return segs


def glossary(vocab: list[str]) -> str:
    """A hint for the transcriber about names it will hear."""
    return ("Names in this talk: " + ", ".join(vocab[:20]) + ".") if vocab else ""
