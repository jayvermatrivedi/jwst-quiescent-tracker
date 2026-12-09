#!/usr/bin/env python3
"""
Quenched early: a daily arXiv tracker for papers on massive quiescent / quenched
galaxies at z > 3 in the JWST era, observational and theoretical.

Every run (GitHub Actions, once a day):
  1. searches the arXiv API for papers on quiescent / quenched galaxies,
  2. keeps the ones about the early Universe (z >~ 3),
  3. labels each one Observation, Theory & simulation, or Both, and adds topic tags,
  4. saves everything to papers.json, which the website (index.html) reads,
  5. sends a phone notification through ntfy for each paper it hasn't seen before.

Standard library only, so it runs on a bare GitHub runner.

Usage:
  python3 fetch_papers.py               normal daily run
  python3 fetch_papers.py --backfill    re-scan everything since START_DATE
  python3 fetch_papers.py --refresh     re-check every tracked paper (journal refs, new versions)
  python3 fetch_papers.py --test-alert  also send a test notification to the phone
  python3 fetch_papers.py --no-alerts   never send notifications
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PAPERS_FILE = ROOT / "papers.json"
OVERRIDES_FILE = ROOT / "overrides.json"
STATUS_FILE = ROOT / "status.json"

# ----------------------------------------------------------------------------
# Settings you may want to change
# ----------------------------------------------------------------------------

START_DATE = "2022-07-01"  # JWST science operations began in July 2022
CATEGORIES = ["astro-ph.GA", "astro-ph.CO"]  # cross-lists are included
LOOKBACK_DAYS = 21  # daily runs re-scan this many days, so a missed run loses nothing
REFRESH_WEEKDAY = 6  # Sunday (UTC): re-check all tracked papers for journal refs
MAX_SINGLE_ALERTS = 6  # more new papers than this in one run -> one digest alert

# Words that must appear for arXiv to return a paper at all (title or abstract).
# The local filter below then decides whether it is about z > 3.
API_TERMS = [
    "abs:quiescent", "abs:quenched", "abs:quenching", 'abs:"post-starburst"',
    "abs:poststarburst", "abs:passive", "abs:dormant",
    "ti:quiescent", "ti:quenched", "ti:quenching", 'ti:"post-starburst"', "ti:poststarburst",
    "ti:passive", "ti:dormant",
]

ARXIV_API = os.environ.get("ARXIV_API", "https://export.arxiv.org/api/query")
NTFY_SERVER = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
NTFY_TOKEN = os.environ.get("NTFY_TOKEN", "").strip()  # only for protected topics
PAGE_SIZE = int(os.environ.get("ARXIV_PAGE_SIZE", "500"))
API_PAUSE = float(os.environ.get("ARXIV_PAUSE", "3.2"))  # arXiv asks for >= 3 s between calls
RETRY_BASE = float(os.environ.get("ARXIV_RETRY_BASE", "30"))  # seconds; doubles on each retry
USER_AGENT = "quenched-early-tracker/1.0 (personal research literature tracker)"

# ----------------------------------------------------------------------------
# arXiv API
# ----------------------------------------------------------------------------

NS = {
    "a": "http://www.w3.org/2005/Atom",
    "arxiv": "http://arxiv.org/schemas/atom",
    "os": "http://a9.com/-/spec/opensearch/1.1/",
}
_last_call = 0.0


def log(*parts):
    print(*parts, flush=True)


def api_get(params: dict, tries: int = 6) -> bytes:
    """GET the arXiv API politely, with retries and backoff."""
    global _last_call
    url = ARXIV_API + "?" + urllib.parse.urlencode(params)
    for attempt in range(tries):
        wait = _last_call + API_PAUSE - time.time()
        if wait > 0:
            time.sleep(wait)
        _last_call = time.time()
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=120) as resp:
                return resp.read()
        except urllib.error.HTTPError as err:
            if err.code == 400:
                raise RuntimeError(f"arXiv rejected the query: {err.read()[:300]!r}") from err
            delay = int(err.headers.get("Retry-After") or 0) or RETRY_BASE * 2 ** attempt
            log(f"  arXiv HTTP {err.code}; retrying in {delay}s")
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as err:
            delay = RETRY_BASE * 2 ** attempt
            log(f"  arXiv unreachable ({err}); retrying in {delay}s")
        time.sleep(min(delay, 300))
    raise RuntimeError("arXiv API did not answer after several attempts")


def _ws(text) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def parse_feed(xml_bytes: bytes):
    root = ET.fromstring(xml_bytes)
    total = int(root.findtext("os:totalResults", default="0", namespaces=NS) or 0)
    entries = []
    for e in root.findall("a:entry", NS):
        raw_id = e.findtext("a:id", default="", namespaces=NS)
        if "/api/errors" in raw_id:
            raise RuntimeError("arXiv error: " + _ws(e.findtext("a:summary", "", NS)))
        m = re.search(r"/abs/(.+?)(?:v(\d+))?$", raw_id.strip())
        if not m:
            continue
        prim = e.find("arxiv:primary_category", NS)
        links = {(l.get("title") or l.get("rel")): l.get("href") for l in e.findall("a:link", NS)}
        entries.append({
            "id": m.group(1),
            "version": int(m.group(2) or 1),
            "title": _ws(e.findtext("a:title", "", NS)),
            "abstract": _ws(e.findtext("a:summary", "", NS)),
            "authors": [_ws(a.findtext("a:name", "", NS)) for a in e.findall("a:author", NS)],
            "published": (e.findtext("a:published", "", NS) or "")[:10],
            "updated": (e.findtext("a:updated", "", NS) or "")[:10],
            "primary": prim.get("term") if prim is not None else "",
            "categories": [c.get("term") for c in e.findall("a:category", NS) if c.get("term")],
            "comment": _ws(e.findtext("arxiv:comment", "", NS)),
            "journal_ref": _ws(e.findtext("arxiv:journal_ref", "", NS)),
            "doi": _ws(e.findtext("arxiv:doi", "", NS)),
            "pdf": links.get("pdf", ""),
        })
    return total, entries


def base_query() -> str:
    terms = " OR ".join(API_TERMS)
    cats = " OR ".join(f"cat:{c}" for c in CATEGORIES)
    return f"({terms}) AND ({cats})"


def search_window(d1: dt.date, d2: dt.date) -> list[dict]:
    q = f"{base_query()} AND submittedDate:[{d1:%Y%m%d}0000 TO {d2:%Y%m%d}2359]"
    out, start, total, empty_retries = [], 0, None, 0
    while True:
        xml = api_get({
            "search_query": q, "start": start, "max_results": PAGE_SIZE,
            "sortBy": "submittedDate", "sortOrder": "ascending",
        })
        total, entries = parse_feed(xml)
        if not entries:
            # arXiv occasionally returns an empty page mid-way; retry a few times.
            if start < total and empty_retries < 3:
                empty_retries += 1
                continue
            break
        out.extend(entries)
        start += len(entries)
        if start >= total:
            break
    log(f"  {d1} to {d2}: {len(out)} candidates (arXiv reported {total})")
    return out


def fetch_ids(ids: list[str]) -> list[dict]:
    out = []
    for i in range(0, len(ids), 100):
        chunk = ids[i:i + 100]
        _, entries = parse_feed(api_get({"id_list": ",".join(chunk), "max_results": len(chunk)}))
        out.extend(entries)
    return out


def windows(start: dt.date, end: dt.date, days: int = 183):
    cur = start
    while cur <= end:
        nxt = min(cur + dt.timedelta(days=days - 1), end)
        yield cur, nxt
        cur = nxt + dt.timedelta(days=1)


# ----------------------------------------------------------------------------
# Relevance filter and labels
# ----------------------------------------------------------------------------

_UNICODE = {"≳": ">", "≥": ">", "⩾": ">", "≲": "<", "≤": "<", "⩽": "<", "≈": "~",
            "∼": "~", "≃": "~", "≅": "~", "−": "-", "–": "-", "—": "-",
            " ": " ", " ": " ", " ": " "}


def normalise(text: str) -> str:
    """Lower-case plain text with LaTeX relations turned into = ~ < >."""
    t = text
    for k, v in _UNICODE.items():
        t = t.replace(k, v)
    t = re.sub(r"\\(?:gtrsim|gtrapprox|geqslant|geq|ge|gt|succsim)(?![A-Za-z])", ">", t)
    t = re.sub(r"\\(?:lesssim|lessapprox|leqslant|leq|le|lt|precsim)(?![A-Za-z])", "<", t)
    t = re.sub(r"\\(?:sim|approx|simeq|thicksim|cong)(?![A-Za-z])", "~", t)
    t = re.sub(r"\\(?:mathrm|textrm|rm|text|mathit|textit|it|bf|mathbf|textbf)(?![A-Za-z])", "", t)
    t = re.sub(r"\\[,;:! ]", " ", t)
    t = t.replace("&gt;", ">").replace("&lt;", "<")
    t = re.sub(r"[${}]", " ", t)
    return re.sub(r"\s+", " ", t).lower()


_NUM = r"(\d{1,2}(?:\.\d+)?)"
_ZSUB = r"(?:\s?_\s?(?:spec|phot|grism|best|est|sp|ph|s|p)|spec|phot)?"
_Z = r"(?<![a-z0-9_.\\])z" + _ZSUB
RE_Z_FWD = re.compile(_Z + r"\s?([=~<>]{1,3})\s?" + _NUM + r"(?:\s?(?:-|to)\s?" + _NUM + r")?(?![\d])")
RE_Z_RANGE = re.compile(_NUM + r"\s?(<[=~]?)\s?" + _Z + r"(?:\s?(<[=~]?)\s?" + _NUM + r")?")
RE_Z_WORD = re.compile(r"redshifts?\s(?:of\s|range\s|between\s|around\s|about\s|near\s)?(?:~\s?)?"
                       + _NUM + r"(?:\s?(?:-|to|and)\s?" + _NUM + r")?(?![\d.]|\s?(?:gyr|myr|per|%))")

RE_QUENCH = re.compile(
    r"quiescen|quench|post-?\s?starburst|dormant galax|passive(?:ly)?(?:\s(?:evolving|red))?\sgalax"
    r"|passive populations?|red (?:and|&) dead|(?:cessation|shut-?down|truncation) of (?:their |its |the )?"
    r"star[- ]formation|ceased (?:their |its )?(?:forming stars|star[- ]formation)|stopped forming stars")
RE_EARLY = re.compile(
    r"early universe|cosmic dawn|first (?:one|two|1|1\.5|2) ?(?:billion years|gyr)"
    r"|first billion years|\d+\s?(?:myr|million years) (?:after|of) the big bang"
    r"|(?:1|1\.\d+|2(?:\.[0-2]\d*)?)\s?(?:gyr|billion years) (?:after|of) the big bang"
    r"|universe (?:was |is )?(?:only |just |less than |<\s?|~\s?)?(?:\d{3}\s?(?:myr|million years)"
    r"|(?:1|1\.\d+|2(?:\.[0-2]\d*)?)\s?(?:gyr|billion years)) old")
RE_HIGHZ = re.compile(r"high[- ]?(?:redshift|z)(?![a-z])|distant universe|earliest (?:massive |quiescent |quenched )?galax")
RE_JWST = re.compile(r"\bjwst\b|james webb|\bwebb\b|nirspec|nircam|\bmiri\b|niriss")
RE_MASSIVE = re.compile(r"massive|10\^\s?1[0-2]")

THEORY_TERMS = [
    (r"simulat", 2), (r"semi-?\s?analytic", 3), (r"hydrodynamic", 2), (r"\btheor", 2),
    (r"analytic(?:al)? model|toy model|\bwe model\b|models? predict|we predict|prediction", 1),
    (r"illustris|\btng(?:50|100|300)?\b|\beagle\b|flamingo|magneticum|\bsimba\b|\bfire(?:-[23])?\b"
     r"|thesan|\bastrid\b|millennium|l-galaxies|\bgaea\b|\bshark\b|galacticus|universemachine"
     r"|santa cruz|meraxes|bluetides|sphinx|\bserra\b|\bflares\b|colibre|horizon-agn|newhorizon"
     r"|obelisk|\bfable\b|\bdragons\b", 3),
    (r"n-body|press-schechter|halo mass function|abundance matching|feedback-free|emulat", 1),
]
OBS_TERMS = [
    (r"spectroscop|\bspectr(?:um|a)\b", 2), (r"nirspec|nircam|\bmiri\b|niriss", 2),
    (r"photometr", 1), (r"\bmsa\b|\bprism\b|grating|g395|g235|g140", 1),
    (r"\bjades\b|\bceers\b|\bprimer\b|\brubies\b|\bexcels\b|\buncover\b|cosmos-web|cosmos-3d|\bfresco\b"
     r"|blue jay|\bglass\b|ngdeep|canucs|panoramic|\bminerva\b|\bjems\b|\bsmiles\b|deepdive|capers"
     r"|\bgo[- ]?\d{4}\b|\buds\b|\begs\b|goods|abell 2744|zf-|\bcosmos\b", 2),
    (r"\bwe (?:present|report|observe|obtain|detect|identify|confirm|measure)", 1),
    (r"\balma\b|noema|\bkeck\b|mosfire|\bvlt\b|kmos|subaru|chandra", 1),
    (r"spectroscopically confirm|\bconfirm", 1), (r"\bsample of\b", 1), (r"\bobserv", 1),
]
TAGS = [
    ("AGN & black holes", r"\bagns?\b|active galactic|black holes?|quasars?|\bsmbhs?\b|\blrds?\b|little red dot"),
    ("Feedback & outflows", r"feedback|outflow|winds?\b"),
    ("Star-formation histories", r"star[- ]formation histor|\bsfhs?\b|formation (?:time|epoch|redshift)|stellar ages?|\bburst"),
    ("Number densities & ΛCDM", r"number densit|abundance|lambda-?\s?cdm|λcdm|\\lambda\s?cdm|tension|halo mass function|baryon conversion|stellar mass function"),
    ("Spectroscopy", r"spectroscop|nirspec|balmer break|absorption lines?|\bspectr(?:um|a)\b"),
    ("Structure & kinematics", r"\bdis[ck]s?\b|morpholog|kinemat|velocity dispersion|dynamical mass|compact|effective radi|\bsizes?\b|rotation"),
    ("Environment & protoclusters", r"protocluster|overdens|environment|\bclusters?\b|\bgroups?\b|merger"),
    ("Dust & gas", r"\bdust|molecular gas|gas fraction|cold gas|\bco\b|\[c ?ii\]|interstellar|\bism\b"),
    ("Mini-quenching & low mass", r"mini-?\s?quench|low[- ]mass|\bdwarf|bursty|temporar|rejuvenat"),
    ("Post-starbursts", r"post-?\s?starburst"),
]


def redshift_mentions(t: str):
    """(low, high, kind) for every redshift written in normalised text t, in reading order."""
    out = []
    for m in RE_Z_FWD.finditer(t):
        op, a, b = m.group(1), float(m.group(2)), m.group(3)
        if ">" in op:
            out.append((m.start(), a, math.inf, "bound"))
        elif "<" in op:
            continue  # an upper limit alone says nothing about z > 3
        elif b:
            out.append((m.start(), a, float(b), "range"))
        else:
            out.append((m.start(), a, a, "point"))
    for m in RE_Z_RANGE.finditer(t):
        a, b = float(m.group(1)), m.group(4)
        out.append((m.start(), a, float(b), "range") if b else (m.start(), a, math.inf, "bound"))
    for m in RE_Z_WORD.finditer(t):
        a, b = float(m.group(1)), m.group(2)
        out.append((m.start(), a, float(b), "range") if b else (m.start(), a, a, "point"))
    out.sort()
    return [(lo, hi, k) for _, lo, hi, k in out if 0 <= lo <= 30 and lo <= hi]


def quoted_redshift(title: str, abstract: str):
    """The redshift a reader would quote for the paper: first z >= 3 in the title, else in the abstract."""
    for text in (title, abstract):
        zs = redshift_mentions(text)
        for lo, hi, k in zs:
            if k == "point" and 3 <= lo <= 20:
                return lo
    for text in (title, abstract):
        for lo, hi, k in redshift_mentions(text):
            if k == "range" and math.isfinite(hi) and hi >= 3 and hi <= 20:
                return (max(lo, 3) + hi) / 2
    return None


def score(t: str, terms) -> int:
    return sum(w * len(re.findall(p, t)) for p, w in terms)


def assess(paper: dict) -> dict:
    title = normalise(paper["title"])
    abstract = normalise(paper["abstract"])
    text = title + " . " + abstract
    # Quenching must be the topic, not a passing mention: in the title, or at least twice in the abstract.
    quench = bool(RE_QUENCH.search(title)) or len(RE_QUENCH.findall(abstract)) >= 2
    zs = redshift_mentions(text)
    # "z > 1" must not count as z > 3: a lower bound needs to be >= 3, a range needs its midpoint >= 3.
    z_hit = any(lo >= 3 if k != "range" else (lo + hi) / 2 >= 3 for lo, hi, k in zs)
    early = bool(RE_EARLY.search(text))
    highz = bool(RE_HIGHZ.search(text))
    jwst = bool(RE_JWST.search(text))
    massive = bool(RE_MASSIVE.search(text))
    keep = quench and (z_hit or early or (highz and (jwst or massive)))

    zq = quoted_redshift(title, normalise(paper["abstract"]))

    t_score, o_score = score(text, THEORY_TERMS), score(text, OBS_TERMS)
    if t_score >= 2 and t_score >= 2 * o_score:
        kind = "theory"
    elif o_score >= 2 * t_score or t_score < 2:
        kind = "observation"
    else:
        kind = "both"

    return {
        "keep": keep,
        "core": keep and bool(RE_QUENCH.search(title)),
        "type": kind,
        "tags": [name for name, pat in TAGS if re.search(pat, text)],
        "z": round(zq, 2) if zq is not None else None,
        "why": {"z": z_hit, "early": early, "highz": highz, "jwst": jwst, "t": t_score, "o": o_score},
    }


# ----------------------------------------------------------------------------
# Phone notifications (ntfy)
# ----------------------------------------------------------------------------

_DETEX = [
    (r"\\(?:sim|thicksim)(?![A-Za-z])", "~"), (r"\\approx(?![A-Za-z])", "≈"), (r"\\simeq(?![A-Za-z])", "≃"),
    (r"\\(?:gtrsim|gtsim)(?![A-Za-z])", "≳"), (r"\\(?:lesssim|lsim)(?![A-Za-z])", "≲"),
    (r"\\geq?(?![A-Za-z])", "≥"), (r"\\leq?(?![A-Za-z])", "≤"), (r"\\odot(?![A-Za-z])", "☉"),
    (r"\\(?:star|ast)(?![A-Za-z])", "*"), (r"\\times(?![A-Za-z])", "×"), (r"\\pm(?![A-Za-z])", "±"),
    (r"\\Lambda(?![A-Za-z])", "Λ"), (r"\\alpha(?![A-Za-z])", "α"), (r"\\beta(?![A-Za-z])", "β"),
    (r"\\gamma(?![A-Za-z])", "γ"), (r"\\mu(?![A-Za-z])", "μ"), (r"\\sigma(?![A-Za-z])", "σ"),
    (r"\\lambda(?![A-Za-z])", "λ"),
    (r"\\(?:mathrm|textrm|rm|text|mathit|textit|it|bf|mathbf|textbf|left|right)(?![A-Za-z])\s*", ""),
    (r"\\[,;:! ]", " "), (r"\\%", "%"), (r"\\&", "&"), (r"[${}]", ""), (r"\\([A-Za-z]+)", r"\1"),
]


def detex(s: str) -> str:
    for pat, rep in _DETEX:
        s = re.sub(pat, rep, s)
    return re.sub(r"\s+", " ", s).strip()


def short_authors(authors: list[str]) -> str:
    if not authors:
        return "Unknown authors"
    last = lambda n: n.split()[-1] if n.split() else n
    if len(authors) == 1:
        return authors[0]
    if len(authors) == 2:
        return f"{last(authors[0])} & {last(authors[1])}"
    return f"{last(authors[0])} et al."


TYPE_LABEL = {"observation": "Observation", "theory": "Theory & simulation", "both": "Observation + theory"}


def site_url() -> str:
    if os.environ.get("SITE_URL"):
        return os.environ["SITE_URL"].rstrip("/") + "/"
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if "/" not in repo:
        return ""
    owner, name = repo.split("/", 1)
    if name.lower() == f"{owner.lower()}.github.io":
        return f"https://{owner.lower()}.github.io/"
    return f"https://{owner.lower()}.github.io/{name}/"


def ntfy_publish(payload: dict) -> bool:
    if not NTFY_TOPIC:
        return False
    payload = {"topic": NTFY_TOPIC, **payload}
    headers = {"Content-Type": "application/json", "User-Agent": USER_AGENT}
    if NTFY_TOKEN:
        headers["Authorization"] = f"Bearer {NTFY_TOKEN}"
    req = urllib.request.Request(NTFY_SERVER + "/", data=json.dumps(payload).encode(),
                                 headers=headers, method="POST")
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                resp.read()
            return True
        except (urllib.error.URLError, TimeoutError, OSError) as err:
            log(f"  notification failed ({err}); retrying")
            time.sleep(3 * (attempt + 1))
    return False


def alert_paper(p: dict, site: str) -> bool:
    abs_url = f"https://arxiv.org/abs/{p['id']}"
    snippet = detex(p["abstract"])
    if len(snippet) > 320:
        snippet = snippet[:320].rsplit(" ", 1)[0] + "…"
    actions = [{"action": "view", "label": "PDF", "url": f"https://arxiv.org/pdf/{p['id']}"}]
    if site:
        actions.append({"action": "view", "label": "Tracker", "url": f"{site}#p-{p['id']}"})
    tags = {"observation": ["telescope"], "theory": ["computer"], "both": ["telescope", "computer"]}[p["type"]]
    return ntfy_publish({
        "title": detex(p["title"])[:250],
        "message": f"{short_authors(p['authors'])}, {TYPE_LABEL[p['type']]}\n\n{snippet}",
        "click": abs_url,
        "tags": tags,
        "actions": actions,
    })


def alert_digest(papers: list[dict], site: str) -> bool:
    lines = [f"• {detex(p['title'])} ({short_authors(p['authors'])})" for p in papers[:8]]
    if len(papers) > 8:
        lines.append(f"…and {len(papers) - 8} more")
    return ntfy_publish({
        "title": f"{len(papers)} new papers on early quenched galaxies",
        "message": "\n".join(lines),
        "click": site or "https://arxiv.org/list/astro-ph.GA/new",
        "tags": ["telescope"],
    })


# ----------------------------------------------------------------------------
# Storage
# ----------------------------------------------------------------------------


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except json.JSONDecodeError as err:
        sys.exit(f"{path.name} is not valid JSON: {err}")


def save_papers(db: dict, meta: dict):
    papers = sorted(db.values(), key=lambda p: (p["published"], p["id"]), reverse=True)
    PAPERS_FILE.write_text(json.dumps({"meta": meta, "papers": papers}, ensure_ascii=False, indent=1) + "\n",
                           encoding="utf-8")


def record(entry: dict, info: dict, added: str) -> dict:
    keep = ("id", "version", "title", "authors", "abstract", "published", "updated",
            "primary", "categories", "comment", "journal_ref", "doi")
    rec = {k: entry[k] for k in keep}
    rec.update(type=info["type"], tags=info["tags"], core=info["core"], z=info["z"], added=added)
    return rec


# ----------------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------------


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--backfill", action="store_true", help="re-scan everything since START_DATE")
    ap.add_argument("--refresh", action="store_true", help="re-check every tracked paper")
    ap.add_argument("--no-alerts", action="store_true", help="never send phone notifications")
    ap.add_argument("--test-alert", action="store_true", help="send a test notification")
    args = ap.parse_args()

    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    now_iso = now.isoformat().replace("+00:00", "Z")
    today = now.date()
    site = site_url()

    stored = load_json(PAPERS_FILE, {"meta": {}, "papers": []})
    meta = stored.get("meta", {})
    db = {p["id"]: p for p in stored.get("papers", [])}
    ov = load_json(OVERRIDES_FILE, {})
    include = {str(i).strip() for i in ov.get("include", []) if str(i).strip()}
    exclude = {str(i).strip() for i in ov.get("exclude", []) if str(i).strip()}
    forced_type = {str(k).strip(): v for k, v in ov.get("type", {}).items() if v in TYPE_LABEL}

    first_run = not db
    full_scan = first_run or args.backfill or not meta.get("backfill_done")
    start = dt.date.fromisoformat(START_DATE)
    scan = list(windows(start, today)) if full_scan else [(today - dt.timedelta(days=LOOKBACK_DAYS), today)]

    log(f"Quenched early tracker, {now_iso}")
    log(f"{len(db)} papers stored; {'full scan since ' + START_DATE if full_scan else 'scanning the last %d days' % LOOKBACK_DAYS}")

    fetched, failures = {}, 0
    for d1, d2 in scan:
        try:
            for e in search_window(d1, d2):
                fetched[e["id"]] = e
        except Exception as err:
            failures += 1
            log(f"  {d1} to {d2}: FAILED ({err})")
            if failures >= 2:
                log("Stopping here because arXiv seems to be down. The next run picks up the rest.")
                break

    if failures and not fetched:
        log("arXiv could not be reached at all; nothing changed.")
        write_status(now_iso, db, [], failed=True)
        return 1

    refresh = args.refresh or (not full_scan and today.weekday() == REFRESH_WEEKDAY)
    wanted = [i for i in include if i not in fetched and i not in db]
    if refresh:
        wanted += [i for i in db if i not in fetched]
    if wanted:
        log(f"Fetching {len(wanted)} papers by ID{' (weekly refresh)' if refresh else ''}")
        try:
            for e in fetch_ids(wanted):
                fetched[e["id"]] = e
        except Exception as err:
            log(f"  fetch by ID failed ({err}); will retry next run")

    recent_cutoff = (today - dt.timedelta(days=LOOKBACK_DAYS)).isoformat()
    new_papers, dropped = [], 0
    for aid, e in fetched.items():
        if aid in exclude:
            continue
        info = assess(e)
        if aid in db and not (info["keep"] or aid in include):
            # Re-checked against the current filter and no longer passes (e.g. after a filter change).
            del db[aid]
            dropped += 1
        elif aid in db:
            db[aid] = record(e, info, db[aid].get("added", now_iso))
        elif info["keep"] or aid in include:
            db[aid] = record(e, info, now_iso)
            if e["published"] >= recent_cutoff and aid not in include:
                new_papers.append(db[aid])
            log(f"  + {aid} [{info['type']}] {detex(e['title'])[:90]}")

    # Stored papers arXiv didn't return this run are re-checked from their saved title and
    # abstract, so a filter change applies to the whole archive even when arXiv is rate-limiting.
    for aid, p in list(db.items()):
        if aid in fetched or aid in include:
            continue
        if not assess(p)["keep"]:
            del db[aid]
            dropped += 1

    for aid in exclude:
        db.pop(aid, None)
    for aid, kind in forced_type.items():
        if aid in db:
            db[aid]["type"] = kind

    meta.update(
        title="Quenched early",
        start_date=START_DATE,
        categories=CATEGORIES,
        # A full scan that lost a window stays unfinished, so the next run scans everything again.
        backfill_done=(failures == 0) if full_scan else bool(meta.get("backfill_done")),
        last_change=now_iso if new_papers or first_run else meta.get("last_change", now_iso),
    )
    save_papers(db, meta)
    log(f"{len(db)} papers tracked, {len(new_papers)} new and recent this run, "
        f"{dropped} dropped by the current filter, {len(fetched)} candidates checked")

    # ---- notifications
    sent = 0
    if not args.no_alerts:
        if not NTFY_TOPIC:
            log("NTFY_TOPIC is not set, so no phone alerts were sent.")
        else:
            if args.test_alert:
                sent += ntfy_publish({
                    "title": "Test alert from your tracker",
                    "message": f"Alerts are working. {len(db)} papers are on the tracker.",
                    "click": site or "https://arxiv.org", "tags": ["white_check_mark"],
                })
            if first_run:
                sent += ntfy_publish({
                    "title": "Your paper tracker is live",
                    "message": f"Loaded {len(db)} papers since {START_DATE}. "
                               "Each new one will show up here as it appears on arXiv.",
                    "click": site or "https://arxiv.org", "tags": ["telescope"],
                })
            elif len(new_papers) > MAX_SINGLE_ALERTS:
                sent += alert_digest(new_papers, site)
            else:
                for p in sorted(new_papers, key=lambda p: p["published"]):
                    sent += alert_paper(p, site)
            log(f"{sent} notification(s) sent")

    write_status(now_iso, db, new_papers, failed=failures > 0)
    write_summary(new_papers, len(db), first_run)
    return 0


def write_status(now_iso: str, db: dict, new_papers: list, failed: bool):
    STATUS_FILE.write_text(json.dumps({
        "last_checked": now_iso, "total": len(db),
        "new_this_run": len(new_papers), "partial_failure": failed,
    }) + "\n", encoding="utf-8")


def write_summary(new_papers: list, total: int, first_run: bool):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    lines = [f"### {total} papers tracked", ""]
    if first_run:
        lines.append("First run: the archive was filled silently.")
    elif new_papers:
        lines += [f"- [{detex(p['title'])}](https://arxiv.org/abs/{p['id']}), {short_authors(p['authors'])}"
                  for p in new_papers]
    else:
        lines.append("No new papers today.")
    with open(path, "a", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


if __name__ == "__main__":
    sys.exit(main())
