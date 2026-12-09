#!/usr/bin/env python3
"""
State of the field: asks Claude to read every abstract in papers.json and write a
synthesis of where research on early massive quiescent galaxies stands (the
observational picture, the competing models, what they explain and how, and what
is still open). The result goes to summary.json, which the website shows behind
its "State of the field" button.

The synthesis is regenerated when the paper list has changed and the last one is
at least REFRESH_DAYS old, or when --force is given. It needs an ANTHROPIC_API_KEY
(a repository secret in GitHub Actions); without one it does nothing.

Usage:
  python3 summarize_field.py           regenerate if due
  python3 summarize_field.py --force   regenerate now
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PAPERS_FILE = ROOT / "papers.json"
SUMMARY_FILE = ROOT / "summary.json"

MODEL = os.environ.get("SUMMARY_MODEL", "claude-opus-5-5")
EFFORT = os.environ.get("SUMMARY_EFFORT", "high")
REFRESH_DAYS = int(os.environ.get("SUMMARY_REFRESH_DAYS", "7"))

ID_RE = re.compile(r"^\d{4}\.\d{4,5}$")

_cite = {"type": "array", "items": {"type": "string"},
         "description": "arXiv IDs (like 2404.05683) of the papers in the corpus that support this item"}


def _obj(props: dict) -> dict:
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


SCHEMA = _obj({
    "headline": {"type": "string",
                 "description": "3-5 sentences: the bottom line on where the field stands today"},
    "status": {"type": "array", "description": "The current observational picture, most important first",
               "items": _obj({"point": {"type": "string"}, "detail": {"type": "string"}, "papers": _cite})},
    "models": {"type": "array", "description": "The physical models and simulations proposed to form and quench these galaxies",
               "items": _obj({"name": {"type": "string"}, "mechanism": {"type": "string"},
                              "explains": {"type": "string"}, "struggles": {"type": "string"}, "papers": _cite})},
    "explained": {"type": "array", "description": "Observed facts that now have an accepted or favoured explanation",
                  "items": _obj({"finding": {"type": "string"}, "how": {"type": "string"}, "papers": _cite})},
    "open_questions": {"type": "array", "description": "Unresolved questions and tensions",
                       "items": _obj({"question": {"type": "string"}, "why_open": {"type": "string"},
                                      "would_settle_it": {"type": "string"}, "papers": _cite})},
    "recent_shifts": {"type": "array", "description": "How the consensus has moved over the last 12 months",
                      "items": _obj({"shift": {"type": "string"}, "papers": _cite})},
})

SYSTEM = """You are an expert extragalactic astronomer writing a critical, up-to-date review of research on \
massive quiescent and quenched galaxies at z >~ 3 (the JWST era), for a PhD researcher in the field.

You are given the abstracts of every paper an automated arXiv tracker has collected, oldest first. \
Write the review only from these abstracts. Rules:
- Ground every statement in the abstracts and cite the supporting papers by their arXiv IDs, using only IDs from the list.
- The tracker selects papers automatically, so a few are off-topic (local dwarfs, quasars, low-redshift work). Ignore those.
- Be specific and quantitative where the abstracts are: redshifts, stellar masses, formation and quenching times, \
number densities, the size of any discrepancy with models.
- Separate spectroscopically confirmed results from photometric candidates, and say where papers disagree.
- For each model, say what physical mechanism it invokes, what it reproduces, and where it fails.
- Prefer recent results when they supersede older ones, and say so.
- Write in plain, precise prose for a specialist. No hype. You may use LaTeX between $ signs for symbols \
such as $M_\\star$ or $z \\gtrsim 3$.
- Aim for about 5-8 items in each list, each one or a few sentences."""


def corpus(papers: list[dict]) -> str:
    lines = []
    for p in sorted(papers, key=lambda p: (p["published"], p["id"])):
        first = p["authors"][0].split()[-1] if p.get("authors") else "Anon"
        who = first + (" et al." if len(p.get("authors", [])) > 1 else "")
        z = f", z~{p['z']}" if p.get("z") is not None else ""
        lines.append(f"[{p['id']}] {p['published'][:7]} | {p['type']}{z} | {who}\n"
                     f"Title: {p['title']}\nAbstract: {p['abstract']}\n")
    return "\n".join(lines)


def fingerprint(papers: list[dict]) -> str:
    return hashlib.sha256(",".join(sorted(p["id"] for p in papers)).encode()).hexdigest()[:16]


def due(papers: list[dict], force: bool) -> bool:
    if force or not SUMMARY_FILE.exists():
        return True
    try:
        old = json.loads(SUMMARY_FILE.read_text(encoding="utf-8"))
        age = dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(old["generated"].replace("Z", "+00:00"))
    except (ValueError, KeyError, json.JSONDecodeError):
        return True
    if old.get("fingerprint") == fingerprint(papers):
        print("The paper list hasn't changed since the last synthesis; nothing to do.")
        return False
    if age < dt.timedelta(days=REFRESH_DAYS):
        print(f"Last synthesis is {age.days} day(s) old; the next one is due after {REFRESH_DAYS} days.")
        return False
    return True


def clean_citations(data, known: set[str]):
    """Drop any arXiv ID the model cited that is not in the corpus."""
    dropped = 0
    for key, val in data.items():
        if isinstance(val, list):
            for item in val:
                if isinstance(item, dict) and "papers" in item:
                    ids = [re.sub(r"(?i)^arxiv:|v\d+$", "", s.strip()) for s in item["papers"]]
                    keep = list(dict.fromkeys(i for i in ids if ID_RE.match(i) and i in known))
                    dropped += len(ids) - len(keep)
                    item["papers"] = keep
    return dropped


def generate(papers: list[dict]) -> tuple[dict, str]:
    import anthropic  # imported here so the script can say "no key" without the package installed

    client = anthropic.Anthropic()
    user = (f"Here are the {len(papers)} papers the tracker holds, as of "
            f"{dt.date.today():%d %B %Y}.\n\n{corpus(papers)}\n\n"
            "Write the review of the current state of the field.")
    with client.beta.messages.stream(
        model=MODEL,
        max_tokens=64000,
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        thinking={"type": "adaptive"},
        output_config={"effort": EFFORT, "format": {"type": "json_schema", "schema": SCHEMA}},
        system=SYSTEM,
        messages=[{"role": "user", "content": user}],
    ) as stream:
        msg = stream.get_final_message()

    if msg.stop_reason == "refusal":
        raise RuntimeError(f"Claude declined the request: {getattr(msg, 'stop_details', None)}")
    if msg.stop_reason == "max_tokens":
        raise RuntimeError("The synthesis was cut off at the output limit.")
    text = next((b.text for b in msg.content if b.type == "text"), "")
    data = json.loads(text)
    u = msg.usage
    print(f"Model {msg.model}: {u.input_tokens} input tokens, {u.output_tokens} output tokens")
    return data, msg.model


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--force", action="store_true", help="regenerate even if the last synthesis is recent")
    args = ap.parse_args()

    if not (os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")):
        print("ANTHROPIC_API_KEY is not set, so the State of the field synthesis was skipped.")
        return 0

    papers = json.loads(PAPERS_FILE.read_text(encoding="utf-8")).get("papers", [])
    if not papers:
        print("No papers yet; nothing to summarise.")
        return 0
    if not due(papers, args.force):
        return 0

    print(f"Writing the State of the field synthesis from {len(papers)} abstracts with {MODEL}…")
    data, model = generate(papers)
    dropped = clean_citations(data, {p["id"] for p in papers})
    if dropped:
        print(f"Removed {dropped} citation(s) to papers not in the corpus.")
    data["meta"] = {
        "generated": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "n_papers": len(papers),
        "model": model,
    }
    out = {"generated": data["meta"]["generated"], "fingerprint": fingerprint(papers), **data}
    SUMMARY_FILE.write_text(json.dumps(out, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print("Saved summary.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
