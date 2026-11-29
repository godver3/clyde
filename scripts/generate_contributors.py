#!/usr/bin/env python3
"""Generate static/data/contributors.json from git history.

Usage:
    python scripts/generate_contributors.py --ref origin/dev
    python scripts/generate_contributors.py --ref origin/dev --out static/data/contributors.json

The released app has no .git directory, so the result is committed and shipped
as a snapshot. Re-run this before a release to refresh it. The output is
deterministic for a given ref (sorted, indent=2).

To tweak who is credited, edit the constants below: IDENTITIES merges several
git authors into one person, BOT_PATTERNS drops automation, ERAS defines the
timeline sections.
"""
import argparse
import fnmatch
import json
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT = REPO_ROOT / "static" / "data" / "contributors.json"

# --- Identity map -----------------------------------------------------------
# One entry per credited person. A commit belongs to the first entry that
# matches its author name or email (case-insensitive). Anyone not listed here
# is credited under their git author name, merged by email.
IDENTITIES = [
    {
        "name": "godver3",
        "github": "godver3",
        "names": ["godver3", "Liam Hughes"],
        "emails": [
            "liam.d.hughes@gmail.com",
            "liamhughes@Liams-Mac-mini.local",
            "33110414+godver3@users.noreply.github.com",
            "godver3@users.noreply.github.com",
        ],
    },
    {
        "name": "zab1996",
        "github": "zab1996",
        "names": ["Ryan", "zab1996"],
        "emails": ["zab1996@users.noreply.github.com"],
    },
    {
        "name": "mash2k3",
        "github": "mash2k3",
        "names": ["mash2k3"],
        "emails": ["mash2k3@yahoo.com"],
    },
    {
        "name": "AI Knight",
        "github": "aiknight-labs",
        "names": ["AI Knight", "aiknight-labs"],
        "emails": [
            "aiknight-labs@users.noreply.github.com",
            "43812305+aiknight-labs@users.noreply.github.com",
        ],
    },
]

# GitHub logins for contributors whose noreply email does not reveal one.
# Keyed by lower-cased display name. Unknown -> null in the JSON.
KNOWN_GITHUB = {
    "chefboyrdave21": "chefboyrdave21",
    "bivem": "BIVEM",
    "wiz1991": "Wiz1991",
    "wesley": None,
    "jauntiness": "Jauntiness",
    "caleb brown": None,
    "yaknar": "Yaknar",
}

# --- Bots (dropped entirely) ------------------------------------------------
# fnmatch patterns, matched case-insensitively against author name and email.
BOT_PATTERNS = [
    "GitHub Action",
    "github-actions*",
    "*[[]bot[]]*",
    "dependabot*",
    "action@github.com",
]

# --- Eras (by commit date, inclusive) ---------------------------------------
ERAS = [
    {
        "id": "godver3",
        "title": "cli_debrid",
        "maintainer": "godver3",
        "maintainer_github": "godver3",
        "start": "2024-07-19",
        "end": "2025-11-30",
        "blurb": "Where it all began",
    },
    {
        "id": "mash2k3",
        "title": "cli_debrid, maintained",
        "maintainer": "mash2k3",
        "maintainer_github": "mash2k3",
        "start": "2025-12-01",
        "end": "2026-08-12",
        "blurb": "Keeping the lights on",
    },
    {
        "id": "zab1996",
        "title": "Clyde",
        "maintainer": "zab1996",
        "maintainer_github": "zab1996",
        "start": "2026-08-13",
        "end": None,
        "blurb": "Becoming Clyde",
    },
]

_NOREPLY_RE = re.compile(r"^(?:\d+\+)?([^@]+)@users\.noreply\.github\.com$", re.I)
_SEP = "\x1f"


def is_bot(name, email):
    for value in (name, email):
        v = value.lower()
        for pat in BOT_PATTERNS:
            if fnmatch.fnmatchcase(v, pat.lower()):
                return True
    return False


def resolve(name, email):
    """Return (key, display name, github login or None) for a git author."""
    n, e = name.strip().lower(), email.strip().lower()
    for ident in IDENTITIES:
        if n in (x.lower() for x in ident["names"]) or e in (x.lower() for x in ident["emails"]):
            return ident["name"].lower(), ident["name"], ident["github"]
    m = _NOREPLY_RE.match(email.strip())
    github = m.group(1) if m else KNOWN_GITHUB.get(n)
    # Merge the same person across spellings by email, falling back to name.
    key = e if e else n
    return key, name.strip(), github


def read_log(ref):
    out = subprocess.run(
        ["git", "log", "--no-merges", "--format=%an" + _SEP + "%ae" + _SEP + "%ad", "--date=short", ref],
        cwd=REPO_ROOT, check=True, capture_output=True, text=True,
    ).stdout
    for line in out.splitlines():
        if line:
            name, email, date = line.split(_SEP)
            yield name, email, date


def ref_date(ref):
    """Committer date of the ref's tip, so the same ref always gives the same file."""
    out = subprocess.run(
        ["git", "show", "-s", "--format=%cI", ref], cwd=REPO_ROOT, check=True, capture_output=True, text=True,
    ).stdout.strip()
    return datetime.fromisoformat(out).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def rev_sha(ref):
    return subprocess.run(
        ["git", "rev-parse", "--short=8", ref], cwd=REPO_ROOT, check=True, capture_output=True, text=True,
    ).stdout.strip()


def _bucket(people, key, name, github, date):
    p = people.get(key)
    if p is None:
        p = people[key] = {"name": name, "github": github, "commits": 0, "first": date, "last": date}
    p["commits"] += 1
    if date < p["first"]:
        p["first"] = date
    if date > p["last"]:
        p["last"] = date
    if p["github"] is None and github:
        p["github"] = github


def _sorted(people):
    # Most commits first; ties broken by earliest first commit, then name.
    return sorted(people.values(), key=lambda p: (-p["commits"], p["first"], p["name"].lower()))


def era_for(date):
    for era in ERAS:
        if date >= era["start"] and (era["end"] is None or date <= era["end"]):
            return era["id"]
    return None


def build(ref):
    all_people = {}
    era_people = {e["id"]: {} for e in ERAS}
    era_totals = {e["id"]: 0 for e in ERAS}
    total = 0
    dates = []
    for name, email, date in read_log(ref):
        if is_bot(name, email):
            continue
        key, display, github = resolve(name, email)
        total += 1
        dates.append(date)
        _bucket(all_people, key, display, github, date)
        era_id = era_for(date)
        if era_id:
            era_totals[era_id] += 1
            _bucket(era_people[era_id], key, display, github, date)
    return {
        "generated_at": ref_date(ref),
        "source_ref": "%s@%s" % (ref, rev_sha(ref)),
        "total_commits": total,
        "first_commit_date": min(dates) if dates else None,
        "last_commit_date": max(dates) if dates else None,
        "eras": [
            {
                "id": e["id"],
                "title": e["title"],
                "maintainer": e["maintainer"],
                "maintainer_github": e["maintainer_github"],
                "start": e["start"],
                "end": e["end"],
                "blurb": e["blurb"],
                "total_commits": era_totals[e["id"]],
                "contributors": _sorted(era_people[e["id"]]),
            }
            for e in ERAS
        ],
        "all_time": {"contributors": _sorted(all_people)},
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--ref", default="origin/dev", help="git ref to read (default: origin/dev)")
    ap.add_argument("--out", default=str(DEFAULT_OUT), help="output JSON path")
    args = ap.parse_args(argv)
    data = build(args.ref)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print("Wrote %s (%d commits, %d contributors)" % (out, data["total_commits"], len(data["all_time"]["contributors"])))
    return 0


if __name__ == "__main__":
    sys.exit(main())
