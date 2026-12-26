#!/usr/bin/env python3
"""
Midnight Watch shadow forecast.

Runs beside the public v1 clock (brain.py) without touching it. Instead of
measuring "danger today", it forecasts the next official Doomsday Clock
setting announced by the Bulletin of the Atomic Scientists.

Method:
  1. Five domain scores track change since the last official statement
     (-2 much better, +2 much worse), weighted by the board's priorities.
  2. Once a day Groq reads the same headlines v1 used and argues, per
     domain, what got worse, what got better, and what is already counted
     in the baseline. It may propose only small score deltas, with cites.
  3. Deterministic code validates and clamps the deltas, updates the
     scores, and maps the weighted score to a probability distribution
     over the next official setting, with board inertia built in.

Output goes only to data/shadow/. The public site does not read it.
Groq only: the Gemini backup in brain.py is not working, so shadow mode
does not depend on it. Standard library only; no extra dependencies.

Usage:
  python shadow.py            # real run (needs GROQ_API_KEY)
  python shadow.py --dry-run  # no AI call, zero deltas, write files
  python shadow.py --seed     # reset state to the 24 Dec 2026 seed scores
  python shadow.py --date YYYY-MM-DD
"""

import argparse
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
SHADOW_DIR = DATA_DIR / "shadow"
STATE_FILE = SHADOW_DIR / "state.json"
LATEST_FILE = SHADOW_DIR / "latest.json"
HISTORY_FILE = SHADOW_DIR / "history.json"
COMPARISON_FILE = SHADOW_DIR / "comparison.json"
V1_LATEST = DATA_DIR / "latest.json"

ANCHOR_SECONDS = 85
ANCHOR_DATE = "2026-01-27"
NEXT_ANNOUNCEMENT = "2027-01-26"

DOMAINS = {
    "nuclear": {"label": "Nuclear and wars involving nuclear powers", "weight": 0.40},
    "climate": {"label": "Climate", "weight": 0.20},
    "ai": {"label": "AI and disruptive technology", "weight": 0.15},
    "bio": {"label": "Biological threats", "weight": 0.10},
    "leadership": {"label": "Leadership and international cooperation", "weight": 0.15},
}

# Seed scores assessed on 24 Dec 2026 against the January 2026 statement.
SEED_SCORES = {"nuclear": 1.4, "climate": 1.2, "ai": 1.0, "bio": 0.4, "leadership": 1.1}
SEED_DATE = "2026-12-24"
SEED_NOTES = {
    "nuclear": "New START expired Feb 2026; US-Iran war and blockade; Ukraine war continues. No nuclear use or test.",
    "climate": "2026 near/above 1.5C, record emissions, COP31 ended without a pact.",
    "ai": "Military AI accelerating, models hacking in tests, no binding autonomous-weapons rules.",
    "bio": "Ebola/Nipah/H5N1 activity, partly offset by bioweapons-verification progress.",
    "leadership": "Failure-of-leadership pattern continued; mediation channels still open.",
}

SCORE_MIN, SCORE_MAX = -2.0, 2.0
MAX_DAILY_DELTA = 0.15        # per domain, per day
MAX_DAILY_WEIGHTED = 0.10     # total weighted score move per day

# Forecast buckets: (key, label, representative seconds)
BUCKETS = [
    ("back", "86s or more (move back)", 87.0),
    ("hold", "85s (hold)", 85.0),
    ("83_84", "83-84s", 83.5),
    ("81_82", "81-82s", 81.5),
    ("80", "80s", 80.0),
    ("79_or_closer", "79s or closer", 78.0),
]

# Calibration anchors: weighted worsening score -> bucket probabilities (%).
# Derived from the 2016-2026 backtest: strong board inertia at low scores,
# symbolic landing spots (especially 80) at high scores. The 1.155 anchor
# is the 24 Dec 2026 seed forecast.
CALIBRATION = [
    (-1.0, [35, 50, 10, 3, 1.5, 0.5]),
    (0.0, [15, 62, 13, 6, 3, 1]),
    (0.6, [8, 45, 20, 15, 9, 3]),
    (1.155, [5, 25, 15, 20, 30, 5]),
    (2.0, [1, 8, 10, 21, 35, 25]),
]


def log(msg):
    print(f"[shadow] {msg}", flush=True)


def clamp(x, lo, hi):
    return max(lo, min(hi, x))


def weighted_score(scores):
    return sum(scores[d] * DOMAINS[d]["weight"] for d in DOMAINS)


def distribution(score):
    """Map weighted worsening score to bucket probabilities (sum to 1).

    Interpolates in log-probability space between calibration anchors, so
    probabilities move smoothly and never hit zero."""
    s = clamp(score, CALIBRATION[0][0], CALIBRATION[-1][0])
    for (s0, p0), (s1, p1) in zip(CALIBRATION, CALIBRATION[1:]):
        if s0 <= s <= s1:
            t = 0.0 if s1 == s0 else (s - s0) / (s1 - s0)
            logs = [math.log(a) * (1 - t) + math.log(b) * t for a, b in zip(p0, p1)]
            break
    else:
        logs = [math.log(p) for p in CALIBRATION[-1][1]]
    exps = [math.exp(x) for x in logs]
    total = sum(exps)
    return [e / total for e in exps]


def forecast(scores):
    score = weighted_score(scores)
    probs = distribution(score)
    expected = sum(p * b[2] for p, b in zip(probs, BUCKETS))
    mode = BUCKETS[max(range(len(probs)), key=lambda i: probs[i])]
    return {
        "weighted_score": round(score, 3),
        "expected_seconds": round(expected, 1),
        "most_likely": {"bucket": mode[0], "label": mode[1],
                        "probability": round(max(probs), 3)},
        "probabilities": [
            {"bucket": b[0], "label": b[1], "probability": round(p, 3)}
            for b, p in zip(BUCKETS, probs)
        ],
        "direction": {
            "closer": round(sum(probs[2:]), 3),
            "hold": round(probs[1], 3),
            "back": round(probs[0], 3),
        },
    }


def seed_state():
    return {
        "anchor_seconds": ANCHOR_SECONDS,
        "anchor_date": ANCHOR_DATE,
        "next_announcement": NEXT_ANNOUNCEMENT,
        "scores": dict(SEED_SCORES),
        "notes": dict(SEED_NOTES),
        "seeded": SEED_DATE,
        "last_updated": SEED_DATE,
        "evidence_log": [],
    }


def load_json(path, default):
    try:
        return json.loads(path.read_text())
    except Exception:
        return default


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    tmp.replace(path)  # atomic: a crash never leaves a half-written file


# ----------------------------------------------------------------------------
# Daily evidence update (Groq argues, code decides)
# ----------------------------------------------------------------------------

def extract_json(text):
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", text, re.S)
        if m:
            return json.loads(m.group(0))
        raise


def ask_groq(system, user, max_tokens=2500):
    key = os.environ.get("GROQ_API_KEY")
    if not key:
        raise RuntimeError("GROQ_API_KEY not set")
    url = os.environ.get("GROQ_BASE_URL", "https://api.groq.com/openai/v1") + "/chat/completions"
    model = os.environ.get("GROQ_MODEL", "openai/gpt-oss-120b")
    errors = []
    for attempt in range(3):
        body = {
            "model": model,
            "temperature": 0.3,
            "max_tokens": max_tokens,
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": user}],
        }
        if attempt == 0:
            body["response_format"] = {"type": "json_object"}
        if "gpt-oss" in model:
            body["reasoning_effort"] = "low"
        req = urllib.request.Request(
            url,
            data=json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {key}",
                     "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                content = json.loads(r.read())["choices"][0]["message"]["content"]
            return extract_json(content)
        except urllib.error.HTTPError as ex:
            detail = ex.read().decode(errors="replace")[:300]
            if ex.code == 429:
                wait = 20 * (attempt + 1)
                log(f"groq rate-limited, waiting {wait}s")
                time.sleep(wait)
                continue
            errors.append(f"HTTP {ex.code}: {detail}")
            log(f"groq attempt {attempt + 1} failed: {errors[-1]}")
            time.sleep(3)
        except Exception as ex:
            errors.append(str(ex)[:200])
            log(f"groq attempt {attempt + 1} failed: {errors[-1]}")
            time.sleep(3)
    raise RuntimeError("Groq failed: " + "; ".join(errors))


def ask_evidence(state, v1):
    headlines = v1.get("headlines", [])
    news = "\n".join(
        f"[{h.get('id')}] ({h.get('tag')}, {h.get('source')}) {h.get('title')}"
        for h in headlines
    ) or "(no headlines in today's v1 reading)"
    experts = "\n".join(
        f"- {e.get('role')}: vote {e.get('vote')}, score {e.get('score')}: {e.get('say')}"
        for e in v1.get("experts", [])
    )
    scores_block = "\n".join(
        f"- {d} ({DOMAINS[d]['label']}, weight {DOMAINS[d]['weight']:.0%}): "
        f"score {state['scores'][d]:+.2f}. {state['notes'].get(d, '')}"
        for d in DOMAINS
    )
    system = f"""You help forecast the next official Doomsday Clock setting, announced {NEXT_ANNOUNCEMENT}.
The Bulletin set the clock to {ANCHOR_SECONDS} seconds on {ANCHOR_DATE}, citing failure of leadership,
New START expiring, record climate trends, AI risks and biosecurity concerns. That statement is the
baseline: everything true then is already counted. Five domain scores track change SINCE then,
from -2 (much better) to +2 (much worse).

Your job is evidence, not arithmetic. For each domain, argue briefly what got worse, what got better,
and what is already counted in the baseline. Then propose a small score delta for today only:
- Most days the honest delta is 0 in every domain. Daily headlines rarely change a yearly judgement.
- A nonzero delta needs a cited headline showing a genuinely new development: a treaty collapsing or
  being signed, a war starting or a ceasefire holding, a nuclear test, a climate summit outcome,
  a major AI incident or binding rule, an outbreak crossing borders or being contained.
- Ongoing wars, routine tension, familiar warnings and scheduled events are already counted: delta 0.
- Deltas are between -0.15 and +0.15. Reserve 0.15 for a development the Bulletin would name in its
  next statement. Never invent events; use only the headlines given. Cite by [number].

Return ONLY JSON:
{{"domains": {{"nuclear": {{"delta": 0.0, "worse": "<short>", "better": "<short>", "already_counted": "<short>", "cites": [numbers]}},
"climate": {{...}}, "ai": {{...}}, "bio": {{...}}, "leadership": {{...}}}},
"summary": "<one calm sentence: did today change the forecast, and why>"}}"""
    user = (f"Current domain scores:\n{scores_block}\n\n"
            f"Today's v1 expert views:\n{experts}\n\n"
            f"Today's headlines:\n{news}")
    return ask_groq(system, user)


def apply_evidence(state, evidence, valid_cites):
    """Validate and clamp proposed deltas. Returns (new_scores, applied)."""
    proposed = {}
    domains = evidence.get("domains", {}) if isinstance(evidence, dict) else {}
    for d in DOMAINS:
        entry = domains.get(d, {}) if isinstance(domains, dict) else {}
        try:
            delta = float(entry.get("delta", 0) or 0)
        except (TypeError, ValueError):
            delta = 0.0
        cites = [int(c) for c in entry.get("cites", [])
                 if str(c).isdigit() and int(c) in valid_cites]
        if delta != 0 and not cites:
            delta = 0.0  # rule: no move without a headline
        proposed[d] = {"delta": clamp(delta, -MAX_DAILY_DELTA, MAX_DAILY_DELTA),
                       "cites": cites,
                       "worse": str(entry.get("worse", ""))[:300],
                       "better": str(entry.get("better", ""))[:300],
                       "already_counted": str(entry.get("already_counted", ""))[:300]}
    # Cap the total weighted move per day, scaling all deltas together.
    weighted = sum(proposed[d]["delta"] * DOMAINS[d]["weight"] for d in DOMAINS)
    if abs(weighted) > MAX_DAILY_WEIGHTED:
        scale = MAX_DAILY_WEIGHTED / abs(weighted)
        for d in DOMAINS:
            proposed[d]["delta"] = round(proposed[d]["delta"] * scale, 4)
    new_scores = {
        d: round(clamp(state["scores"][d] + proposed[d]["delta"], SCORE_MIN, SCORE_MAX), 4)
        for d in DOMAINS
    }
    return new_scores, proposed


# ----------------------------------------------------------------------------
# Output
# ----------------------------------------------------------------------------

def write_outputs(state, date, summary):
    fc = forecast(state["scores"])
    latest = {
        "date": date,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "anchor_seconds": state["anchor_seconds"],
        "anchor_date": state["anchor_date"],
        "next_announcement": state["next_announcement"],
        "scores": state["scores"],
        "domain_weights": {d: DOMAINS[d]["weight"] for d in DOMAINS},
        "forecast": fc,
        "summary": summary,
        "method": "Domain scores vs last official statement, weighted, mapped "
                  "through board-inertia calibration. Shadow mode: not shown on the site.",
    }
    write_json(LATEST_FILE, latest)

    history = load_json(HISTORY_FILE, [])
    history = [h for h in history if h.get("date") != date]
    history.append({
        "date": date,
        "scores": state["scores"],
        "weighted_score": fc["weighted_score"],
        "expected_seconds": fc["expected_seconds"],
        "most_likely": fc["most_likely"],
        "direction": fc["direction"],
    })
    history.sort(key=lambda h: h["date"])
    write_json(HISTORY_FILE, history)

    v1 = load_json(V1_LATEST, {})
    v1_seconds = v1.get("seconds")
    comparison = {
        "date": date,
        "v1_seconds": v1_seconds,
        "v1_implied_official_move": (round(v1_seconds - state["anchor_seconds"], 1)
                                     if isinstance(v1_seconds, (int, float)) else None),
        "shadow_expected_seconds": fc["expected_seconds"],
        "shadow_most_likely": fc["most_likely"],
        "shadow_direction": fc["direction"],
        "note": "v1 is a daily danger meter; shadow forecasts the next official setting.",
    }
    write_json(COMPARISON_FILE, comparison)
    return fc, comparison


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true",
                    help="skip the AI call, apply zero deltas, write files")
    ap.add_argument("--seed", action="store_true",
                    help="reset state to the 24 Dec 2026 seed scores first")
    ap.add_argument("--date", help="override the forecast date (YYYY-MM-DD)")
    args = ap.parse_args()

    v1 = load_json(V1_LATEST, {})
    date = args.date or v1.get("date") or datetime.now(timezone.utc).date().isoformat()

    state = seed_state() if args.seed else load_json(STATE_FILE, None)
    if not state or "scores" not in state:
        state = seed_state()
        log("no shadow state found; seeded from 24 Dec 2026 assessment")

    if state.get("last_updated") == date and not args.seed:
        log(f"already updated for {date}; recomputing outputs only")
        fc, _ = write_outputs(state, date, "Already updated today; forecast unchanged.")
    elif args.dry_run:
        state["last_updated"] = date
        write_json(STATE_FILE, state)
        fc, _ = write_outputs(state, date, "Dry run: no AI call, scores unchanged.")
    else:
        valid_cites = {h.get("id") for h in v1.get("headlines", [])}
        evidence = ask_evidence(state, v1)
        new_scores, applied = apply_evidence(state, evidence, valid_cites)
        summary = str(evidence.get("summary", "")).strip()[:400] or "Forecast updated."
        state["scores"] = new_scores
        state["last_updated"] = date
        state.setdefault("evidence_log", []).append(
            {"date": date, "summary": summary, "applied": applied})
        state["evidence_log"] = state["evidence_log"][-120:]
        write_json(STATE_FILE, state)
        fc, _ = write_outputs(state, date, summary)

    log(f"{date}: weighted score {fc['weighted_score']:+.3f}, "
        f"expected {fc['expected_seconds']}s, most likely {fc['most_likely']['label']} "
        f"({fc['most_likely']['probability']:.0%}), "
        f"closer {fc['direction']['closer']:.0%} / hold {fc['direction']['hold']:.0%} "
        f"/ back {fc['direction']['back']:.0%}")
    summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_file:
        with open(summary_file, "a") as fh:
            fh.write("\n## Shadow forecast (not on the site)\n\n"
                     f"- Expected next official setting: **{fc['expected_seconds']}s**\n"
                     f"- Most likely: **{fc['most_likely']['label']}** "
                     f"({fc['most_likely']['probability']:.0%})\n"
                     f"- Direction: closer {fc['direction']['closer']:.0%}, "
                     f"hold {fc['direction']['hold']:.0%}, back {fc['direction']['back']:.0%}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
